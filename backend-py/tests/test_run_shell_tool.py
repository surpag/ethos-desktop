"""`run_shell` 统一入口：与旧工具等价、后台可查、cwd 不越界、超时有上限。

之所以要守住"等价"：`run_shell` 是 `sandbox_run_command` / `sandbox_start_process`
的超集，不是另一个实现。一旦两份逻辑分叉（比如 git 拦截只留在旧入口），
换一个工具名就能绕过策略，而测试是唯一能立刻发现这件事的地方。
"""

from __future__ import annotations

import asyncio
import json
import sys

import pytest

from edith_backend.internal.sandbox import job_store, jobs, processes
from edith_backend.internal.sandbox.local import LocalSandbox
from edith_backend.internal.sandbox.tools import (
    DEFAULT_COMMAND_TIMEOUT_MS,
    MAX_COMMAND_TIMEOUT_MS,
    MIN_COMMAND_TIMEOUT_MS,
    SandboxToolSet,
)
from process_helpers import cleanup_detached


class _StaticService:
    def __init__(self, sandbox: LocalSandbox) -> None:
        self._sandbox = sandbox

    async def workspace(self, user_id, session_id, context=None):  # noqa: ANN001
        return self._sandbox


def _call(sandbox: LocalSandbox, name: str, args: dict) -> dict:
    async def go() -> dict:
        raw = await SandboxToolSet(_StaticService(sandbox)).execute(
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


def test_foreground_matches_legacy_run_command() -> None:
    """同一命令、同一返回结构（除新增字段外不该有任何差异）。"""
    sandbox = LocalSandbox.open("u1", "s1")
    legacy = _call(sandbox, "sandbox_run_command", {"command": "echo parity-check"})
    unified = _call(sandbox, "run_shell", {"command": "echo parity-check"})

    for key in ("exitCode", "stdout", "stderr", "sandboxScope"):
        assert unified[key] == legacy[key], key
    assert "parity-check" in unified["stdout"]


def test_nonzero_exit_is_business_error_in_both_entries() -> None:
    """两个入口都不能因为换名字就把非零退出变成系统故障（那会触发熔断）。"""
    sandbox = LocalSandbox.open("u1", "s1")
    for name in ("sandbox_run_command", "run_shell"):
        result = _call(sandbox, name, {"command": "exit 3"})
        assert result["exitCode"] == 3
        assert result["kind"] == "command_error"
        assert result["retryable"] is True


def test_git_blocked_in_both_entries() -> None:
    sandbox = LocalSandbox.open("u1", "s1")
    for name in ("sandbox_run_command", "run_shell"):
        result = _call(sandbox, name, {"command": "/usr/bin/git status"})
        assert result["kind"] == "command_error"
        assert "git 工具" in result["error"]


def test_global_browser_kill_blocked_in_all_entries() -> None:
    """按进程名批量杀浏览器：三个入口都拦下，且拒绝发生在执行之前。"""
    sandbox = LocalSandbox.open("u1", "s1")
    command = 'powershell -NoProfile -Command "Get-Process chrome | Stop-Process -Force"'
    for name in ("run_shell", "sandbox_run_command", "sandbox_start_process"):
        result = _call(sandbox, name, {"command": command})
        assert result["kind"] == "command_error", name
        assert "按进程名" in result["error"], name
        assert "stdout" not in result, name


def test_global_browser_kill_blocked_when_split_into_args() -> None:
    """参数拆进 `args` 也要拦住：判定口径是合并后的完整命令行。"""
    sandbox = LocalSandbox.open("u1", "s1")
    result = _call(
        sandbox,
        "run_shell",
        {"command": "taskkill", "args": ["/F", "/IM", "chrome.exe"]},
    )
    assert result["kind"] == "command_error"
    assert "按进程名" in result["error"]


def test_background_returns_job_id_and_is_queryable() -> None:
    async def body() -> None:
        sandbox = LocalSandbox.open("u1", "s1")
        tools = SandboxToolSet(_StaticService(sandbox))
        raw = await tools.execute(
            "run_shell",
            {"command": "echo shell-bg", "runInBackground": True},
            "u1",
            "s1",
            context=sandbox.workspace_context,
        )
        started = json.loads(raw)
        assert started["jobId"].startswith("job_")
        assert started["logPath"]

        status = json.loads(
            await tools.execute(
                "shell_job",
                {"action": "status", "jobId": started["jobId"]},
                "u1",
                "s1",
                context=sandbox.workspace_context,
            )
        )
        assert status["status"] in {jobs.JobStatus.RUNNING, jobs.JobStatus.EXITED}
        assert status["logPath"] == started["logPath"]

    asyncio.run(body())


def test_cwd_relative_is_applied() -> None:
    """cwd 是工作区相对语义：`sub` 指工作区根下的 sub，而不是沙箱根下的 sub。"""
    sandbox = LocalSandbox.open("u1", "s1")
    created = _call(sandbox, "sandbox_make_directory", {"path": "work/sub"})
    assert created.get("path", "").endswith("sub")

    result = _call(sandbox, "run_shell", {"command": "pwd", "cwd": "sub"})
    assert result["exitCode"] == 0
    assert "sub" in result["stdout"]


def test_cwd_escape_is_rejected() -> None:
    sandbox = LocalSandbox.open("u1", "s1")
    for cwd in ("../..", "../../etc", "/etc"):
        result = _call(sandbox, "run_shell", {"command": "pwd", "cwd": cwd})
        assert result["kind"] == "command_error", cwd
        assert "cwd" in result["error"]
        # 拒绝发生在执行之前：没有 stdout 说明命令根本没跑
        assert "stdout" not in result


def test_windows_absolute_cwd_rejected() -> None:
    """`C:\\...` 不是相对路径，也不能被拼成"工作区下名为 C: 的目录"。"""
    if sys.platform != "win32":
        pytest.skip("仅 Windows 语义")
    sandbox = LocalSandbox.open("u1", "s1")
    result = _call(sandbox, "run_shell", {"command": "pwd", "cwd": r"C:\Windows"})
    assert result["kind"] == "command_error"


class _TimeoutProbe:
    """截住 `_run_foreground`，只记录实际用到的超时，不真的起进程。

    这些用例验的是"钳制与回报"这一层契约，不是命令执行。真起进程的话，装了
    ASRT 的机器每条命令都要 65 秒以上，用例会从 0.01 秒变成一分钟，而且结果
    依赖那台机器上装了什么。
    """

    def __init__(self) -> None:
        self.used: list[int] = []

    async def __call__(self, sandbox, **kwargs) -> dict:  # noqa: ANN001, ARG002
        self.used.append(kwargs["timeout_ms"])
        return {"exitCode": 0, "stdout": "", "stderr": "", "sandboxScope": "session"}


def _probe_foreground(monkeypatch: pytest.MonkeyPatch) -> _TimeoutProbe:
    probe = _TimeoutProbe()
    monkeypatch.setattr(SandboxToolSet, "_run_foreground", probe)
    return probe


def test_timeout_over_max_is_clamped_to_hard_cap(monkeypatch) -> None:
    """超上限必须钳到 30 分钟，并回报实际值。"""
    probe = _probe_foreground(monkeypatch)
    result = _call(
        LocalSandbox.open("u1", "s1"), "run_shell",
        {"command": "echo fast", "timeoutMs": 10**9},
    )

    assert probe.used == [MAX_COMMAND_TIMEOUT_MS]
    assert result["timeoutClampedToMs"] == MAX_COMMAND_TIMEOUT_MS


def test_timeout_within_range_reports_no_clamp(monkeypatch) -> None:
    """正常范围**不得**带钳制字段：带了就说明参数被改写过，模型会开始乱猜。"""
    probe = _probe_foreground(monkeypatch)
    result = _call(
        LocalSandbox.open("u1", "s1"), "run_shell",
        {"command": "echo fast", "timeoutMs": 300_000},
    )

    assert probe.used == [300_000]
    assert "timeoutClampedToMs" not in result


def test_timeout_below_minimum_is_raised_to_floor(monkeypatch) -> None:
    """小于下限要抬到下限并回报。

    这一条与"5000ms 不动"相反，是有意为之：Windows + ASRT 每次执行前要先初始化
    隔离层（实测 68s 才出第一个字），模型传 5s 只会得到一条"超时"，看不出是环境
    成本。下限属于环境参数，不是用户可以决定的命令参数。
    """
    probe = _probe_foreground(monkeypatch)
    result = _call(
        LocalSandbox.open("u1", "s1"), "run_shell",
        {"command": "echo fast", "timeoutMs": 5_000},
    )

    assert probe.used == [MIN_COMMAND_TIMEOUT_MS]
    assert result["timeoutClampedToMs"] == MIN_COMMAND_TIMEOUT_MS


def test_legacy_entry_also_caps_timeout(monkeypatch) -> None:
    """旧入口同样封顶。

    `sandbox_run_command` 是 `run_shell` 的别名而不是另一套实现：上限只加在新名字
    上，等于换个工具名就能把一轮调用卡住半小时。
    """
    probe = _probe_foreground(monkeypatch)
    result = _call(
        LocalSandbox.open("u1", "s1"), "sandbox_run_command",
        {"command": "echo fast", "timeoutMs": 10**9},
    )

    assert probe.used == [MAX_COMMAND_TIMEOUT_MS]
    assert result["timeoutClampedToMs"] == MAX_COMMAND_TIMEOUT_MS


@pytest.mark.parametrize("name", ["run_shell", "sandbox_run_command"])
@pytest.mark.parametrize("bad", [0, -1, "", "abc"])
def test_invalid_timeout_rejected_in_both_entries(monkeypatch, name, bad) -> None:
    """非法 `timeoutMs` 在两个入口都必须被拒绝，且不进入执行。

    旧入口曾用 `args.get("timeoutMs") or DEFAULT_COMMAND_TIMEOUT_MS` 兜底：`0` 是
    falsy，被静默替换成默认值；非整数在 `< 1` 比较时抛 `TypeError`，被工具层归成
    `retryable=False` 的系统故障并计入熔断。两种都会让"模型传错参数"伪装成"环境挂了"。
    """
    probe = _probe_foreground(monkeypatch)
    sandbox = LocalSandbox.open("u1", "s1")
    result = _call(sandbox, name, {"command": "echo x", "timeoutMs": bad})
    assert result["kind"] == "command_error", (name, bad)
    assert result["retryable"] is True, (name, bad)
    assert "timeoutMs" in result["error"], (name, bad)
    assert probe.used == [], (name, bad)


@pytest.mark.parametrize("name", ["run_shell", "sandbox_run_command"])
def test_default_timeout_when_omitted(monkeypatch, name) -> None:
    """省略 `timeoutMs` 时两个入口都落到同一个默认值。"""
    probe = _probe_foreground(monkeypatch)
    sandbox = LocalSandbox.open("u1", "s1")
    _call(sandbox, name, {"command": "echo x"})
    assert probe.used == [DEFAULT_COMMAND_TIMEOUT_MS]


def test_background_reports_ignored_timeout() -> None:
    """后台任务没有总超时：传了 timeoutMs 必须回报被忽略，不能静默丢弃。"""
    sandbox = LocalSandbox.open("u1", "s1")
    result = _call(
        sandbox, "run_shell",
        {"command": "echo bg", "runInBackground": True, "timeoutMs": 5_000},
    )
    assert result.get("jobId", "").startswith("job_")
    assert result["timeoutIgnored"] is True
    assert "timeoutClampedToMs" not in result


def test_background_without_timeout_has_no_ignored_flag() -> None:
    sandbox = LocalSandbox.open("u1", "s1")
    result = _call(
        sandbox, "run_shell",
        {"command": "echo bg", "runInBackground": True},
    )
    assert result.get("jobId", "").startswith("job_")
    assert "timeoutIgnored" not in result


def test_empty_command_rejected_in_all_entries() -> None:
    """三个进程入口对空 command 返回同一形状的结构化错误，不抛 ValueError。"""
    sandbox = LocalSandbox.open("u1", "s1")
    for name in ("run_shell", "sandbox_run_command", "sandbox_start_process"):
        result = _call(sandbox, name, {"command": "  "})
        assert result["kind"] == "command_error", name
        assert result["retryable"] is True, name
        assert "command is required" in result["error"], name
        assert "args" in result["suggestion"], name


def test_run_shell_batch_hint_can_be_disabled_for_ab(monkeypatch) -> None:
    """批量提示受 `ETHOS_SHELL_BATCH_HINT` 开关控制，便于 A/B 对照。"""
    sandbox = LocalSandbox.open("u1", "s1")

    def _description() -> str:
        for tool in SandboxToolSet(_StaticService(sandbox)).tool_definitions():
            if tool["function"]["name"] == "run_shell":
                return str(tool["function"]["description"])
        raise AssertionError("run_shell 不在工具清单里")

    monkeypatch.delenv("ETHOS_SHELL_BATCH_HINT", raising=False)
    assert "合并成一条命令" in _description()

    monkeypatch.setenv("ETHOS_SHELL_BATCH_HINT", "0")
    assert "合并成一条命令" not in _description()
