"""入口模块的测试：自检文字、事件长轮询的超时、包装与版本信息。

测试只组装 ModClient 与假件，不启动常驻循环、不联网。
"""

import asyncio
from collections.abc import Callable
from importlib.metadata import PackageNotFoundError

import pytest

import maicraft.main as main_module
from maicraft.agent.memory_service import DisabledMemoryService
from maicraft.client_supervisor import ClientSupervisor
from maicraft.config import MaicraftConfig
from maicraft.control_client import ControlClient
from maicraft.maigo_adapter import MaigoAdapter, MaigoMemoryService
from maicraft.main import build_agent, build_call, build_maigo, build_memory, build_supervisor, check_mod, main
from maicraft.mod_client import ModClient, ModUnavailable
from maicraft.supervisor import Supervisor
from tests.fakes import SKILL_TEXT, SKILL_URI, FakeModClient, FakeOnlineAgent, ok_envelope


def make_mod(prepare: Callable[[FakeModClient], None] | None = None) -> tuple[ModClient, FakeModClient]:
    """造一个以假客户端为后端的 ModClient；prepare 给客户端预设剧本，同时返回假件供断言。"""

    def factory() -> FakeModClient:
        client = FakeModClient()
        if prepare is not None:
            prepare(client)
        return client

    fake = factory()
    return ModClient(client_factory=lambda: fake), fake


def prepare_self_and_goals(client: FakeModClient) -> None:
    client.reply(
        "observe",
        ok_envelope(
            {
                "name": "小明",
                "position": {"x": 3.6, "y": 64.0, "z": -7.2, "dimension": "minecraft:overworld"},
                "health": 18,
                "food": 15,
                "goal": {"doing": "空闲，没有主任务"},
            }
        ),
    )
    client.reply("goal", ok_envelope({"goals": [{"goal_id": 1}, {"goal_id": 2}]}))
    client.resource_texts[SKILL_URI] = SKILL_TEXT


async def test_check_mod_reports_handshake_self_goals_and_skills():
    mod, _fake = make_mod(prepare_self_and_goals)

    text = await check_mod(mod)

    assert "服务端：fake-maicraft 0（协议 2025-11-25）" in text
    assert "角色 小明：位置 (3.6, 64.0, -7.2)，生命 18，饱食度 15，正在 空闲，没有主任务" in text
    assert "目标 2 条" in text
    assert "技能 1 项" in text


async def test_check_mod_reports_tool_errors_instead_of_dying():
    def prepare(client: FakeModClient) -> None:
        client.reply("observe", {"ok": False, "error": {"code": "not_in_world", "message": "角色不在世界里"}})
        client.reply("goal", ok_envelope({"goals": []}))

    mod, _fake = make_mod(prepare)

    text = await check_mod(mod)

    assert "读不到自己：角色不在世界里" in text


async def test_check_mod_raises_when_mod_is_unreachable():
    client = FakeModClient()
    client.enter_error = ConnectionError("拒绝连接")
    mod = ModClient(client_factory=lambda: client)

    with pytest.raises(ModUnavailable):
        await check_mod(mod)


async def test_call_enlarges_timeout_for_events_only():
    def prepare(client: FakeModClient) -> None:
        client.reply("observe", ok_envelope({"what": "self"}))
        client.reply("events", ok_envelope({"stream_id": "s", "cursor": 0, "events": []}))

    mod, fake = make_mod(prepare)
    call = build_call(mod)

    await call("events", {"wait_ms": 55000})
    await call("observe", {"what": "self"})

    timeouts = {name: timeout for name, _arguments, timeout in fake.calls}
    assert timeouts["events"] == 65.0
    assert timeouts["observe"] is None


async def test_call_wraps_unavailability_into_no_reply():
    def prepare(client: FakeModClient) -> None:
        client.call_error = ConnectionError("连接断了")

    mod, _fake = make_mod(prepare)
    call = build_call(mod)

    reply = await call("observe", {"what": "self"})

    assert reply.ok is False
    assert reply.error_code == "no_reply"


