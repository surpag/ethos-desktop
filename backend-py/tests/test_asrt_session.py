"""ASRT 长驻会话（#12 根因改造）：门控、文件队列协议、超时/取消、按策略复用。

协议层用例在宿主 bash 上跑（`argv_for_script` 注入 `[bash, watcher]`，不经 srt），
所以不用每条命令等 2 分钟；真实 srt 的端到端验证放在 `docs/engineering` 的
验收记录里（受环境限制，不进单测）。
"""

from __future__ import annotations

import asyncio
import os
import platform as platform_module
import shutil
from pathlib import Path

import pytest

from edith_backend.internal.sandbox import asrt_session, jobs, processes


@pytest.fixture(autouse=True)
def _isolate_data(tmp_path, monkeypatch):
    """台账/Job 落盘指向临时目录，且每个用例前后清空内存状态。"""
    data_dir = tmp_path / "data"
    monkeypatch.setenv("ETHOS_DATA_DIR", str(data_dir))
    processes.registry._by_owner.clear()
    jobs.reset()
    try:
        yield
    finally:
        processes.release_all()
        processes.registry._by_owner.clear()
        jobs.reset()


def _bash() -> str:
    """必须是 bash（watcher 用了 bash 的 `kill -0`/管道语义）；没有就跳过。"""
    if platform_module.system() == "Windows":
        from edith_backend.internal.sandbox.local import POSIX_SHELL

        if POSIX_SHELL:
            return POSIX_SHELL
    found = shutil.which("bash")
    if not found:
        pytest.skip("本机没有 bash，无法验证会话文件队列协议")
    return found


def _env() -> dict[str, str]:
    env = dict(os.environ)
    # 从 IDE/Agent 宿主启动 pytest 时会带 BASH_ENV（宿主的 rm/unlink 包装函数），
    # 它会在非交互 bash 里把 `rm` 变成外部 shim 而卡住文件队列；去掉才能反映真实环境。
    for key in ("BASH_ENV", "CODEBUDDY_SAFE_DELETE_SHIM_DIR"):
        env.pop(key, None)
    if platform_module.system() == "Windows":
        from edith_backend.internal.sandbox.local import _shell_path

        env["PATH"] = _shell_path()
    return env


def _bash_path(path: Path) -> str:
    return asrt_session._bash_path(path)


def test_can_reuse_gates(monkeypatch: pytest.MonkeyPatch) -> None:
    """只有"开着开关 + Win32 + asrt + 无逐命令 envs + 有 settings/shell"才复用。

    前台与后台共用同一条长驻会话（#12 遗留：后台任务不再每条各起一次 srt）。
    """
    base: dict[str, object] = {
        "backend": "asrt",
        "settings_path": "settings.json",
        "background": False,
        "envs": None,
        "shell_exe": "bash",
        "platform": "win32",
    }
    monkeypatch.delenv(asrt_session.SESSION_REUSE_ENV, raising=False)
    assert asrt_session.can_reuse(**base)  # type: ignore[arg-type]

    monkeypatch.setenv(asrt_session.SESSION_REUSE_ENV, "0")
    assert not asrt_session.can_reuse(**base)  # type: ignore[arg-type]

    monkeypatch.setenv(asrt_session.SESSION_REUSE_ENV, "1")
    assert asrt_session.can_reuse(**base)  # type: ignore[arg-type]
    # 后台任务同样允许复用长驻会话
    assert asrt_session.can_reuse(**{**base, "background": True})  # type: ignore[arg-type]
    for override in (
        {"backend": "host"},
        {"backend": "unsafe-host"},
        {"envs": {"CI": "1"}},
        {"platform": "linux"},
        {"settings_path": ""},
        {"shell_exe": None},
    ):
        assert not asrt_session.can_reuse(**{**base, **override}), override  # type: ignore[arg-type]


