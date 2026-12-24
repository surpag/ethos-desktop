"""引导文案的**接线**测试：结果字段有没有真的挂上去。

为什么用假沙箱而不是真跑命令：
    这组用例关心的是「哪条路径会产出 nextStep、字段值来自哪」，与隔离后端是否
    可用无关。用真沙箱会把一条纯逻辑的接线测试变成环境依赖——隔离层一抖动，
    这组用例就红，于是没人再敢信它。真沙箱的行为由 `test_run_shell_tool.py`
    和 `test_shell_job_tool.py` 负责。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from edith_backend.internal.sandbox import job_store, jobs
from edith_backend.internal.sandbox.tools import MAX_JOB_WAIT_MS, SandboxToolSet

OWNER = ("u1", "s1")


class _FakeCommands:
    def __init__(self, pid: int, log_path: str = "/home/user/.logs/job.log") -> None:
        self._pid = pid
        self._log_path = log_path
        self.calls: list[tuple[str, dict]] = []

    async def run(self, cmd, envs=None, cwd=None, timeout=None, background=False, **_):
        self.calls.append((cmd, {"background": background, "cwd": cwd}))
        return SimpleNamespace(pid=self._pid, log_path=self._log_path)


class _FakeSandbox:
    """只实现被引导逻辑用到的那两个属性。"""

    def __init__(self, pid: int = 4242) -> None:
        self.process_owner = OWNER
        self.commands = _FakeCommands(pid)


@pytest.fixture(autouse=True)
def clean_state(tmp_path, monkeypatch):
    monkeypatch.setenv("ETHOS_DATA_DIR", str(tmp_path))
    jobs.reset()
    job_store.clear()
    try:
        yield
    finally:
        jobs.reset()
        job_store.clear()


def _start(tools: SandboxToolSet, sandbox: _FakeSandbox, command: str) -> dict:
    async def go() -> dict:
        return await tools._start_background(
            sandbox,
            command=command,
            argv=None,
            envs=None,
            cwd="/home/user",
        )

    return asyncio.run(go())


def test_server_start_is_not_pushed_to_wait() -> None:
    """常驻服务：结果里必须说「不要 wait」，并给出探测/日志这两条替代路径。

    这条是本次改动的核心：`wait` 等的是**进程退出**，dev server 根本不会退出。
    """
    job = jobs.create(
        OWNER, pid=4242, cmd="python3 -m http.server 8000", cwd="/home/user"
    )
    payload = _start(SandboxToolSet(None), _FakeSandbox(pid=4242), job.cmd)  # type: ignore[arg-type]

    assert payload["jobId"] == job.job_id
    assert payload["jobType"] == "server"
    assert "不要" in payload["nextStep"] and "wait" in payload["nextStep"]
    assert "logs" in payload["nextStep"]
    assert job.job_id in payload["nextStep"]


def test_task_start_points_at_wait_with_upper_bound() -> None:
    job = jobs.create(OWNER, pid=4242, cmd="npm run build", cwd="/home/user")
    payload = _start(SandboxToolSet(None), _FakeSandbox(pid=4242), job.cmd)  # type: ignore[arg-type]

    assert payload["jobType"] == "task"
    assert "shell_job(action='wait'" in payload["nextStep"]
    # 上限必须与工具常量同源：写死的数字一旦漂移，模型就会传一个被静默截断的值
    assert str(MAX_JOB_WAIT_MS) in payload["nextStep"]


def test_guidance_absent_when_job_record_missing() -> None:
    """Job 记录写失败（只有 pid）时不能编造 jobId —— 也就没有下一步可指。"""
    payload = _start(
        SandboxToolSet(None),  # type: ignore[arg-type]
        _FakeSandbox(pid=9999),  # 没有任何 Job 对得上这个 pid
        "npm run build",
    )
    assert payload["jobId"] == ""
    assert "nextStep" not in payload
    assert "jobType" not in payload


def test_sleep_hint_lists_the_running_job() -> None:
    job = jobs.create(
        OWNER, pid=4242, cmd="python3 -m http.server 8000", cwd="/home/user"
    )
    resp: dict = {"exitCode": 0, "stdout": ""}
    SandboxToolSet(None)._append_sleep_hint(  # type: ignore[arg-type]
        _FakeSandbox(pid=4242), "sleep 3", resp
    )
    assert job.job_id in resp["nextStep"]
    # 只追加提示：原结果的键与值都不动
    assert resp["exitCode"] == 0 and resp["stdout"] == ""


def test_sleep_hint_is_silent_without_running_jobs() -> None:
    resp: dict = {"exitCode": 0}
    SandboxToolSet(None)._append_sleep_hint(  # type: ignore[arg-type]
        _FakeSandbox(), "sleep 3", resp
    )
    assert "nextStep" not in resp


def test_finished_job_does_not_trigger_the_hint() -> None:
    """已经结束的任务不该继续被点名：那会让模型去查一个早就不在跑的东西。"""
    job = jobs.create(OWNER, pid=4242, cmd="npm run build", cwd="/home/user")
    jobs.finish(job.job_id, 0)
    resp: dict = {"exitCode": 0}
    SandboxToolSet(None)._append_sleep_hint(  # type: ignore[arg-type]
        _FakeSandbox(pid=4242), "sleep 3", resp
    )
    assert "nextStep" not in resp
