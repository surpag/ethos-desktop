"""Shell Job 记录层：退出码、终态保留、kill 语义、重启恢复、淘汰。

这些用例守住四条判据（与 `jobs.py` 的模块注释一一对应）：

1. 后台任务的**退出码必须是真的**（旧实现写死 0）；
2. 进程退出后 Job **保留终态**，不能随台账一起消失；
3. 被我们 kill 的 Job 记 `stopped`，不因 `taskkill` 回 1 被记成失败；
4. 重启后拿不到退出码的 Job 记 `unknown`，**不许猜成 0 或 failed**。
"""

from __future__ import annotations

import asyncio
import sys
import time

import pytest

from edith_backend.internal.sandbox import job_store, jobs, processes
from edith_backend.internal.sandbox.local import LocalSandbox
from process_helpers import cleanup_detached

LONG_RUNNING = "ping -n 30 127.0.0.1 > nul" if sys.platform == "win32" else "sleep 30"
FAIL_FAST = "exit 7"


@pytest.fixture(autouse=True)
def clean_state(tmp_path, monkeypatch):
    """每个用例都从空台账 + 空 Job 历史开始。"""
    monkeypatch.setenv("ETHOS_DATA_DIR", str(tmp_path))
    jobs.reset()
    job_store.clear()
    processes.release_all()
    try:
        yield
    finally:
        processes.release_all()
        jobs.reset()
        job_store.clear()
        cleanup_detached()


async def _wait_terminal(owner, job_id: str, timeout: float = 10.0):
    """等 Job 进入终态。`reap` 回调在后台 task 里执行，必须让事件循环跑起来。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = jobs.get(owner, job_id)
        assert job is not None
        if job.finished:
            return job
        await asyncio.sleep(0.05)
    raise AssertionError(f"job {job_id} 在 {timeout}s 内没有进入终态")


def test_background_exit_code_is_captured() -> None:
    """后台任务的退出码必须来自 `returncode`，而不是写死的 0。"""

    async def body() -> None:
        sandbox = LocalSandbox.open("user-1", "session-1")
        owner = sandbox._process_owner
        info = await sandbox.commands.run(FAIL_FAST, background=True)
        job = jobs.list_jobs(owner)[0]
        assert job.pid == info.pid

        done = await _wait_terminal(owner, job.job_id)
        assert done.status == jobs.JobStatus.FAILED
        assert done.exit_code == 7
        assert done.finished_at is not None
        assert done.duration_ms is not None and done.duration_ms >= 0

    asyncio.run(body())


def test_foreground_exit_code_unchanged() -> None:
    """前台语义不能被这次改造带偏。"""

    async def body() -> None:
        sandbox = LocalSandbox.open("user-1", "session-1")
        result = await sandbox.commands.run(FAIL_FAST)
        assert result.exit_code == 7
        # 前台不产生 Job：它是"一次调用一次结果"，没有可管理的生命周期。
        assert jobs.list_jobs(sandbox._process_owner) == []

    asyncio.run(body())


def test_list_keeps_terminal_state_after_process_exits() -> None:
    """台账摘除条目后，Job 仍能回答"它成了没有"。

    这是旧实现最大的信息黑洞：`list_processes` 一摘，退出原因就没有任何地方
    记录了。
    """

    async def body() -> None:
        sandbox = LocalSandbox.open("user-1", "session-1")
        owner = sandbox._process_owner
        await sandbox.commands.run(FAIL_FAST, background=True)
        job = jobs.list_jobs(owner)[0]

        done = await _wait_terminal(owner, job.job_id)
        # 再调一次 list：此时进程早已退出，台账会把它摘掉。
        assert await sandbox.commands.list() == []
        again = jobs.get(owner, job.job_id)
        assert again is not None
        assert again.finished
        assert again.status == done.status
        assert again.exit_code == 7

    asyncio.run(body())


def test_mark_gone_fills_unknown_without_overwriting_exit_code() -> None:
    """`mark_gone` 只补 RUNNING 的记录，绝不冲掉已经写入的退出码。"""
    owner = ("user-1", "session-1")
    finished = jobs.create(owner, pid=424242, cmd="x", cwd="/home/user")
    jobs.finish(finished.job_id, 0)
    assert jobs.mark_gone(owner, 424242) is None

    running = jobs.create(owner, pid=424243, cmd="y", cwd="/home/user")
    gone = jobs.mark_gone(owner, 424243)
    assert gone is not None
    assert gone.status == jobs.JobStatus.UNKNOWN
    assert gone.exit_code is None
    assert gone.note == "gone"
    assert jobs.get(owner, running.job_id).finished


def test_kill_marks_stopped_not_failed() -> None:
    """主动终止记为 stopped：`taskkill` 的返回码不可信。"""

    async def body() -> None:
        sandbox = LocalSandbox.open("user-1", "session-1")
        owner = sandbox._process_owner
        await sandbox.commands.run(LONG_RUNNING, background=True)
        job = jobs.list_jobs(owner)[0]
        assert job.status == jobs.JobStatus.RUNNING

        await sandbox.commands.kill(job.pid)

        stopped = jobs.get(owner, job.job_id)
        assert stopped.status == jobs.JobStatus.STOPPED
        # 之后 reap 才观察到退出：终态不覆盖，仍然是 stopped。
        await asyncio.sleep(0.3)
        assert jobs.get(owner, job.job_id).status == jobs.JobStatus.STOPPED

    asyncio.run(body())


def test_restart_marks_running_jobs_unknown() -> None:
    """重启后无法确认退出码：标 unknown，不许猜成 0 或 failed。"""
    row = {
        "job_id": "job_prev",
        "user_id": "user-1",
        "session_id": "session-1",
        "pid": 999999,
        "cmd": "npm run dev",
        "cwd": "/home/user",
        "started_at": time.time() - 60,
        "status": str(jobs.JobStatus.RUNNING),
        "exit_code": None,
        "finished_at": None,
        "log_path": "/home/user/.isolation-logs/x.log",
        "instance_id": "previous-instance",
        "note": "",
    }
    job_store.save([row])

    fresh = jobs.JobRegistry()
    assert fresh.recover() == 1

    loaded = job_store.load()
    assert len(loaded) == 1
    assert loaded[0]["status"] == jobs.JobStatus.UNKNOWN
    assert loaded[0]["exit_code"] is None
    assert loaded[0]["note"] == "recovered_after_restart"


def test_sweep_caps_history_but_never_drops_running() -> None:
    owner = ("user-1", "session-1")
    for index in range(60):
        job = jobs.create(owner, pid=1000 + index, cmd=f"c{index}", cwd="/home/user")
        jobs.finish(job.job_id, 0)
    running = jobs.create(owner, pid=9999, cmd="live", cwd="/home/user")

    assert jobs.sweep(max_per_owner=50) == 10
    remaining = jobs.list_jobs(owner)
    assert len(remaining) == 51  # 50 条终态 + 1 条 running
    assert jobs.get(owner, running.job_id) is not None


def test_get_is_owner_scoped() -> None:
    """别的会话拿同一个 job_id 查不到任何东西（不泄露任务内容）。"""
    job = jobs.create(("user-1", "session-1"), pid=1, cmd="secret", cwd="/home/user")
    assert jobs.get(("user-2", "session-9"), job.job_id) is None
    assert jobs.get(("user-1", "session-1"), job.job_id) is not None
