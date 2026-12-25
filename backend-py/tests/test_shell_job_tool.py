"""`shell_job` 工具：状态查询、服务端等待、停止、跨实例可见。

这组用例守的是**行为契约**，不是实现细节：

- `status` 必须反映真实终态与退出码（不能因为结果缓存返回上一次的 running）；
- `wait` 必须在服务端等待、提前结束立即返回、超时返回当前状态（不抛错）；
- `stop` 走既有的归属校验（`kill` 只杀自己的进程），并把状态记成 stopped；
- Job 由谁创建不影响查询：`Service.workspace()` 每次调用都新建 sandbox 实例，
  跨实例查不到就等于这个工具在实际使用中永远是空表。
"""

from __future__ import annotations

import asyncio
import json
import sys
import time

import pytest

from edith_backend.internal.permissions import catalog
from edith_backend.internal.permissions.types import Capability
from edith_backend.internal.sandbox import job_store, jobs, processes, tools as sandbox_tools
from edith_backend.internal.sandbox.local import LocalSandbox
from edith_backend.internal.sandbox.tools import SandboxToolSet
from process_helpers import cleanup_detached

LONG_RUNNING = "ping -n 30 127.0.0.1 > nul" if sys.platform == "win32" else "sleep 30"
SHORT_RUNNING = "ping -n 2 127.0.0.1 > nul" if sys.platform == "win32" else "sleep 1"


class _StaticService:
    """`SandboxToolSet.execute` 只要求 `workspace()`；不需要真的起 RPC。"""

    def __init__(self, sandbox: LocalSandbox) -> None:
        self._sandbox = sandbox

    async def workspace(self, user_id, session_id, context=None):  # noqa: ANN001
        return self._sandbox


def _toolset(sandbox: LocalSandbox) -> SandboxToolSet:
    return SandboxToolSet(_StaticService(sandbox))


def _call(tools: SandboxToolSet, name: str, args: dict, sandbox: LocalSandbox) -> dict:
    async def go() -> dict:
        raw = await tools.execute(
            name, args, "u1", "s1", context=sandbox.workspace_context
        )
        return json.loads(raw)

    return asyncio.run(go())


@pytest.fixture(autouse=True)
def clean_state(tmp_path, monkeypatch):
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


async def _start(sandbox: LocalSandbox, background: str = LONG_RUNNING) -> dict:
    raw = await _toolset(sandbox).execute(
        "sandbox_start_process",
        {"command": background},
        "u1",
        "s1",
        context=sandbox.workspace_context,
    )
    return json.loads(raw)


async def _job_call(sandbox: LocalSandbox, args: dict) -> dict:
    raw = await _toolset(sandbox).execute(
        "shell_job", args, "u1", "s1", context=sandbox.workspace_context
    )
    return json.loads(raw)


async def _wait_until_terminal(
    sandbox: LocalSandbox, job_id: str, timeout: float = 60.0
) -> dict:
    """反复 `wait` 直到终态。

    单次 wait 的 30s 上限不够用：srt 包装每次后台启动有固定开销，批量跑测试时
    可能被拉长。这里只关心"最终能不能结束"，不把时长断言变成环境依赖。
    """
    deadline = time.monotonic() + timeout
    status = await _job_call(sandbox, {"action": "wait", "jobId": job_id, "waitMs": 5000})
    while status["status"] == jobs.JobStatus.RUNNING and time.monotonic() < deadline:
        status = await _job_call(
            sandbox, {"action": "wait", "jobId": job_id, "waitMs": 5000}
        )
    return status


def test_start_process_returns_job_id() -> None:
    """启动必须回 jobId，否则模型只能靠 pid 猜任务——工具等于不可用。"""

    async def body() -> None:
        sandbox = LocalSandbox.open("u1", "s1")
        started = await _start(sandbox)
        assert started["jobId"].startswith("job_")

        status = await _job_call(sandbox, {"action": "status", "jobId": started["jobId"]})
        assert status["status"] == jobs.JobStatus.RUNNING
        assert status["pid"] == started["pid"]
        assert status["exitCode"] is None

    asyncio.run(body())


