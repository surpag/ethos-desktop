"""后台任务的「下一步」引导：把已经具备的能力，在对的时刻指给模型。

为什么这些提示不在系统提示里：
    系统提示是静态的，它无法在「你刚启动了一个 dev server」或「你正在 `sleep 5`
    等它起来」这个**具体时刻**说话。工具结果是模型决策链上唯一的实时出口——
    它刚拿到 jobId，下一句要写什么，在这里说一句比在 prompt 里写十句更有效。

三条纪律：
1. **只提示，不改写、不拦截**：命令照常执行、结果原样返回，只在旁边加一个
   `nextStep` 字段。改写命令会破坏模型对"我执行了什么"的预期，比不提示更糟。
2. **不把所有后台任务都推向 `shell_job(wait)`**：`wait` 等的是**进程退出**，
   而不是服务就绪。HTTP server / dev server 根本不会退出，对它用 wait 等于
   等到超时——这比 `sleep` 更浪费。
3. **判断不了就说不确定**：宁可给一条覆盖两种分支的提示，也不要猜错类型后
   给出一条自信的错指令。

分类与措辞都放在这里（纯函数、无 IO），因为"哪条建议给哪种任务"是策略，
而策略必须能被单测钉住——它散在 tools.py 的分支里就没人管了。
"""

from __future__ import annotations

import re
import shlex

#: 会自己结束、且退出码有意义的任务（构建 / 测试 / 一次性脚本）。
JOB_KIND_TASK = "task"
#: 常驻服务（HTTP server / dev server）：进程不退出，判据是「端口能连、请求能通」。
JOB_KIND_SERVER = "server"
#: 判不出来（例如 `python main.py`）：两条路都可能，提示里把两条都给出来。
JOB_KIND_UNKNOWN = "unknown"

# 顺序有意义：先判「确定的有限任务」，再判「服务」。
# 反例：`pytest tests/test_server.py` 命中 "server"，但它显然是一次测试运行。
_TASK_HINTS = (
    "pytest",
    "unittest",
    "npm test",
    "npm run build",
    "npm run test",
    "npm run lint",
    "npm run typecheck",
    "yarn build",
    "yarn test",
    "pnpm build",
    "pnpm test",
    "vite build",
    "cargo build",
    "cargo test",
    "cargo run",
    "go build",
    "go test",
    "go run",
    "mvn ",
    "gradle",
    "dotnet build",
    "dotnet test",
    "make ",
    "tsc",
    "eslint",
    "ruff",
    "pip install",
    "npm install",
    "npm ci",
    "yarn install",
    "pnpm install",
    "poetry install",
    "tar ",
    "zip ",
)

_SERVER_HINTS = (
    "http.server",
    "http-server",
    "server",
    "serve",
    "uvicorn",
    "gunicorn",
    "flask run",
    "rails server",
    "php -s",
    "npm start",
    "npm run dev",
    "npm run serve",
    "yarn dev",
    "yarn start",
    "pnpm dev",
    "pnpm start",
    "vite",
    "next dev",
    "nuxt dev",
    "ng serve",
    "webpack serve",
    "docker run",
)

# `sleep 3` / `sleep 2s` / `Start-Sleep -Seconds 3`；cmd 的 `timeout /t 3` 单独处理。
_DURATION_RE = re.compile(r"^\d+(?:\.\d+)?(?:ms|s|m|h)?$", re.IGNORECASE)
_SEGMENT_SPLIT_RE = re.compile(r"&&|\|\||[;|\n]")
_SHELL_SLEEP = {"sleep"}
_WINDOWS_SLEEP = {"start-sleep"}


def classify(command: str) -> str:
    """按命令行猜任务类型。猜错只会让提示不够精确，不会改变任何执行行为。"""
    text = (command or "").lower()
    if not text.strip():
        return JOB_KIND_UNKNOWN
    if any(hint in text for hint in _TASK_HINTS):
        return JOB_KIND_TASK
    if any(hint in text for hint in _SERVER_HINTS):
        return JOB_KIND_SERVER
    return JOB_KIND_UNKNOWN


