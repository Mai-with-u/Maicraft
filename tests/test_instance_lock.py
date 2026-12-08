"""单实例文件锁的测试：抢锁互斥、释放后可重新获取、有界等待期内旧实例释锁则等待方接手。

测试用注入的假时钟与假 sleep 推进等待，不真等真实时间。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from maicraft.instance_lock import InstanceAlreadyRunningError, SingleInstanceLock
from tests.fakes import ManualClock


def test_second_acquire_fails_and_reports_holder_pid(tmp_path: Path) -> None:
    lock_path = tmp_path / "maicraft.lock"
    holder = SingleInstanceLock(lock_path)
    holder.acquire()
    assert holder.is_acquired

    second = SingleInstanceLock(lock_path)
    clock = ManualClock()
    with pytest.raises(InstanceAlreadyRunningError) as exc_info:
        second.acquire(wait_timeout_s=3.0, poll_interval_s=1.0, monotonic_fn=clock, sleep_fn=clock.advance)
    assert exc_info.value.holder_pid is not None
    assert exc_info.value.lock_path == lock_path
    # 等待窗耗尽后仍失败
    assert clock.now >= 1000.0 + 3.0
    assert not second.is_acquired
    holder.release()


def test_release_then_reacquire_succeeds(tmp_path: Path) -> None:
    lock_path = tmp_path / "maicraft.lock"
    first = SingleInstanceLock(lock_path)
    first.acquire()
    first.release()
    assert not first.is_acquired

    second = SingleInstanceLock(lock_path)
    second.acquire()
    assert second.is_acquired
    second.release()


def test_release_is_idempotent(tmp_path: Path) -> None:
    lock = SingleInstanceLock(tmp_path / "maicraft.lock")
    lock.release()
    lock.acquire()
    lock.release()
    lock.release()
    assert not lock.is_acquired


def test_waiter_takes_lock_when_holder_releases_within_window(tmp_path: Path) -> None:
    """等待窗内旧实例释放锁：等待方在下一次轮询时拿到锁。"""
    lock_path = tmp_path / "maicraft.lock"
    holder = SingleInstanceLock(lock_path)
    holder.acquire()

    waiter = SingleInstanceLock(lock_path)
    clock = ManualClock()

    def release_holder_and_wait(seconds: float) -> None:
        # 模拟旧实例在等待窗内退出：第一次等待时释放锁
        if holder.is_acquired:
            holder.release()
        clock.advance(seconds)

    waiter.acquire(wait_timeout_s=30.0, poll_interval_s=1.0, monotonic_fn=clock, sleep_fn=release_holder_and_wait)
    assert waiter.is_acquired
    waiter.release()


def test_lock_file_records_sentinel_and_pid(tmp_path: Path) -> None:
    import os

    lock_path = tmp_path / "maicraft.lock"
    lock = SingleInstanceLock(lock_path)
    lock.acquire()
    # Windows 的强制字节锁会挡住本进程另一个句柄读字节 0，释放后再读哨兵与 PID
    lock.release()
    content = lock_path.read_bytes()
    assert content.startswith(b"#")
    assert str(os.getpid()).encode("ascii") in content
    lock.release()