def test_status_reports_real_exit_code() -> None:
    """任务结束后 status 必须给出真实终态，而不是继续 running。"""

    async def body() -> None:
        sandbox = LocalSandbox.open("u1", "s1")
        started = await _start(sandbox, SHORT_RUNNING)

        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            status = await _job_call(
                sandbox, {"action": "status", "jobId": started["jobId"]}
            )
            if status["status"] != jobs.JobStatus.RUNNING:
                break
            await asyncio.sleep(0.1)
        assert status["status"] == jobs.JobStatus.EXITED
        assert status["exitCode"] == 0
        assert status["finishedAt"] is not None
        assert status["durationMs"] >= 0

    asyncio.run(body())


def test_wait_returns_early_when_job_finishes() -> None:
    """wait 的语义是"最多等这么久"，不是"必须等满"。"""

    async def body() -> None:
        sandbox = LocalSandbox.open("u1", "s1")
        started = await _start(sandbox, SHORT_RUNNING)
        result = await _job_call(
            sandbox, {"action": "wait", "jobId": started["jobId"], "waitMs": 10000}
        )
        assert result["status"] == jobs.JobStatus.EXITED
        assert result["waitedMs"] < 9000, "任务提前结束却等满了上限"

    asyncio.run(body())


def test_wait_timeout_returns_current_state() -> None:
    """等不到就返回当前状态——绝不能抛错，否则模型会把它当成工具故障。"""

    async def body() -> None:
        sandbox = LocalSandbox.open("u1", "s1")
        started = await _start(sandbox, LONG_RUNNING)
        result = await _job_call(
            sandbox, {"action": "wait", "jobId": started["jobId"], "waitMs": 400}
        )
        assert result["status"] == jobs.JobStatus.RUNNING
        assert result["waitedMs"] >= 350
        # 超时也不能丢掉退出码语义：仍是 running + exitCode=None
        assert result["exitCode"] is None

    asyncio.run(body())


def test_wait_works_across_sandbox_instances() -> None:
    """Job 由别的 `LocalSandbox` 实例创建，本实例仍要能等到。

    `Service.workspace()` 每次工具调用都新建 sandbox，跨实例查不到 = 工具不可用。
    """

    async def body() -> None:
        creator = LocalSandbox.open("u1", "s1")
        started = await _start(creator, SHORT_RUNNING)

        reader = LocalSandbox.open("u1", "s1")
        assert reader is not creator
        result = await _job_call(
            reader, {"action": "wait", "jobId": started["jobId"], "waitMs": 15000}
        )
        assert result["status"] == jobs.JobStatus.EXITED

    asyncio.run(body())


def test_stop_marks_stopped_and_is_idempotent() -> None:
    async def body() -> None:
        sandbox = LocalSandbox.open("u1", "s1")
        started = await _start(sandbox)

        stopped = await _job_call(
            sandbox, {"action": "stop", "jobId": started["jobId"]}
        )
        assert stopped["status"] == jobs.JobStatus.STOPPED
        assert stopped["message"] == "job stopped"

        # 再停一次：已终止就如实说已结束，不抛错、不重复杀进程。
        again = await _job_call(sandbox, {"action": "stop", "jobId": started["jobId"]})
        assert again["status"] == jobs.JobStatus.STOPPED
        assert again["message"] == "job already finished"

    asyncio.run(body())


def test_list_contains_job_and_unknown_id_is_recoverable() -> None:
    async def body() -> None:
        sandbox = LocalSandbox.open("u1", "s1")
        started = await _start(sandbox)

        listed = await _job_call(sandbox, {"action": "list"})
        assert listed["count"] == 1
        assert listed["jobs"][0]["jobId"] == started["jobId"]

        missing = await _job_call(sandbox, {"action": "status", "jobId": "job_nope"})
        assert missing["kind"] == "command_error"
        assert missing["retryable"] is True
        assert "list" in missing["suggestion"]

    asyncio.run(body())


