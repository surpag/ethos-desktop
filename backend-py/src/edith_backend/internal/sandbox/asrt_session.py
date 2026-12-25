"""ASRT 长驻会话：用一条 `srt` 进程承载同一策略下的多条前台命令。

**为什么需要**（见 `docs/investigations/windows-srt-per-command-overhead.md`）：
Windows 上 ASRT 的 session 初始化（wfp verify + ACL + 代理）由每个 `srt` 进程
支付一次，实测约 115–150 秒。ETHOS 过去每条命令都新起一个 `srt` 进程，于是
12-19 云上花房 trace 里 63 次 `run_shell` 有 137m50s 花在初始化上（占墙钟
89.7%）。上游没有长驻/复用 CLI 模式，但初始化只发生在 `srt` 进程启动时、
`cleanupAfterCommand()` 只在它退出时调用——只要让一条 `srt` 进程里的 shell
活过多次命令，启动成本就从「每命令一次」变成「每策略一次」。

**为什么用文件队列而不是 stdin**：srt-win 的 `exec` 是两跳登录启动
（`CreateProcessWithLogonW` 到 `srt-sandbox` 账户），子进程拿不到调用方的
stdin（`bash -s` 读到的立即 EOF）。所以命令与输出都走**沙箱根下 `.isolation-cmd/`
里的文件队列**：该目录在模型可见的工作区之外，只有宿主进程与沙箱内常驻 bash
能看到；每条命令仍由独立的 `bash <payload>` 子进程执行（cwd 按命令设置、shell
变量不跨命令泄漏），只是不再重新初始化隔离会话。

**语义边界**（如实说明）：
- 隔离边界不变：命令仍在同一策略的 ASRT 会话内运行（`whoami` 仍是
  `srt-sandbox`，写 `allowWrite` 之外的路径仍被拒），只是不再每条命令重建 session；
- 只有前台、策略指纹一致、且没有逐命令 `envs` 的命令才复用会话；后台任务、
  服务端注入环境（git 凭据等）、策略不同的命令仍走一次性路径；
- 会话只按策略指纹/沙箱根区分；换绑工作区导致策略指纹变化时旧会话不再被命中，
  空闲超过 `SESSION_IDLE_TTL_S` 自动回收；`LocalSandbox.kill()` 与进程退出都会
  结束本会话的全部 ASRT 会话；
- 会话启动失败一律回退一次性 `srt` 路径（仍然是隔离执行，只是重新付一次启动
  成本）；命令执行中途会话死亡不重试（避免重复副作用），按失败返回让模型自救。
"""

from __future__ import annotations

import asyncio
import atexit
import logging
import os
import shutil
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..tools import bump_tool_trace
from . import processes as process_registry

logger = logging.getLogger(__name__)

#: 开关（A/B 与排障用）：设 `0/false/off/no` 关闭会话复用，全部回到一次性 srt。
SESSION_REUSE_ENV = "ETHOS_ASRT_SESSION_REUSE"

#: 会话私有目录：放在沙箱根 `.isolation-cmd/` 下（模型文件工具不可见）。
SESSION_DIR_NAME = ".isolation-cmd"

#: 等待一条新会话就绪的上限（秒）。实测 115–150s；超过说明环境异常，
#: 回退一次性路径（仍受命令超时预算约束）。
SESSION_START_TIMEOUT_S = 240.0

#: 空闲多久由宿主回收会话（秒）。会话空闲时仍持有 srt-win 的 session 记录/ACE，
#: 不能无限期留着。
SESSION_IDLE_TTL_S = 15 * 60.0

#: 沙箱内 watcher 的空闲自退出阈值（秒）：宿主进程被强杀/崩溃时不会再有人写
#: stop 或做回收（ab_run 强杀后端时实测留下过孤儿 srt 会话），watcher 自己结束
#: 才能让 srt 走 cleanupAfterCommand。比宿主回收宽裕，正常路径轮不到它触发。
WATCHER_IDLE_EXIT_S = 30 * 60.0

_POLL_S = 0.02
_CANCEL_GRACE_S = 5.0
_LOG_TAIL_BYTES = 2000
#: 后台启动等待 watcher 写出 winpid/started 的上限（秒）。watcher 每 0.08s 轮询一次。
_BG_LAUNCH_TIMEOUT_S = 30.0

