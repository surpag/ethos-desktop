"""按进程名批量结束桌面浏览器的拦截（`run_shell` / `sandbox_start_process` 共用）。

背景（2026-12-23 真实 trace）：模型为了清掉自己启动的无头 Chrome，执行了
`Get-Process chrome | Stop-Process -Force`——按镜像名杀进程是**全机范围**的，
用户自己正在用的 Chrome 也一并被杀。沙箱的 cwd / 路径约束挡不住这条命令，
因为 shell 本来就不受路径白名单限制。

诚实边界（与 `_reject_git_program` 同一口径）：这只是"引导 + 纵深防御"，
不是安全边界——把杀进程写进脚本文件再执行仍能绕过。真正要传达的是：
本会话启动的进程有明确句柄（`shell_job(action='stop')` / `sandbox_kill_process(pid=...)`），
按名字批量杀从来不是正确做法。
"""

from __future__ import annotations

import re

from ..tools import COMMAND_ERROR

#: 按进程名批量结束时会被拦下的桌面程序（浏览器/桌面壳）。
#: 不含 node / python 这类通用运行时：它们常是本会话自己的开发服务器，
#: 按名字杀也危险，但误拦会让正常的测试清理全部失败。
PROTECTED_IMAGES = (
    "chrome",
    "msedge",
    "firefox",
    "brave",
    "opera",
    "vivaldi",
    "chromium",
    "iexplore",
    "electron",
)

_NAME = r"(?:" + "|".join(PROTECTED_IMAGES) + r")(?:\.exe)?\b"

_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        # PowerShell：Stop-Process -Name chrome / 别名 spps
        rf"\b(?:stop-process|spps)\b[^\n]*?-(?:name|n)\s+['\"]?{_NAME}",
        # PowerShell 管道：Get-Process chrome | Stop-Process / | % { $_.Kill() }
        rf"\b(?:get-process|gps)\b[^\n]{{0,240}}?{_NAME}"
        rf"[^\n]{{0,240}}?\b(?:stop-process|spps|kill)\b",
        rf"\b(?:get-process|gps)\b[^\n]{{0,240}}?{_NAME}"
        rf"[^\n]{{0,240}}?\.(?:kill|terminate)\s*\(",
        # PowerShell 的 kill 别名：kill -Name chrome
        rf"\bkill\b[^\n]*?-(?:name|n)\s+['\"]?{_NAME}",
        # cmd taskkill /IM chrome.exe（Git Bash 下常写成 //IM）
        rf"\btaskkill\b[^\n]*?(?:/|//)im\s+['\"]?{_NAME}",
        # taskkill /FI "IMAGENAME eq chrome.exe"
        rf"\btaskkill\b[^\n]*?imagename\s+eq\s+['\"]?{_NAME}",
        # wmic process where name='chrome.exe' delete
        rf"\bwmic\b[^\n]*?{_NAME}[^\n]*?\bdelete\b",
        # POSIX：pkill / killall 按名字
        rf"\b(?:pkill|killall)\b[^\n;|&]*{_NAME}",
        # kill $(pgrep chrome) / pgrep chrome | xargs kill
        rf"\b(?:kill|killall)\b[^\n]*\bpgrep\b[^\n]*{_NAME}",
        rf"\bpgrep\b[^\n]*{_NAME}[^\n]*\|\s*xargs\b[^\n]*\bkill\b",
    )
)


def is_global_browser_kill(command: str) -> bool:
    """命令是否包含"按名字批量结束桌面浏览器"的写法。"""
    text = command or ""
    return any(pattern.search(text) for pattern in _PATTERNS)


def reject_global_process_kill(command: str) -> dict | None:
    """命中则返回拒绝结果（与 git 拦截同一形状）；未命中返回 None。"""
    if not is_global_browser_kill(command):
        return None
    return {
        "error": (
            "禁止按进程名批量结束桌面程序（chrome / msedge / firefox / electron 等）："
            "这是全机范围的，会把用户自己正在用的浏览器（或桌面应用）一起杀掉，"
            "而不只是本会话启动的实例。"
        ),
        "kind": COMMAND_ERROR,
        "retryable": True,
        "suggestion": (
            "只结束本会话自己启动的进程：先用 shell_job(action='list') 或 "
            "sandbox_list_processes 找到对应 jobId / pid，再 shell_job(action='stop', "
            "jobId=...) 或 sandbox_kill_process(pid=...)。"
            "按名字筛选也不行：你自己的无头浏览器请按具体 PID 结束。"
        ),
    }