def test_session_background_launch_exit_code_and_log(tmp_path: Path) -> None:
    """会话内后台启动：不阻塞、日志落文件、退出码通过 rc 回传、会话仍可复用。"""
    bash = _bash()
    root = tmp_path / "sandbox"
    root.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    log_path = root / ".isolation-logs" / "bg.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    cwd_bash = _bash_path(work)
    log_bash = asrt_session._bash_path(log_path)

    async def go() -> None:
        session = asrt_session.AsrtShellSession(
            argv_for_script=lambda script: [bash, str(script)],
            env=_env(),
            root=root,
            cwd=root,
        )
        try:
            await session.start(30)
            handle = await session.launch_background(
                "echo bg-hello; sleep 0.2; exit 5",
                cwd_bash=cwd_bash,
                log_bash=log_bash,
                startup_grace=10.0,
            )
            assert handle.pid > 0
            assert not handle.rc_path.exists()
            deadline = asyncio.get_running_loop().time() + 20
            while not handle.rc_path.exists() and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.05)
            assert handle.rc_path.exists(), "后台任务没有写 rc 退出文件"
            assert processes.session_exit_code(str(handle.rc_path)) == 5
            assert "bg-hello" in log_path.read_text(encoding="utf-8", errors="replace")
            # 后台任务不影响会话本身：前台命令仍然可以执行（同一个 srt 进程）
            after = await session.run("echo fg-after-bg", cwd_bash=cwd_bash, timeout=15)
            assert after.exit_code == 0 and b"fg-after-bg" in after.stdout
            assert session.alive
        finally:
            await session.close()

    asyncio.run(go())


def test_session_background_kill_via_watcher(tmp_path: Path) -> None:
    """终止会话内后台任务：写 kill → watcher 结束进程树并写 killed；会话保持可用。"""
    bash = _bash()
    root = tmp_path / "sandbox"
    root.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    marker = work / "started.txt"
    log_path = root / ".isolation-logs" / "bg-kill.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    cwd_bash = _bash_path(work)
    log_bash = asrt_session._bash_path(log_path)
    command = f"echo started > '{_bash_path(marker)}'; sleep 30"

    async def go() -> None:
        session = asrt_session.AsrtShellSession(
            argv_for_script=lambda script: [bash, str(script)],
            env=_env(),
            root=root,
            cwd=root,
        )
        try:
            await session.start(30)
            handle = await session.launch_background(
                command,
                cwd_bash=cwd_bash,
                log_bash=log_bash,
                startup_grace=10.0,
            )
            deadline = asyncio.get_running_loop().time() + 15
            while not marker.exists() and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.05)
            assert marker.exists(), "后台命令本身没有跑起来"
            assert not handle.killed_path.exists()

            ok, reason = await asyncio.to_thread(
                processes.session_background_terminate, str(handle.rc_path), 10.0
            )
            assert (ok, reason) == (True, "terminated")
            assert handle.killed_path.exists()
            # 会话本身没有被终止：还能继续执行前台命令
            after = await session.run("echo fg-after-kill", cwd_bash=cwd_bash, timeout=15)
            assert after.exit_code == 0 and b"fg-after-kill" in after.stdout
            assert session.alive
            # 幂等：再请求一次仍返回已结束
            ok2, reason2 = processes.session_background_terminate(
                str(handle.rc_path), 2.0
            )
            assert ok2 and reason2 in ("terminated", "already_exited")
        finally:
            await session.close()

    asyncio.run(go())