# 常驻 bash 工作循环。协议（全部是文件，无 stdout 哨兵，避免与命令输出冲突）：
#   宿主写 payload / cwd → 原子创建 cmd（信号）→ 循环执行 → 写 out / err / rc
#   → touch done；宿主读完后删除 done。取消：宿主写 cancel，循环 TERM/KILL 子进程。
#   停止：宿主写 stop，循环退出 → bash 退出 → srt 退出。
#
# 后台任务协议（同一会话内，不再每条命令起一个 srt）：
#   宿主创建 `$Q/bg/<id>/`，写 payload / cwd / log 后原子创建 `launch`：
#   循环以子 shell 启动命令（stdout/stderr 直接写日志文件），把 msys pid 写 `pid`、
#   Windows pid 写 `winpid`、touch `started`；子 shell 退出时把退出码写 `rc`。
#   终止：宿主写 `kill`，循环用 taskkill /T /F（win32，有则用）或 kill -9 结束后
#   写 `killed`。宿主存活期间周期写 `$Q/hb`；循环收到 hb 才刷新空闲计时，因此
#   有后台任务时不会因空闲被回收，而宿主失联后仍会在 IDLE 后自退出并清理后台。
#   `bg_tick` 在等前台命令的内层循环里也会调用：前台命令执行期间仍能终止后台进程。
_WATCHER_TEMPLATE = r"""#!/usr/bin/env bash
set +e
Q="__QDIR__"
mkdir -p "$Q/bg"
# 空闲自退出兜底（秒）：宿主进程被强杀/崩溃时不会再有人写 stop 或做回收，
# 会话必须能自己结束，否则 srt 进程与 session/ACE 会无限期挂着。
IDLE="__IDLE__"
last=$SECONDS
# 零子进程等待：每轮轮询不再 fork 一个 sleep（Windows 上每次 fork 几十毫秒；
# 空闲轮询若靠 sleep 会变成每秒几十次进程创建）。fd 3 指向永不关闭的管道，
# read -t 用 select 等超时。
exec 3<> <(:)
tick() { IFS= read -r -t 0.08 -u 3 _ 2>/dev/null || true; }
if command -v taskkill.exe >/dev/null 2>&1; then
  KILLER="taskkill.exe"
elif command -v taskkill >/dev/null 2>&1; then
  KILLER="taskkill"
else
  KILLER=""
fi
kill_bg_pid() {
  local d="$1" p w
  p=$(cat "$d/pid" 2>/dev/null)
  [ -n "$p" ] || return 0
  if [ -n "$KILLER" ]; then
    w=$(cat "$d/winpid" 2>/dev/null)
    "$KILLER" //PID "${w:-$p}" //T //F >/dev/null 2>&1
  else
    kill -KILL "$p" 2>/dev/null
  fi
}
bg_tick() {
  local d bwcwd bwlog bgpid winpid
  if [ -f "$Q/hb" ]; then
    rm -f "$Q/hb"
    last=$SECONDS
  fi
  for d in "$Q"/bg/*; do
    [ -d "$d" ] || continue
    if [ -f "$d/launch" ] && [ ! -f "$d/started" ]; then
      if [ -f "$d/payload" ] && [ -f "$d/cwd" ] && [ -f "$d/log" ]; then
        IFS= read -r bwcwd < "$d/cwd"
        IFS= read -r bwlog < "$d/log"
        (
          cd "$bwcwd" 2>/dev/null || exit 127
          bash "$d/payload" > "$bwlog" 2>&1
          printf '%s\n' "$?" > "$d/rc"
        ) &
        bgpid=$!
        printf '%s\n' "$bgpid" > "$d/pid"
        winpid=$(cat "/proc/$bgpid/winpid" 2>/dev/null)
        [ -n "$winpid" ] || winpid=$bgpid
        printf '%s\n' "$winpid" > "$d/winpid"
        : > "$d/started"
      fi
    fi
    if [ -f "$d/kill" ] && [ ! -f "$d/killed" ]; then
      kill_bg_pid "$d"
      : > "$d/killed"
    fi
  done
}
bg_cleanup() {
  local d
  for d in "$Q"/bg/*; do
    [ -d "$d" ] || continue
    if [ -f "$d/rc" ] || [ -f "$d/killed" ]; then
      continue
    fi
    kill_bg_pid "$d"
    : > "$d/killed"
  done
}
: > "$Q/ready"
while true; do
  if [ -f "$Q/stop" ]; then
    break
  fi
  bg_tick
  if [ -f "$Q/cmd" ]; then
    last=$SECONDS
    # 注意：**不能**在这里删 cancel —— 宿主可能在 watcher 还没领到 cmd 时就已写
    # cancel（命令预算极短），删了它会让超时信号丢失。cancel 的生命周期由宿主
    # 在提交下一条命令前清理。
    rm -f "$Q/done" "$Q/out" "$Q/err" "$Q/rc"
    IFS= read -r cwd < "$Q/cwd"
    rm -f "$Q/cmd"
    cd "$cwd" 2>/dev/null || cd "$Q"
    bash "$Q/payload" > "$Q/out" 2> "$Q/err" &
    pid=$!
    while kill -0 "$pid" 2>/dev/null; do
      bg_tick
      if [ -f "$Q/cancel" ]; then
        kill -TERM "$pid" 2>/dev/null
        sleep 0.2
        kill -KILL "$pid" 2>/dev/null
        break
      fi
      tick
    done
    wait "$pid"
    rc=$?
    printf '%s\n' "$rc" > "$Q/rc"
    : > "$Q/done"
    last=$SECONDS
  fi
  if [ $((SECONDS - last)) -ge "$IDLE" ]; then
    break
  fi
  tick
done
bg_cleanup
exec 3>&-
: > "$Q/stopped"
"""