def test_build_memory_returns_local_service_with_store() -> None:
    import tempfile
    from pathlib import Path

    from maicraft.agent.memory_service import LocalMemoryService
    from maicraft.storage import open_local_store

    config = MaicraftConfig.model_validate({"maigo": {"enabled": False}})
    with tempfile.TemporaryDirectory() as tmp:
        store = open_local_store(Path(tmp) / "maicraft.db")
        assert store is not None
        memory = build_memory(config, store, None)
        store.close()
    assert isinstance(memory, LocalMemoryService)


def test_build_memory_returns_disabled_service_when_store_unavailable() -> None:
    config = MaicraftConfig.model_validate({"maigo": {"enabled": False}})

    memory = build_memory(config, None, None)

    # 本地库打不开时退化成无记忆；MaiGO 背景叠不上去也不影响这一路
    assert isinstance(memory, DisabledMemoryService)


def test_build_maigo_disabled_returns_none_and_enabled_returns_adapter() -> None:
    # 未启用联动：完全不实例化，零行为
    disabled = MaicraftConfig.model_validate({"maigo": {"enabled": False}})
    assert build_maigo(disabled) is None

    enabled = MaicraftConfig.model_validate({"maigo": {"enabled": True}})
    maigo = build_maigo(enabled)
    assert isinstance(maigo, MaigoAdapter)
    asyncio.run(maigo.close())


def test_build_memory_wraps_maigo_overlay_when_enabled() -> None:
    enabled = MaicraftConfig.model_validate({"maigo": {"enabled": True}})
    maigo = build_maigo(enabled)
    assert maigo is not None
    memory = build_memory(enabled, None, maigo)
    assert isinstance(memory, MaigoMemoryService)
    asyncio.run(maigo.close())


def test_build_agent_assembles_a_resident_agent() -> None:
    config = MaicraftConfig.model_validate(
        {
            "llm": {
                "providers": [{"name": "p1", "base_url": "http://x/v1", "api_key": "test-key"}],
                "models": [{"name": "main", "model_identifier": "model-a", "provider": "p1"}],
                "profiles": {"agent": {"model_list": ["main"]}, "digest": {"model_list": ["main"]}},
            }
        }
    )
    mod, _fake = make_mod()

    # Agent 默认时钟取事件循环时刻，构造要在事件循环里做（与 main 的常驻路径一致）
    async def build() -> object:
        return build_agent(config, mod, None, None)

    agent = asyncio.run(build())

    assert agent is not None


async def test_build_supervisor_follows_mod_mode() -> None:
    """默认仍是服务端模式；只有写了 client 才跟着客户端进出世界。"""
    mod, _fake = make_mod()
    control = ControlClient("http://127.0.0.1:8767")
    for data, expected in (({}, Supervisor), ({"mod": {"mode": "client"}}, ClientSupervisor)):
        config = MaicraftConfig.model_validate(data)
        supervisor = build_supervisor(config, mod, control, FakeOnlineAgent(), None, None)  # type: ignore[arg-type]
        assert type(supervisor) is expected
    await control.close()


def test_main_version_prints_package_version(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--version"]) == 0

    out = capsys.readouterr().out.strip()
    assert out and out != "unknown"


def test_main_version_prints_unknown_without_package_metadata(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def raise_missing(name: str) -> str:
        raise PackageNotFoundError(name)

    monkeypatch.setattr(main_module, "package_version", raise_missing)

    assert main(["--version"]) == 0

    assert capsys.readouterr().out.strip() == "unknown"


def test_main_version_and_help_create_no_files(tmp_path, monkeypatch):
    """--version 与 --help 在加载配置、初始化日志之前就处理完：运行目录不出现新文件、不读 config.toml。"""
    monkeypatch.chdir(tmp_path)

    assert main(["--version"]) == 0

    with pytest.raises(SystemExit) as excinfo:
        main(["--help"])
    assert excinfo.value.code == 0

    assert not list(tmp_path.iterdir()), "运行目录里不应出现任何新文件"