def test_local_commands_background_reuses_asrt_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """端到端（宿主 bash 伪会话）：LocalCommands 后台分支走长驻会话、Job/台账/kill 一致。

    隔离计划替换为 `backend=asrt` 的假 ExecPlan，`asrt.build_argv` 换成直接跑
    watcher 的宿主 bash，走与真实 ASRT 相同的 `asrt_session` 文件队列协议。
    """
    bash = _bash()
    # 宿主 IDE 注入的 BASH_ENV 会把 watcher 里的 rm 变成外部 shim（文件队列卡住）
    monkeypatch.delenv("BASH_ENV", raising=False)
    monkeypatch.delenv("CODEBUDDY_SAFE_DELETE_SHIM_DIR", raising=False)
    from edith_backend.internal import isolation
    from edith_backend.internal.isolation.backends import asrt as asrt_backend
    from edith_backend.internal.isolation.manager import ExecPlan
    from edith_backend.internal.sandbox.local import LocalSandbox

    def fake_plan(*, sandbox_root, cwd, command, env, shell_exe, argv=None, background=False, **kwargs):
        captured_plan.update(kwargs)
        return ExecPlan(
            backend="asrt",
            backend_version="test",
            policy_digest="d" * 64,
            policy_version="v-test",
            argv=[bash],
            env=env,
            command=command,
            settings_path=str(tmp_path / "settings.json"),
            session_id=kwargs.get("session_id", ""),
            workspace_id=kwargs.get("workspace_id", ""),
        )

    monkeypatch.setattr(isolation, "plan", fake_plan)
    monkeypatch.setattr(
        asrt_backend,
        "build_argv",
        lambda *, srt_exe, settings_path, shell_exe, command, script=None, argv=None: [
            bash,
            str(script),
        ],
    )
    captured_plan: dict = {}

    async def go() -> None:
        sandbox = LocalSandbox.open("u-bg-session", "s-1")
        owner = sandbox._process_owner
        try:
            # 1) 短任务：退出码 7 与日志都要从会话路径回传
            quick = await sandbox.commands.run("echo session-bg-log; exit 7", background=True)
            assert quick.pid > 0
            assert captured_plan.get("defer_asrt_verify") is True
            quick_job = jobs.find_running(owner, quick.pid) or next(
                j for j in jobs.list_jobs(owner) if j.pid == quick.pid
            )
            deadline = asyncio.get_running_loop().time() + 20
            while not jobs.get(owner, quick_job.job_id).finished and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.05)
            done = jobs.get(owner, quick_job.job_id)
            assert done.finished and done.status == jobs.JobStatus.FAILED
            assert done.exit_code == 7
            assert "session-bg-log" in sandbox.resolve(done.log_path).read_text(
                encoding="utf-8", errors="replace"
            )

            # 2) 两条长驻后台任务共享同一条长驻会话；前台命令也复用它
            long1 = await sandbox.commands.run("sleep 30", background=True)
            long2 = await sandbox.commands.run("sleep 30", background=True)
            keys = [k for k in asrt_session._sessions if k.owner == owner]
            assert len(keys) == 1, "后台任务没有复用同一条长驻会话"
            session = asrt_session._sessions[keys[0]]
            session_pid = session.pid
            listed = await sandbox.commands.list()
            assert {long1.pid, long2.pid} <= {item.pid for item in listed}

            fg = await sandbox.commands.run("echo fg-on-session")
            assert fg.exit_code == 0 and "fg-on-session" in fg.stdout
            assert session.pid == session_pid, "前台命令应复用同一条 srt 会话"

            # 3) kill 一条：进程与台账条目都消失，Job 记 stopped；另一条不受影响
            await sandbox.commands.kill(long1.pid)
            assert jobs.find_running(owner, long1.pid) is None
            running_pids = {p.pid for p in await sandbox.commands.list()}
            assert long1.pid not in running_pids and long2.pid in running_pids
            stop1 = next(j for j in jobs.list_jobs(owner) if j.pid == long1.pid)
            assert stop1.status == jobs.JobStatus.STOPPED

            # 4) 回收整个会话：剩余后台任务被 watcher 清理，会话关闭
            await sandbox.kill()
            assert not [
                k for k in asrt_session._sessions if k.owner == owner
            ]
            assert await sandbox.commands.list() == []
        finally:
            await sandbox.kill()
            processes.release_all()

    asyncio.run(go())


def test_deferred_verify_fail_closed_when_session_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """延后验证的首条命令：会话起不来就 fail-closed，绝不回退未验证的一次性执行。"""
    bash = _bash()
    monkeypatch.delenv("BASH_ENV", raising=False)
    monkeypatch.delenv("CODEBUDDY_SAFE_DELETE_SHIM_DIR", raising=False)
    from edith_backend.internal import isolation
    from edith_backend.internal.isolation.backends import asrt as asrt_backend
    from edith_backend.internal.isolation.manager import ExecPlan
    from edith_backend.internal.sandbox.local import LocalCommands, LocalSandbox

    captured: dict = {}

    def fake_plan(**kwargs):
        captured.update(kwargs)
        return ExecPlan(
            backend="asrt",
            backend_version="test",
            policy_digest="d" * 64,
            policy_version="v-test",
            argv=[bash],
            env=kwargs.get("env") or {},
            command=kwargs.get("command", ""),
            settings_path=str(tmp_path / "settings.json"),
        )

    async def fail_session(**kwargs):
        raise asrt_session.AsrtSessionUnavailable("srt 起不来（测试注入）")

    async def noop(*args, **kwargs):
        return None

    spawned: list[int] = []

    async def guard_spawn(self, *args, **kwargs):
        spawned.append(1)
        raise AssertionError("未通过行为验证时不得启动一次性进程")

    monkeypatch.setattr(isolation, "plan", fake_plan)
    monkeypatch.setattr(isolation, "verified_backend", lambda: None)
    monkeypatch.setattr(isolation, "record_refusal", noop)
    monkeypatch.setattr(asrt_backend, "build_argv", lambda **kw: [bash])
    monkeypatch.setattr(asrt_session, "run_session_command", fail_session)
    monkeypatch.setattr(LocalCommands, "_spawn", guard_spawn)

    async def go() -> None:
        sandbox = LocalSandbox.open("u-defer", "s-1")
        try:
            with pytest.raises(isolation.SandboxUnavailable) as excinfo:
                await sandbox.commands.run("echo never")
            assert excinfo.value.reason == isolation.SandboxUnavailable.INIT_FAILED
            assert captured.get("defer_asrt_verify") is True
            assert spawned == []
        finally:
            await sandbox.kill()

    asyncio.run(go())