class AsrtSessionUnavailable(Exception):
    """会话层在**命令开始前**就不可用：调用方应回退一次性执行路径。"""


class AsrtSessionDied(Exception):
    """命令执行中途会话进程退出：不重试（避免重复副作用），按失败返回。"""

    def __init__(self, detail: str, stderr: bytes) -> None:
        super().__init__(detail)
        self.stderr = stderr


@dataclass
class SessionCommandResult:
    """一条会话内命令的结果。stdout/stderr 保持 bytes，由调用方统一解码与路径归一化。"""

    exit_code: int
    stdout: bytes = b""
    stderr: bytes = b""
    timed_out: bool = False


@dataclass(frozen=True)
class SessionBackground:
    """会话内后台任务的文件句柄（宿主侧读 rc 判退出，写 kill 请求终止）。"""

    pid: int
    #: 会话控制目录（`session_dir`）与后台任务目录（`bg_dir`）。
    session_dir: Path
    bg_dir: Path
    #: 退出码文件（子 shell 退出时写入）；存在即表示进程已结束。
    rc_path: Path
    #: 宿主写 `kill` 请求；watcher 结束后写 `killed`。
    kill_path: Path
    killed_path: Path


def session_reuse_enabled() -> bool:
    raw = os.getenv(SESSION_REUSE_ENV, "1").strip().lower()
    return raw not in {"0", "false", "off", "no"}


def prewarm_enabled() -> bool:
    """是否允许在 run 开始时预热 ASRT 长驻会话（与首个 LLM 调用重叠）。

    门控：复用开关开、Win32、预热开关开（`ETHOS_ASRT_PREWARM=0/false/off/no` 关闭）、
    后端配置为 auto/asrt（测试的 host 后端直接跳过，避免无谓建目录）。真正的会话
    预热入口仍会再检查 bash/settings 是否可用。
    """
    if not session_reuse_enabled():
        return False
    if sys.platform != "win32":
        return False
    raw = os.getenv("ETHOS_ASRT_PREWARM", "1").strip().lower()
    if raw in {"0", "false", "off", "no"}:
        return False
    requested = (
        os.getenv("ETHOS_SANDBOX_BACKEND", "auto").strip().lower() or "auto"
    )
    return requested in ("auto", "asrt")


def can_reuse(
    *,
    backend: str,
    settings_path: str,
    background: bool,
    envs: object,
    shell_exe: str | None,
    platform: str | None = None,
) -> bool:
    """是否具备复用会话的前提条件（纯函数，便于单测与 A/B 开关）。

    前台与后台共用同一条长驻会话：后台任务也由会话内 watcher 启动，不再每条
    后台命令各付一次 srt 冷启动（#12 遗留）。`background` 参数保留在签名里：
    调用方用它区分路径，但两者门控一致。

    逐命令 `envs` 不复用：会话进程的受控环境在启动时固定（经 `audit.filter_env`
    过滤），逐命令改环境需要把每个变量重新注入，才能与一次性执行语义完全一致；
    这类调用很少（git 服务端环境、模型显式 envs），走一次性路径更安全。
    """
    if not session_reuse_enabled():
        return False
    if (platform or sys.platform) != "win32":
        return False
    if backend != "asrt":
        return False
    if envs:
        return False
    if not settings_path:
        return False
    return bool(shell_exe)


def _bash_path(path: Path) -> str:
    """真实路径 → Git Bash 能识别的 POSIX 写法（`/c/...`）。"""
    text = path.resolve().as_posix()
    if sys.platform == "win32" and len(text) > 1 and text[1] == ":":
        return "/" + text[0].lower() + text[2:]
    return text


