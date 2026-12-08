"""跨平台单实例进程文件锁：组装各模块之前拦截同机双开，防止两个进程抢同一份数据与 mod 会话。

设计要点（移植自 Amaidesu 的 instance_lock）：
- 用操作系统内核级文件锁（Windows 走 ``msvcrt.locking``，POSIX 走 ``fcntl.flock``），
  零第三方依赖；进程崩溃或被强杀时操作系统回收句柄并释放锁，不留假死锁文件；
- 锁文件字节 0 专作锁定哨兵（``b"#"``），持有者 PID 写在字节 1 之后：Windows 的
  ``msvcrt.locking`` 是强制字节锁，错开哨兵与 PID 区，第二实例抢锁失败时仍能读到
  运行中实例的 PID 供日志提示；
- 平台差异：Windows 的锁绑定文件句柄且是字节锁（按字节 0 加解锁）；POSIX 的 flock
  绑定整个打开的文件描述，``close`` 即解锁。两平台行为一致点是"另一进程（或另一
  句柄）抢同一把锁必失败"。
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

if os.name == "nt":
    import msvcrt
else:
    import fcntl

__all__ = [
    "InstanceAlreadyRunningError",
    "SingleInstanceLock",
]

# 锁文件字节 0 的锁定哨兵；持有者 PID 写在字节 1 之后（与哨兵字节错开）
_LOCK_SENTINEL = b"#"


class InstanceAlreadyRunningError(RuntimeError):
    """同机已有另一实例持有进程锁，拒绝双开启动。"""

    def __init__(self, message: str, *, lock_path: Path, holder_pid: int | None = None) -> None:
        super().__init__(message)
        self.lock_path = lock_path
        self.holder_pid = holder_pid


def _read_holder_pid(handle: BinaryIO) -> int | None:
    """从字节 1 之后读持有者 PID（避开字节 0 的锁哨兵区）；读不到或格式无效返回 None。"""
    try:
        handle.seek(1)
        raw = handle.read(64).decode("ascii", errors="ignore").strip()
        return int(raw) if raw.isdigit() else None
    except OSError:
        return None


class SingleInstanceLock:
    """基于操作系统文件锁的单实例独占锁；支持有界等待（等旧实例退出后接手）。"""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = Path(lock_path)
        self._handle: BinaryIO | None = None

    @property
    def is_acquired(self) -> bool:
        """当前对象是否已持有锁。"""
        return self._handle is not None

    def _try_acquire_once(self) -> None:
        """单次非阻塞抢锁；已被其他实例持有时抛 :class:`InstanceAlreadyRunningError`。"""
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        # 用 a+b 打开：抢锁失败时不截断运行中实例写进锁文件的 PID
        handle = open(self.lock_path, "a+b")
        try:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            holder_pid = _read_holder_pid(handle)
            handle.close()
            pid_hint = f"（PID={holder_pid}）" if holder_pid is not None else ""
            raise InstanceAlreadyRunningError(
                f"已有实例在运行{pid_hint}，锁文件：{self.lock_path}",
                lock_path=self.lock_path,
                holder_pid=holder_pid,
            ) from exc

        # 抢锁成功：字节 0 写哨兵、字节 1 起写当前进程 PID，写完回到偏移 0 保证解锁偏移一致
        handle.seek(0)
        handle.truncate(0)
        handle.write(_LOCK_SENTINEL + f"{os.getpid()}\n".encode("ascii"))
        handle.flush()
        handle.seek(0)
        self._handle = handle

    def acquire(
        self,
        *,
        wait_timeout_s: float = 0.0,
        poll_interval_s: float = 1.0,
        monotonic_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        """获取单实例锁；已有实例时在 ``wait_timeout_s`` 内按 ``poll_interval_s`` 轮询重试，超时仍失败就抛出。

        等待窗覆盖服务管理器（如 systemd）重启时旧实例尚未完全退出的交接窗口。
        时钟与等待都从参数注入，测试里用假时钟推进而不真等待。
        """
        if self._handle is not None:
            return
        try:
            self._try_acquire_once()
            return
        except InstanceAlreadyRunningError as first_exc:
            if wait_timeout_s <= 0:
                raise
            last_error = first_exc

        deadline = monotonic_fn() + wait_timeout_s
        while True:
            remaining = deadline - monotonic_fn()
            if remaining <= 0:
                raise last_error
            sleep_fn(min(poll_interval_s, remaining))
            try:
                self._try_acquire_once()
                return
            except InstanceAlreadyRunningError as exc:
                last_error = exc

    def release(self) -> None:
        """释放锁并关掉文件句柄；没有持有锁时什么都不做。"""
        handle = self._handle
        if handle is None:
            return
        self._handle = None
        try:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                handle.close()
            except OSError:
                pass
