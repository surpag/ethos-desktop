"""按进程名批量结束桌面浏览器的拦截规则。

真实事故（2026-12-23）：模型为清理自己启动的无头 Chrome 执行了
`Get-Process chrome | Stop-Process -Force`，把用户自己正在用的 Chrome 一起杀掉。
这里只测纯函数（不执行任何命令），入口接线由 test_run_shell_tool 覆盖。
"""

from __future__ import annotations

import pytest

from edith_backend.internal.sandbox.process_guard import (
    is_global_browser_kill,
    reject_global_process_kill,
)


@pytest.mark.parametrize(
    "command",
    [
        # 事故现场的写法
        'powershell -NoProfile -Command "Get-Process chrome -ErrorAction SilentlyContinue '
        '| Stop-Process -Force" 2>&1 | head -3',
        "Get-Process chrome | Stop-Process -Force",
        "Stop-Process -Name chrome -Force",
        "spps -n msedge",
        "kill -Name chrome",
        "Get-Process chrome, msedge | ForEach-Object { $_.Kill() }",
        # cmd / Git Bash 下的 taskkill
        "taskkill /F /IM chrome.exe",
        "taskkill //F //IM chrome.exe",
        'taskkill /FI "IMAGENAME eq msedge.exe" /F',
        # POSIX
        "pkill -f chrome",
        "pkill -9 -f 'google-chrome'",
        "killall chrome.exe",
        "kill -9 $(pgrep chrome)",
        "pgrep -f chrome | xargs kill -9",
        # wmic
        "wmic process where name='chrome.exe' delete",
    ],
)
def test_global_browser_kill_detected(command: str) -> None:
    assert is_global_browser_kill(command), command
    rejected = reject_global_process_kill(command)
    assert rejected is not None
    assert rejected["kind"] == "command_error"
    assert rejected["retryable"] is True
    # 引导必须给出正确出路，而不是只说"不行"
    assert "jobId" in rejected["suggestion"] and "pid" in rejected["suggestion"]


@pytest.mark.parametrize(
    "command",
    [
        "echo chrome",
        # 只查看不杀进程：事故里模型前几步就是这么做的
        'tasklist //FI "IMAGENAME eq chrome.exe" 2>&1 | head -20',
        "Get-Process chrome -ErrorAction SilentlyContinue | Select-Object Id, MainWindowTitle",
        "Get-Process chrome | Measure-Object",
        # 按 PID 杀是正确出路
        "taskkill /PID 1234 /T /F",
        "kill -9 1234",
        # 启动自己的无头浏览器
        '"/c/Program Files/Google/Chrome/Application/chrome.exe" --headless '
        "--user-data-dir=chrome-prof3 --dump-dom app_test.html",
        "node tools/build.mjs && bash tools/run-test.sh 900 700",
        "pkill -f my-dev-server",
    ],
)
def test_pid_scoped_and_read_only_commands_allowed(command: str) -> None:
    assert not is_global_browser_kill(command), command
    assert reject_global_process_kill(command) is None