def test_session_prewarm_starts_warm_session_before_first_shell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """预热：run 开始时就起好长驻会话，首条真实 shell 直接复用（不另起会话）。"""
    bash = _bash()
    monkeypatch.delenv("BASH_ENV", raising=False)
    monkeypatch.delenv("CODEBUDDY_SAFE_DELETE_SHIM_DIR", raising=False)
    from edith_backend.internal import isolation
    from edith_backend.internal.isolation.backends import asrt as asrt_backend
    from edith_backend.internal.isolation.manager import ExecPlan
    from edith_backend.internal.sandbox.local import LocalSandbox

    def fake_plan(**kwargs):
        return ExecPlan(
            backend="asrt",
            backend_version="test",
            policy_digest="d" * 64,
            policy_version="v-test",
            argv=[bash],
            env=kwargs.get("env") or {},
            command=kwargs.get("command", ""),
            settings_path=str(tmp_path / "settings.json"),
        )

    monkeypatch.setattr(isolation, "plan", fake_plan)
    monkeypatch.setattr(
        asrt_backend,
        "build_argv",
        lambda *, srt_exe, settings_path, shell_exe, command, script=None, argv=None: [
            bash,
            str(script),
        ],
    )
    # 测试默认 host 后端；预热门控按生产 auto/asrt 口径验证
    monkeypatch.setenv(isolation.BACKEND_ENV, "auto")
    monkeypatch.setenv("ETHOS_ASRT_PREWARM", "0")

    async def go() -> None:
        sandbox = LocalSandbox.open("u-prewarm", "s-1")
        owner = sandbox._process_owner
        try:
            assert await sandbox.commands.prewarm() is False
            assert not [k for k in asrt_session._sessions if k.owner == owner]

            monkeypatch.setenv("ETHOS_ASRT_PREWARM", "1")
            assert await sandbox.commands.prewarm() is True
            keys = [k for k in asrt_session._sessions if k.owner == owner]
            assert len(keys) == 1
            session = asrt_session._sessions[keys[0]]
            assert session.ready
            # 首条真实命令直接复用已就绪会话，不再新建
            res = await sandbox.commands.run("echo after-prewarm")
            assert res.exit_code == 0 and "after-prewarm" in res.stdout
            assert len([k for k in asrt_session._sessions if k.owner == owner]) == 1
            assert asrt_session._sessions[keys[0]] is session
            assert isolation.verified_backend() in ("asrt", "host", None)
        finally:
            await sandbox.kill()

    asyncio.run(go())


def test_spawn_session_prewarm_is_best_effort() -> None:
    """chat 侧预热调度：钩子被调用、参数透传、异常不冒出。"""
    from edith_backend.internal.agentrun.execution import _spawn_session_prewarm

    calls: list[dict] = []

    class _Executor:
        async def prewarm(self, **kwargs) -> None:
            calls.append(kwargs)

    class _Failing:
        async def prewarm(self, **kwargs) -> None:
            raise RuntimeError("boom")

    async def go() -> None:
        _spawn_session_prewarm(
            _Executor(),
            user_id="u",
            session_id="s",
            workspace_id="w",
            workspace_context=None,
        )
        _spawn_session_prewarm(
            _Failing(),
            user_id="u",
            session_id="s",
            workspace_id="",
            workspace_context=None,
        )
        await asyncio.sleep(0.05)

    asyncio.run(go())
    assert calls == [
        {"user_id": "u", "session_id": "s", "workspace_id": "w", "context": None}
    ]