class AsrtShellSession:
    """一条 `srt` 进程 + 沙箱内常驻 bash 工作循环。

    构造参数刻意不依赖 isolation 模块：`argv_for_script` 把 watcher 脚本路径
    变成完整 argv（生产 = `asrt.build_argv(...)`，单测 = `[bash, script]`），
    这样文件队列协议可以在宿主 bash 上快速回归，不必每条用例等 2 分钟 srt 启动。
    """

    def __init__(
        self,
        *,
        argv_for_script: Callable[[Path], list[str]],
        env: dict[str, str],
        root: Path,
        cwd: Path,
        spawn_kwargs: dict[str, Any] | None = None,
        label: str = "",
        idle_seconds: float = WATCHER_IDLE_EXIT_S,
    ) -> None:
        self._argv_for_script = argv_for_script
        self._env = env
        self._root = root
        self._cwd = cwd
        self._spawn_kwargs = spawn_kwargs or {}
        self._label = label
        # 沙箱内 watcher 的空闲自退出阈值：比宿主回收（15 分钟）宽裕一些，
        # 只在宿主失联（被强杀/崩溃）时兜底生效。
        self._idle_seconds = max(1, int(idle_seconds))
        self._proc: asyncio.subprocess.Process | None = None
        self._dir: Path | None = None
        self._log_path: Path | None = None
        self._ready = False
        self._closed = False
        self._lock = asyncio.Lock()
        self._loop = asyncio.get_running_loop()
        self.last_used = time.monotonic()
        #: 本会话启动过的后台任务目录（`session_dir/bg/<id>`）。宿主回收会话时
        #: 只要还有未写 `rc`/`killed` 的条目，就不能按空闲把它掐掉——那等于把
        #: 模型正在用的 dev server 一起带走。
        self._backgrounds: set[Path] = set()

    # ---- 只读属性（诊断/测试/注册表回收用） ----

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    @property
    def ready(self) -> bool:
        return self._ready

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        return self._loop

    @property
    def alive(self) -> bool:
        return (
            not self._closed
            and self._proc is not None
            and self._proc.returncode is None
        )

    def has_live_background(self) -> bool:
        """是否还有未结束的后台任务（用于跳过空闲会话回收）。"""
        live = False
        for bg_dir in list(self._backgrounds):
            exited = (bg_dir / "rc").exists() or (bg_dir / "killed").exists()
            if exited:
                self._backgrounds.discard(bg_dir)
            else:
                live = True
        return live

    # ---- 生命周期 ----

    async def _ensure_started(self, timeout: float | None, startup_grace: float) -> None:
        """确保会话就绪；启动预算按前台命令同一口径计算。

        `timeout` 是**命令本身**的预算：
        - 会话已就绪：不再叠加启动宽限（启动成本已经付过）；
        - 新会话：等就绪期间给 `startup_grace`（或会话启动上限）预算。
        """
        if self._ready:
            return
        start_budget = startup_grace if startup_grace > 0 else SESSION_START_TIMEOUT_S
        if timeout is not None:
            start_budget = min(start_budget + timeout, SESSION_START_TIMEOUT_S)
        else:
            start_budget = SESSION_START_TIMEOUT_S
        await self.start(max(start_budget, 0.1))

    async def start(self, timeout: float) -> None:
        """创建队列目录/脚本、起 `srt` 进程并等到 `ready`。

        失败一律抛 `AsrtSessionUnavailable`（调用方回退一次性路径），且会把
        半启动的进程与目录清理掉。
        """
        if self._proc is not None:
            return
        session_dir = self._root / SESSION_DIR_NAME / f"session-{uuid.uuid4().hex}"
        try:
            session_dir.mkdir(parents=True, exist_ok=True)
            watcher = session_dir / "watcher.sh"
            watcher.write_text(
                _WATCHER_TEMPLATE.replace("__QDIR__", _bash_path(session_dir)).replace(
                    "__IDLE__", str(self._idle_seconds)
                ),
                encoding="utf-8",
                newline="\n",
            )
            self._dir = session_dir
            self._log_path = session_dir / "session.log"
            argv = self._argv_for_script(watcher)
            # 子进程输出直接落文件（PIPE 要额外 drain 任务，失败时也更难排障）
            with open(self._log_path, "wb") as handle:  # noqa: ASYNC230 - 毫秒级本地文件打开，不阻塞事件循环
                kwargs: dict[str, Any] = {
                    "cwd": str(self._cwd),
                    "env": self._env,
                    "stdin": asyncio.subprocess.DEVNULL,
                    "stdout": handle,
                    "stderr": asyncio.subprocess.STDOUT,
                    **self._spawn_kwargs,
                }
                try:
                    self._proc = await asyncio.create_subprocess_exec(*argv, **kwargs)
                except OSError as exc:
                    bump_tool_trace("shell_spawn_failures")
                    raise AsrtSessionUnavailable(f"启动隔离会话失败: {exc}") from exc
            bump_tool_trace("shell_spawns")
        except AsrtSessionUnavailable:
            await self._discard()
            raise
        except OSError as exc:
            await self._discard()
            raise AsrtSessionUnavailable(f"准备隔离会话目录失败: {exc}") from exc

        deadline = time.monotonic() + max(timeout, 0.1)
        ready_file = session_dir / "ready"
        while True:
            if ready_file.exists():
                self._ready = True
                self.last_used = time.monotonic()
                return
            proc = self._proc
            if proc is not None and proc.returncode is not None:
                detail = self._exit_detail("隔离会话启动期间退出")
                await self._discard()
                raise AsrtSessionUnavailable(detail)
            if time.monotonic() >= deadline:
                detail = self._exit_detail("等待隔离会话就绪超时")
                await self._discard()
                raise AsrtSessionUnavailable(detail)
            await asyncio.sleep(_POLL_S)

    async def run(
        self,
        command: str,
        *,
        cwd_bash: str,
        timeout: float | None,
        startup_grace: float = 0.0,
    ) -> SessionCommandResult:
        """在会话内执行一条命令（串行；自动等待会话就绪）。

        `timeout` 是**命令本身**的预算，从命令提交之后开始计时：
        - 会话已就绪（复用）：不再叠加任何启动宽限（启动成本已经付过）；
        - 新会话：等就绪期间额外给 `startup_grace` 预算（ASRT 初始化一次），
          就绪后才开始计命令预算。
        """
        async with self._lock:
            if self._closed:
                raise AsrtSessionUnavailable("隔离会话已关闭")
            await self._ensure_started(timeout, startup_grace)
            assert self._dir is not None
            deadline = (
                time.monotonic() + timeout if timeout is not None else None
            )
            return await self._run_locked(
                command, cwd_bash=cwd_bash, deadline=deadline
            )

    async def launch_background(
        self,
        command: str,
        *,
        cwd_bash: str,
        log_bash: str,
        startup_grace: float = 0.0,
    ) -> SessionBackground:
        """在本会话内启动一条后台命令（不等待命令本身结束，立即返回 pid）。

        与前台共用同一条长驻 `srt` 会话：命令由 watcher 以子 shell 启动，输出直接
        写 `log_bash`，退出码落 `rc` 文件。返回值里的 pid 是 **Windows PID**
        （沙箱内进程在宿主命名空间里的真实 pid），宿主进程台账用它做模型可见标识；
        终止必须通过 `kill` 文件交给会话内 watcher（宿主无权直接结束 srt-sandbox
        账户下的进程，也避免 PID 复用误杀）。
        """
        async with self._lock:
            if self._closed:
                raise AsrtSessionUnavailable("隔离会话已关闭")
            await self._ensure_started(None, startup_grace)
            return await self._launch_background_locked(
                command, cwd_bash=cwd_bash, log_bash=log_bash
            )

    async def _launch_background_locked(
        self,
        command: str,
        *,
        cwd_bash: str,
        log_bash: str,
    ) -> SessionBackground:
        assert self._dir is not None
        session_dir = self._dir
        bg_dir = session_dir / "bg" / uuid.uuid4().hex
        bg_dir.mkdir(parents=True, exist_ok=True)
        (bg_dir / "payload").write_text(command + "\n", encoding="utf-8", newline="\n")
        (bg_dir / "cwd").write_text(cwd_bash, encoding="utf-8", newline="\n")
        (bg_dir / "log").write_text(log_bash, encoding="utf-8", newline="\n")
        marker = bg_dir / "launch.tmp"
        marker.write_text("1", encoding="utf-8")
        os.replace(marker, bg_dir / "launch")

        deadline = time.monotonic() + _BG_LAUNCH_TIMEOUT_S
        started = bg_dir / "started"
        while True:
            if started.exists():
                try:
                    pid = int((bg_dir / "winpid").read_text(encoding="utf-8").strip())
                except (OSError, ValueError):
                    pid = 0
                if pid > 0:
                    self._backgrounds.add(bg_dir)
                    self.last_used = time.monotonic()
                    return SessionBackground(
                        pid=pid,
                        session_dir=session_dir,
                        bg_dir=bg_dir,
                        rc_path=bg_dir / "rc",
                        kill_path=bg_dir / "kill",
                        killed_path=bg_dir / "killed",
                    )
            proc = self._proc
            if proc is not None and proc.returncode is not None:
                stderr = self._log_tail()
                detail = self._exit_detail("隔离会话在后台启动期间退出")
                self._closed = True
                raise AsrtSessionDied(detail, stderr)
            if time.monotonic() >= deadline:
                stderr = self._log_tail()
                self._closed = True
                raise AsrtSessionDied("等待后台进程启动超时", stderr)
            await asyncio.sleep(_POLL_S)

    async def _run_locked(
        self,
        command: str,
        *,
        cwd_bash: str,
        deadline: float | None,
    ) -> SessionCommandResult:
        assert self._dir is not None
        q = self._dir
        payload = q / "payload"
        (q / "done").unlink(missing_ok=True)
        (q / "cancel").unlink(missing_ok=True)
        payload.write_text(command + "\n", encoding="utf-8", newline="\n")
        (q / "cwd").write_text(cwd_bash, encoding="utf-8", newline="\n")
        marker_tmp = q / "cmd.tmp"
        marker_tmp.write_text("1", encoding="utf-8")
        os.replace(marker_tmp, q / "cmd")

        done = q / "done"
        timed_out = False
        try:
            while True:
                if done.exists():
                    break
                proc = self._proc
                if proc is not None and proc.returncode is not None:
                    stderr = self._log_tail()
                    detail = self._exit_detail("隔离会话在命令执行中退出")
                    self._closed = True
                    raise AsrtSessionDied(detail, stderr)
                if deadline is not None and time.monotonic() >= deadline:
                    timed_out = True
                    try:
                        (q / "cancel").write_text("1", encoding="utf-8")
                    except OSError:
                        pass
                    if not await self._await_done(done, _CANCEL_GRACE_S):
                        # 取消信号没被响应：结束会话，命令按超时返回
                        await self.close()
                        return SessionCommandResult(exit_code=124, timed_out=True)
                    break
                await asyncio.sleep(_POLL_S)
        except asyncio.CancelledError:
            await self._cancel_current()
            raise

        stdout, stderr, exit_code = self._read_result(q)
        done.unlink(missing_ok=True)
        (q / "cancel").unlink(missing_ok=True)
        self.last_used = time.monotonic()
        if timed_out:
            return SessionCommandResult(exit_code=124, timed_out=True)
        return SessionCommandResult(exit_code=exit_code, stdout=stdout, stderr=stderr)

    async def _await_done(self, done: Path, grace: float) -> bool:
        end = time.monotonic() + grace
        while time.monotonic() < end:
            if done.exists():
                return True
            proc = self._proc
            if proc is not None and proc.returncode is not None:
                return False
            await asyncio.sleep(_POLL_S)
        return done.exists()

    async def _cancel_current(self) -> None:
        """外层任务被取消（用户点停止/run 取消）：让沙箱内当前子命令也结束。"""
        q = self._dir
        if q is None:
            return
        try:
            (q / "cancel").write_text("1", encoding="utf-8")
        except OSError:
            return
        try:
            ok = await self._await_done(q / "done", _CANCEL_GRACE_S)
        except asyncio.CancelledError:
            ok = False
        if not ok:
            await self.close()

    def _read_result(self, q: Path) -> tuple[bytes, bytes, int]:
        def _read(name: str) -> bytes:
            try:
                return (q / name).read_bytes()
            except OSError:
                return b""

        try:
            rc = int((q / "rc").read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            rc = 1
        return _read("out"), _read("err"), rc

    async def close(self) -> None:
        """结束会话：先请 watcher 自己退出（正常路径），超时再杀进程树。"""
        self._closed = True
        proc = self._proc
        if proc is not None and proc.returncode is None:
            if self._dir is not None:
                try:
                    (self._dir / "stop").write_text("1", encoding="utf-8")
                except OSError:
                    pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except TimeoutError:
                process_registry.terminate_tree(proc.pid)
                await self._wait_proc(proc, 3.0)
            except RuntimeError:
                # 跨事件循环：Process 的 waiter 绑在别的循环上，进程树同步结束
                process_registry.terminate_tree(proc.pid)
        self._cleanup_dir()

    async def _wait_proc(self, proc: asyncio.subprocess.Process, timeout: float) -> None:
        try:
            await asyncio.wait_for(proc.wait(), timeout=timeout)
        except (TimeoutError, RuntimeError, asyncio.CancelledError):
            pass

    async def _discard(self) -> None:
        self._closed = True
        proc = self._proc
        if proc is not None and proc.returncode is None:
            process_registry.terminate_tree(proc.pid)
            await self._wait_proc(proc, 3.0)
        self._proc = None
        self._cleanup_dir()

    def _cleanup_dir(self) -> None:
        if self._dir is not None:
            shutil.rmtree(self._dir, ignore_errors=True)

    def _log_tail(self) -> bytes:
        if self._log_path is None:
            return b""
        try:
            return self._log_path.read_bytes()[-_LOG_TAIL_BYTES:]
        except OSError:
            return b""

    def _exit_detail(self, prefix: str) -> str:
        code = self._proc.returncode if self._proc is not None else None
        text = f"{prefix}（exit={code}）"
        tail = self._log_tail().decode("utf-8", "replace").strip()
        if tail:
            text = f"{text}: {tail}"
        return text


# ---- 进程级会话注册表 ----
#
# LocalSandbox 每次工具调用都会新建（Service.workspace），会话不能挂在实例上；
# 也不能像后台进程台账那样持久化（会话绑在当前后端进程与事件循环上，跨进程
# 不可恢复）。因此用模块级内存表，键里带 owner / 事件循环 / 策略指纹，并在
# 进程退出与 LocalSandbox.kill() 时结束。


@dataclass(frozen=True)
class _SessionKey:
    owner: tuple[str, str]
    loop_id: int
    root: str
    policy_digest: str
    policy_version: str
    settings_path: str
    shell_exe: str


_sessions: dict[_SessionKey, AsrtShellSession] = {}
_locks: dict[_SessionKey, asyncio.Lock] = {}
_atexit_registered = False


def _prune(now: float) -> None:
    """清理已死循环/已退出/空闲过期的会话。"""
    for key, session in list(_sessions.items()):
        loop_dead = not session.loop.is_running()
        live_bg = session.has_live_background()
        stale = (now - session.last_used) > SESSION_IDLE_TTL_S and not live_bg
        dead = session.closed or not session.alive
        if not (loop_dead or stale or dead):
            continue
        _sessions.pop(key, None)
        _locks.pop(key, None)
        _terminate_sync(session)
        session._cleanup_dir()


def _kill_backgrounds_sync(session: AsrtShellSession, timeout: float = 3.0) -> None:
    """同步请求会话内所有后台任务终止，并等 watcher 写出 `killed`（有上限）。

    `_terminate_sync` 会直接结束 srt 进程树，来不及走 watcher 的清理逻辑；
    先写 `kill` 让 watcher 用 taskkill 带走后台子进程树，避免留下孤儿。
    """
    session_dir = session._dir
    if session_dir is None:
        return
    pending: list[Path] = []
    for bg_dir in list(session._backgrounds):
        if not bg_dir.is_dir():
            continue
        if (bg_dir / "rc").exists() or (bg_dir / "killed").exists():
            continue
        try:
            (bg_dir / "kill").write_text("1", encoding="utf-8")
        except OSError:
            continue
        pending.append(bg_dir)
    if not pending:
        return
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        remaining = [
            d for d in pending
            if not (d / "killed").exists() and not (d / "rc").exists()
        ]
        if not remaining:
            return
        pending = remaining
        time.sleep(0.05)


def _terminate_sync(session: AsrtShellSession) -> None:
    _kill_backgrounds_sync(session)
    proc = session._proc
    if proc is not None and proc.returncode is None:
        try:
            process_registry.terminate_tree(proc.pid)
        except Exception:
            logger.debug("asrt_session_terminate_failed", exc_info=True)


def _shutdown_all_sync() -> None:
    for session in list(_sessions.values()):
        _terminate_sync(session)
        session._cleanup_dir()
    _sessions.clear()
    _locks.clear()


atexit.register(_shutdown_all_sync)


async def close_owner(owner: tuple[str, str]) -> None:
    """结束某会话所有沙箱的全部 ASRT 长驻会话（LocalSandbox.kill 调用）。"""
    for key, session in list(_sessions.items()):
        if key.owner != owner:
            continue
        _sessions.pop(key, None)
        _locks.pop(key, None)
        try:
            await session.close()
        except Exception:  # noqa: BLE001
            _terminate_sync(session)


def _session_key(
    *,
    owner: tuple[str, str],
    sandbox_root: Path,
    policy_digest: str,
    policy_version: str,
    settings_path: str,
    shell_exe: str,
) -> _SessionKey:
    return _SessionKey(
        owner=owner,
        loop_id=id(asyncio.get_running_loop()),
        root=str(Path(sandbox_root).resolve()),
        policy_digest=policy_digest,
        policy_version=policy_version,
        settings_path=str(Path(settings_path).resolve()),
        shell_exe=shell_exe,
    )


def _session_lock(key: _SessionKey) -> asyncio.Lock:
    _prune(time.monotonic())
    lock = _locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _locks[key] = lock
    return lock


async def _acquire_session(
    key: _SessionKey,
    *,
    argv_for_script: Callable[[Path], list[str]],
    env: dict[str, str],
    sandbox_root: Path,
    spawn_kwargs: dict[str, Any] | None,
    policy_digest: str,
) -> AsrtShellSession:
    session = _sessions.get(key)
    if session is not None and not session.alive:
        _sessions.pop(key, None)
        try:
            await session.close()
        except Exception:
            logger.debug("asrt_session_close_failed", exc_info=True)
        session = None
    if session is None:
        session = AsrtShellSession(
            argv_for_script=argv_for_script,
            env=env,
            root=sandbox_root,
            cwd=sandbox_root,
            spawn_kwargs=spawn_kwargs,
            label=policy_digest[:12],
        )
        _sessions[key] = session
    return session


async def run_session_command(
    *,
    owner: tuple[str, str],
    sandbox_root: Path,
    policy_digest: str,
    policy_version: str,
    settings_path: str,
    shell_exe: str,
    env: dict[str, str],
    work_dir_bash: str,
    argv_for_script: Callable[[Path], list[str]],
    command: str,
    timeout: float | None,
    startup_grace: float = 0.0,
    spawn_kwargs: dict[str, Any] | None = None,
) -> SessionCommandResult:
    """在（必要时新建的）同策略 ASRT 长驻会话里执行一条前台命令。

    - 启动失败（`srt` 起不来/就绪超时）抛 `AsrtSessionUnavailable`，调用方回退一次性路径；
    - 执行中途会话死亡不重试，返回失败结果（stderr 带会话日志尾部）。
    """
    key = _session_key(
        owner=owner,
        sandbox_root=sandbox_root,
        policy_digest=policy_digest,
        policy_version=policy_version,
        settings_path=settings_path,
        shell_exe=shell_exe,
    )
    lock = _session_lock(key)
    async with lock:
        session = await _acquire_session(
            key,
            argv_for_script=argv_for_script,
            env=env,
            sandbox_root=sandbox_root,
            spawn_kwargs=spawn_kwargs,
            policy_digest=policy_digest,
        )
        was_ready = session.ready
        try:
            result = await session.run(
                command,
                cwd_bash=work_dir_bash,
                timeout=timeout,
                startup_grace=startup_grace,
            )
        except AsrtSessionUnavailable:
            # 命令还没开始执行：移除半成品会话，交给调用方回退一次性路径
            if _sessions.get(key) is session:
                _sessions.pop(key, None)
            try:
                await session.close()
            except Exception:
                logger.debug("asrt_session_close_failed", exc_info=True)
            raise
        except AsrtSessionDied as exc:
            if _sessions.get(key) is session:
                _sessions.pop(key, None)
            return SessionCommandResult(
                exit_code=1,
                stderr=exc.stderr or str(exc).encode("utf-8", "replace"),
            )
        if was_ready and not result.timed_out:
            bump_tool_trace("shell_session_reuses")
        if _sessions.get(key) is session and not session.alive:
            _sessions.pop(key, None)
        return result


async def run_session_background(
    *,
    owner: tuple[str, str],
    sandbox_root: Path,
    policy_digest: str,
    policy_version: str,
    settings_path: str,
    shell_exe: str,
    env: dict[str, str],
    work_dir_bash: str,
    log_bash: str,
    argv_for_script: Callable[[Path], list[str]],
    command: str,
    startup_grace: float = 0.0,
    spawn_kwargs: dict[str, Any] | None = None,
) -> SessionBackground:
    """在与前台同一策略/同一条 ASRT 长驻会话里启动一条后台命令。

    与前台共用会话键，所以模型先跑过前台命令时，后台启动不再付 srt 冷启动；
    会话尚未建立时才按启动预算等一次初始化。启动前提不满足（会话起不来）
    抛 `AsrtSessionUnavailable`，调用方回退一次性 srt（既有行为）；会话就绪后
    启动阶段失败抛 `AsrtSessionDied`（可能已产生副作用，不再回退）。
    """
    key = _session_key(
        owner=owner,
        sandbox_root=sandbox_root,
        policy_digest=policy_digest,
        policy_version=policy_version,
        settings_path=settings_path,
        shell_exe=shell_exe,
    )
    lock = _session_lock(key)
    async with lock:
        session = await _acquire_session(
            key,
            argv_for_script=argv_for_script,
            env=env,
            sandbox_root=sandbox_root,
            spawn_kwargs=spawn_kwargs,
            policy_digest=policy_digest,
        )
        was_ready = session.ready
        try:
            handle = await session.launch_background(
                command,
                cwd_bash=work_dir_bash,
                log_bash=log_bash,
                startup_grace=startup_grace,
            )
        except AsrtSessionUnavailable:
            # 会话还没起来、后台命令尚未提交：移除半成品，交给调用方回退一次性路径
            if _sessions.get(key) is session:
                _sessions.pop(key, None)
            _locks.pop(key, None)
            try:
                await session.close()
            except Exception:
                logger.debug("asrt_session_close_failed", exc_info=True)
            raise
        except AsrtSessionDied:
            if _sessions.get(key) is session:
                _sessions.pop(key, None)
            _locks.pop(key, None)
            try:
                await session.close()
            except Exception:
                logger.debug("asrt_session_close_failed", exc_info=True)
            raise
        if was_ready:
            bump_tool_trace("shell_background_session_reuses")
        bump_tool_trace("shell_background_session_launches")
        return handle


__all__ = [
    "SESSION_IDLE_TTL_S",
    "SESSION_REUSE_ENV",
    "SESSION_START_TIMEOUT_S",
    "AsrtSessionDied",
    "AsrtSessionUnavailable",
    "AsrtShellSession",
    "SessionBackground",
    "SessionCommandResult",
    "can_reuse",
    "close_owner",
    "run_session_background",
    "run_session_command",
    "session_reuse_enabled",
]