def _program_of(segment: str) -> tuple[str, list[str]]:
    """取一段命令的程序名与参数（解析失败时退回按空白切分）。"""
    try:
        tokens = shlex.split(segment)
    except ValueError:
        tokens = segment.split()
    if not tokens:
        return "", []
    program = tokens[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    return program, tokens[1:]


def looks_like_sleep_wait(command: str) -> bool:
    """命令里是否有**明确的**固定等待（`sleep N` / `Start-Sleep` / `timeout /t N`）。

    刻意只认「命令首词就是 sleep」的形式，而不是「字符串里含 sleep」：
    `python -c "time.sleep(3)"`、`grep sleep app.py` 都不该被当成轮询等待——
    把一个不是等待的命令说成等待，模型只会困惑。
    """
    for raw in _SEGMENT_SPLIT_RE.split(command or ""):
        segment = raw.strip()
        if not segment:
            continue
        program, args = _program_of(segment)
        if (program in _SHELL_SLEEP or program in _WINDOWS_SLEEP) and any(
            _DURATION_RE.match(arg) for arg in args if not arg.startswith("-")
        ):
            return True
        if program == "timeout" and any(arg.lower().startswith("/t") for arg in args):
            # cmd 的 `timeout /t 5` 就是 sleep；unix 的 `timeout 5 <cmd>` 不是。
            return True
    return False


def next_step(kind: str, *, job_id: str, max_wait_ms: int) -> str:
    """后台启动后的下一步建议。`job_id` 已带在文案里，模型不必回头翻历史。"""
    if kind == JOB_KIND_SERVER:
        return (
            f"任务已在后台启动（jobId={job_id}，类型：常驻服务）。它不会自己退出，"
            "**不要用 shell_job(action='wait') 等它结束**——那是在等进程退出，不是等服务就绪。"
            "下一步：做端口或 HTTP 就绪探测（例如 run_shell 里执行 "
            "`curl -sf http://127.0.0.1:<端口>/`），起不来时用 "
            f"shell_job(action='logs', jobId='{job_id}') 看报错。"
        )
    if kind == JOB_KIND_TASK:
        return (
            f"任务已在后台启动（jobId={job_id}，类型：有限时长任务）。下一步：用 "
            f"shell_job(action='wait', jobId='{job_id}', waitMs={max_wait_ms}) 等它结束"
            "——服务端等待不占模型轮次，任务提前结束会立即返回；拿到 exitCode 再判断成败。"
            "不要 sleep 固定时长后重复执行原命令。"
        )
    return (
        f"任务已在后台启动（jobId={job_id}）。先判断它会不会自己结束："
        f"构建/测试/脚本用 shell_job(action='wait', jobId='{job_id}') 等退出码；"
        "常驻服务（HTTP / dev server）不会退出，用 shell_job(action='logs') 看是否就绪，"
        "或直接做端口/HTTP 探测。不要用固定 sleep 反复重跑原命令。"
    )


def sleep_wait_hint(jobs: list[tuple[str, str]]) -> str:
    """检测到固定等待、且会话里还有运行中的后台任务时的建议。

    `jobs` 是 `(job_id, command)` 的短列表（调用方截断）。文案只给建议：
    「wait 还是探测」取决于任务类型，而不是取决于我们此刻的心情。
    """
    listing = (
        "；".join(f"{job_id}（{cmd[:60]}）" for job_id, cmd in jobs) or "（未取到 id）"
    )
    return (
        f"检测到本会话有运行中的后台任务：{listing}。\n"
        "建议不要用 sleep 固定等待：会自己结束的任务（构建/测试/脚本）用 "
        "shell_job(action='wait', jobId=...)，它由服务端等、不占模型轮次；"
        "HTTP / 开发服务器不会退出，用 shell_job(action='logs') 看报错或用端口/HTTP 探测确认就绪，"
        "不要重复执行原命令。"
    )


__all__ = [
    "JOB_KIND_SERVER",
    "JOB_KIND_TASK",
    "JOB_KIND_UNKNOWN",
    "classify",
    "looks_like_sleep_wait",
    "next_step",
    "sleep_wait_hint",
]