def test_registry_tracks_session_background_job(tmp_path: Path) -> None:
    """会话托管条目进台账/Job：退出码异步回收、kill 记 stopped、状态可查。"""
    bash = _bash()
    root = tmp_path / "sandbox"
    root.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    log_path = root / ".isolation-logs" / "bg-job.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    owner = ("u-asrt-bg", "s-1")
    marker = work / "quick.txt"
    cwd_bash = _bash_path(work)
    log_bash = asrt_session._bash_path(log_path)
    processes.registry._by_owner.clear()
    jobs.reset()

    async def go() -> None:
        session = asrt_session.AsrtShellSession(
            argv_for_script=lambda script: [bash, str(script)],
            env=_env(),
            root=root,
            cwd=root,
        )
        try:
            await session.start(30)
            quick = await session.launch_background(
                f"echo quick > '{_bash_path(marker)}'; sleep 1; exit 3",
                cwd_bash=cwd_bash,
                log_bash=log_bash,
                startup_grace=10.0,
            )
            entry = processes.register_session(
                owner,
                pid=quick.pid,
                cmd="quick",
                cwd="/home/user/work",
                exit_path=str(quick.rc_path),
            )
            assert entry.manager == processes.MANAGER_ASRT_SESSION
            assert processes.list_processes(owner)  # 尚未退出时仍列为存活
            job = jobs.create(
                owner, pid=quick.pid, cmd="quick", cwd="/home/user/work",
                log_path="/home/user/.isolation-logs/bg-job.log",
            )
            finished: list[int | None] = []
            processes.reap_session(
                owner,
                quick.pid,
                str(quick.rc_path),
                lambda code: (finished.append(code), jobs.finish(job.job_id, code)),
                session_dir=quick.session_dir,
            )
            deadline = asyncio.get_running_loop().time() + 20
            while not jobs.get(owner, job.job_id).finished and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.05)
            done = jobs.get(owner, job.job_id)
            assert done.finished and done.status == jobs.JobStatus.FAILED
            assert done.exit_code == 3
            assert finished == [3]
            assert not processes.registry.contains(owner, quick.pid)

            # kill 路径：长驻任务被 watcher 终止，Job 记 stopped 且不被后续监控覆盖
            long_running = await session.launch_background(
                "sleep 30",
                cwd_bash=cwd_bash,
                log_bash=log_bash,
                startup_grace=10.0,
            )
            processes.register_session(
                owner,
                pid=long_running.pid,
                cmd="sleep",
                cwd="/home/user/work",
                exit_path=str(long_running.rc_path),
            )
            long_job = jobs.create(
                owner, pid=long_running.pid, cmd="sleep", cwd="/home/user/work"
            )
            processes.reap_session(
                owner,
                long_running.pid,
                str(long_running.rc_path),
                lambda code: jobs.finish(long_job.job_id, code),
                session_dir=long_running.session_dir,
            )
            await asyncio.to_thread(
                processes.kill, owner, long_running.pid
            )
            stopped = jobs.get(owner, long_job.job_id)
            assert stopped.status == jobs.JobStatus.STOPPED
            assert not processes.registry.contains(owner, long_running.pid)
            await asyncio.sleep(0.3)
            assert jobs.get(owner, long_job.job_id).status == jobs.JobStatus.STOPPED
        finally:
            await asyncio.to_thread(processes.release, owner)
            await session.close()
            jobs.reset()

    asyncio.run(go())


