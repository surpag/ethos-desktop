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

from edith_backend.internal.sandbox import asrt_session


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
    """只有"开着开关 + Win32 + asrt + 前台 + 无逐命令 envs + 有 settings/shell"才复用。"""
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
    for override in (
        {"backend": "host"},
        {"backend": "unsafe-host"},
        {"background": True},
        {"envs": {"CI": "1"}},
        {"platform": "linux"},
        {"settings_path": ""},
        {"shell_exe": None},
    ):
        assert not asrt_session.can_reuse(**{**base, **override}), override  # type: ignore[arg-type]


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