def test_status_attaches_log_tail() -> None:
    """状态里带日志尾部：模型看到失败后通常下一步就是看日志，省一次往返。"""

    async def body() -> None:
        sandbox = LocalSandbox.open("u1", "s1")
        started = await _start(sandbox, "echo shell-job-log-marker")
        status = await _wait_until_terminal(sandbox, started["jobId"])
        assert status["status"] == jobs.JobStatus.EXITED

        view = await _job_call(
            sandbox, {"action": "status", "jobId": started["jobId"]}
        )
        assert view["logBytes"] > 0
        assert "shell-job-log-marker" in view["logTail"]
        assert view["logTailOffset"] >= 0

    asyncio.run(body())


def test_logs_action_reads_increment_by_offset() -> None:
    async def body() -> None:
        sandbox = LocalSandbox.open("u1", "s1")
        started = await _start(sandbox, "echo shell-job-log-marker")
        await _wait_until_terminal(sandbox, started["jobId"])

        first = await _job_call(
            sandbox, {"action": "logs", "jobId": started["jobId"]}
        )
        assert "shell-job-log-marker" in first["text"]
        assert first["nextOffset"] > 0

        # 用上一次的游标再读：没有新增内容就什么都不返回（不重复塞进上下文）
        second = await _job_call(
            sandbox,
            {"action": "logs", "jobId": started["jobId"], "offset": first["nextOffset"]},
        )
        assert second["text"] == ""
        assert second["hasMore"] is False

    asyncio.run(body())


def test_missing_job_id_is_invalid_arguments() -> None:
    """漏参数要明确说"缺什么"，而不是让模型去猜或重试整条命令。"""
    sandbox = LocalSandbox.open("u1", "s1")
    result = _call(_toolset(sandbox), "shell_job", {"action": "status"}, sandbox)
    assert result["kind"] == "command_error"
    assert "jobId" in result["error"]


def test_capabilities_split_by_action() -> None:
    """status 不能是纯只读（会被 run 级缓存冻住），stop 必须按执行处理。"""
    assert catalog.is_readonly("shell_job", {"action": "status"}) is False
    assert Capability.METADATA in catalog.capabilities_of("shell_job", {"action": "status"})

    assert catalog.capabilities_of("shell_job", {"action": "stop"}) == {Capability.EXEC}
    assert catalog.is_readonly("shell_job", {"action": "stop"}) is False

    # 未知动作按最宽假设，不能靠执行层兜底
    unknown = catalog.capabilities_of("shell_job", {"action": "rm-rf"})
    assert unknown == {
        Capability.WRITE,
        Capability.EXEC,
        Capability.EXTERNAL,
    }


def test_wait_rejects_invalid_wait_ms() -> None:
    """非法 waitMs 与 timeoutMs 同一条规则：明确报错、不进入等待，不静默替换。"""

    async def body() -> None:
        sandbox = LocalSandbox.open("u1", "s1")
        started = await _start(sandbox)
        for bad in (-1, "abc", ""):
            result = await _job_call(
                sandbox,
                {"action": "wait", "jobId": started["jobId"], "waitMs": bad},
            )
            assert result["kind"] == "command_error", bad
            assert result["retryable"] is True, bad
            assert "waitMs" in result["error"], bad
        # 报错的任务状态不受影响（等待根本没开始）
        status = await _job_call(sandbox, {"action": "status", "jobId": started["jobId"]})
        assert status["status"] == jobs.JobStatus.RUNNING

    asyncio.run(body())


def test_wait_over_max_is_clamped_and_reported(monkeypatch) -> None:
    """超过上限钳到上限并在返回里回报实际值；0 仍合法且不回报钳制。"""
    monkeypatch.setattr(sandbox_tools, "MAX_JOB_WAIT_MS", 100)

    async def body() -> None:
        sandbox = LocalSandbox.open("u1", "s1")
        started = await _start(sandbox)
        result = await _job_call(
            sandbox, {"action": "wait", "jobId": started["jobId"], "waitMs": 60_000}
        )
        assert result["waitClampedToMs"] == 100
        assert result["waitedMs"] < 5_000

        immediate = await _job_call(
            sandbox, {"action": "wait", "jobId": started["jobId"], "waitMs": 0}
        )
        assert "waitClampedToMs" not in immediate
        assert immediate["waitedMs"] < 100

    asyncio.run(body())