def test_session_protocol_reuses_one_process(tmp_path: Path) -> None:
    bash = _bash()
    root = tmp_path / "sandbox"
    root.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    cwd_bash = _bash_path(work)

    async def go() -> None:
        session = asrt_session.AsrtShellSession(
            argv_for_script=lambda script: [bash, str(script)],
            env=_env(),
            root=root,
            cwd=root,
        )
        try:
            await session.start(30)
            assert session.alive
            pid = session.pid

            first = await session.run("echo first", cwd_bash=cwd_bash, timeout=15)
            assert first.exit_code == 0
            assert b"first" in first.stdout

            second = await session.run("pwd; echo bad >&2; exit 3", cwd_bash=cwd_bash, timeout=15)
            assert second.exit_code == 3
            assert cwd_bash in second.stdout.decode("utf-8", "replace")
            assert "bad" in second.stderr.decode("utf-8", "replace")

            # 命令内 cd 不跨命令泄漏（每条命令仍是独立 bash 子进程 + 指定 cwd）
            await session.run("cd / && pwd", cwd_bash=cwd_bash, timeout=15)
            again = await session.run("pwd", cwd_bash=cwd_bash, timeout=15)
            assert cwd_bash in again.stdout.decode("utf-8", "replace")

            # 超时：只取消当前子命令，会话仍存活可复用
            timed = await session.run("sleep 10; echo nope", cwd_bash=cwd_bash, timeout=0.5)
            assert timed.timed_out
            after = await session.run("echo after-timeout", cwd_bash=cwd_bash, timeout=15)
            assert after.exit_code == 0
            assert b"after-timeout" in after.stdout
            assert session.pid == pid and session.alive

            # 外部取消（用户停止）：同样只结束当前命令，会话保持可用
            task = asyncio.create_task(
                session.run("sleep 10; echo nope", cwd_bash=cwd_bash, timeout=30)
            )
            await asyncio.sleep(0.5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            after2 = await session.run("echo after-cancel", cwd_bash=cwd_bash, timeout=15)
            assert after2.exit_code == 0
            assert b"after-cancel" in after2.stdout
            assert session.pid == pid and session.alive
        finally:
            await session.close()
        assert not session.alive
        assert not any(
            p.is_dir() and p.name.startswith("session-")
            for p in (root / ".isolation-cmd").glob("*")
        ) if (root / ".isolation-cmd").exists() else True

    asyncio.run(go())


def test_session_exits_when_idle_orphaned(tmp_path: Path) -> None:
    """宿主失联（未写 stop）时，watcher 必须按空闲阈值自己退出，避免孤儿 srt 会话。"""
    bash = _bash()
    root = tmp_path / "sandbox"
    root.mkdir()

    async def go() -> None:
        session = asrt_session.AsrtShellSession(
            argv_for_script=lambda script: [bash, str(script)],
            env=_env(),
            root=root,
            cwd=root,
            idle_seconds=2,
        )
        try:
            await session.start(30)
            assert session.alive
            deadline = asyncio.get_running_loop().time() + 20
            while session.alive and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.2)
            assert not session.alive, "watcher 没有在空闲阈值后自退出"
            assert session._proc is not None and session._proc.returncode == 0
        finally:
            await session.close()

    asyncio.run(go())


def test_registry_reuses_session_per_policy_and_closes_owner(tmp_path: Path) -> None:
    bash = _bash()
    root = tmp_path / "sandbox"
    root.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    owner = ("u-asrt-session-test", "s-1")
    common: dict[str, object] = {
        "owner": owner,
        "sandbox_root": root,
        "policy_digest": "d" * 64,
        "policy_version": "ethos-sandbox-policy/3",
        "settings_path": str(tmp_path / "settings.json"),
        "shell_exe": bash,
        "env": _env(),
        "work_dir_bash": _bash_path(work),
        "argv_for_script": lambda script: [bash, str(script)],
        "timeout": 15.0,
    }

    async def go() -> None:
        try:
            r1 = await asrt_session.run_session_command(command="echo one", **common)  # type: ignore[arg-type]
            assert r1.exit_code == 0 and b"one" in r1.stdout
            key = next(k for k in asrt_session._sessions if k.owner == owner)
            pid = asrt_session._sessions[key].pid

            r2 = await asrt_session.run_session_command(command="echo two", **common)  # type: ignore[arg-type]
            assert r2.exit_code == 0 and b"two" in r2.stdout
            assert asrt_session._sessions[key].pid == pid

            # 策略指纹不同 = 不同会话（不允许跨策略复用）
            r3 = await asrt_session.run_session_command(
                command="echo three", **{**common, "policy_digest": "e" * 64}  # type: ignore[arg-type]
            )
            assert r3.exit_code == 0
            assert len([k for k in asrt_session._sessions if k.owner == owner]) == 2
        finally:
            await asrt_session.close_owner(owner)
        assert not [k for k in asrt_session._sessions if k.owner == owner]

    asyncio.run(go())
