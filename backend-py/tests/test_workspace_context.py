"""工作区根目录的探测与快照。

要锁住的行为（每一条都对应一种曾经踩过的坑）：

| 契约 | 含义 |
| --- | --- |
| `NOT_CREATED` 可执行 | 新工作区的目录本来就不存在，把它当失败就永远建不出来 |
| 异常态不回退 | 非目录 / 无权限 / 离线一律 `executable=False`，绝不换一个目录继续跑 |
| 快照不可变 | run 期间任何人改不到它 |
| 构建不建目录 | 快照只拼路径；创建归执行链，否则"只读探测"变成有副作用的操作 |
| `winerror` 优先 | 网络盘掉线在 Windows 上表现为 `FileNotFoundError`，只看异常类型会误判成"不存在" |
"""

from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

from edith_backend.internal.workspace import context as ctx
from edith_backend.config import data_root


def _oserror(exc_type, *, errno_value=None, winerror=None) -> OSError:
    exc = exc_type(errno_value or 0, "boom")
    if winerror is not None:
        exc.winerror = winerror
    return exc


# ---------------------------------------------------------------- 枚举与映射


def test_states_cover_every_probe_reason() -> None:
    """映射表是全序的：任何探测结论都有对应状态，不会漏。"""
    assert set(ctx._STATE_BY_REASON) == set(ctx.ProbeReason)
    assert {s.value for s in ctx.WorkspaceRootState} == {
        "ready",
        "not_created",
        "not_directory",
        "denied",
        "offline",
    }


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        (ctx.ProbeReason.OK, ctx.WorkspaceRootState.READY),
        # 不存在 ≠ 失败：执行链会创建
        (ctx.ProbeReason.NOT_EXISTS, ctx.WorkspaceRootState.NOT_CREATED),
        (ctx.ProbeReason.NOT_DIRECTORY, ctx.WorkspaceRootState.NOT_DIRECTORY),
        (ctx.ProbeReason.PERMISSION_DENIED, ctx.WorkspaceRootState.DENIED),
        (ctx.ProbeReason.DEVICE_UNAVAILABLE, ctx.WorkspaceRootState.OFFLINE),
        (ctx.ProbeReason.UNEXPECTED, ctx.WorkspaceRootState.OFFLINE),
    ],
)
def test_state_mapping(reason: ctx.ProbeReason, expected: ctx.WorkspaceRootState) -> None:
    assert ctx.resolve_state(ctx.RootProbe(reason)) is expected


def test_only_ready_and_not_created_are_executable() -> None:
    for state in ctx.WorkspaceRootState:
        snapshot = ctx.build_context("ws1", ctx.RootProbe(ctx.ProbeReason.OK))
        object.__setattr__(snapshot, "state", state)
        assert snapshot.executable is (
            state in (ctx.WorkspaceRootState.READY, ctx.WorkspaceRootState.NOT_CREATED)
        ), state


# ---------------------------------------------------------------- 错误归类


def test_winerror_wins_over_exception_type() -> None:
    """网络盘掉线：`FileNotFoundError` + winerror 53 必须判成 offline，而不是 not_exists。"""
    exc = _oserror(FileNotFoundError, errno_value=errno.ENOENT, winerror=53)
    assert ctx._classify_oserror(exc) is ctx.ProbeReason.DEVICE_UNAVAILABLE
    exc5 = _oserror(PermissionError, errno_value=errno.EACCES, winerror=5)
    assert ctx._classify_oserror(exc5) is ctx.ProbeReason.PERMISSION_DENIED


def test_posix_errno_classification() -> None:
    assert ctx._classify_oserror(_oserror(FileNotFoundError, errno_value=errno.ENOENT)) is ctx.ProbeReason.NOT_EXISTS
    assert ctx._classify_oserror(_oserror(PermissionError, errno_value=errno.EACCES)) is ctx.ProbeReason.PERMISSION_DENIED
    assert ctx._classify_oserror(_oserror(OSError, errno_value=errno.EIO)) is ctx.ProbeReason.DEVICE_UNAVAILABLE
    # 认不出来的错误不猜
    assert ctx._classify_oserror(_oserror(OSError, errno_value=errno.EINVAL)) is ctx.ProbeReason.UNEXPECTED


# ---------------------------------------------------------------- 真实探测


def test_probe_existing_directory_is_ok(tmp_path: Path) -> None:
    assert ctx.probe_root(tmp_path).reason is ctx.ProbeReason.OK


def test_probe_missing_path_is_not_exists(tmp_path: Path) -> None:
    probe = ctx.probe_root(tmp_path / "nope")
    assert probe.reason is ctx.ProbeReason.NOT_EXISTS
    assert "stat" in probe.detail


def test_probe_file_is_not_directory(tmp_path: Path) -> None:
    file_path = tmp_path / "file.txt"
    file_path.write_text("x", encoding="utf-8")
    assert ctx.probe_root(file_path).reason is ctx.ProbeReason.NOT_DIRECTORY


def test_probe_reports_denied_when_scandir_fails(tmp_path: Path, monkeypatch) -> None:
    """stat 通过、scandir 被拒：只测第一步会把它误判成 ready。"""

    def boom(_path):
        raise PermissionError(errno.EACCES, "denied")

    monkeypatch.setattr(ctx, "_scandir", boom)
    probe = ctx.probe_root(tmp_path)
    assert probe.reason is ctx.ProbeReason.PERMISSION_DENIED
    assert "scandir" in probe.detail


# ---------------------------------------------------------------- 快照


def test_context_root_is_the_managed_workspace_dir(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ETHOS_DATA_DIR", str(tmp_path / "data"))
    snapshot = ctx.build_context("ws1", ctx.RootProbe(ctx.ProbeReason.NOT_EXISTS, "stat: nope"))
    assert Path(snapshot.root) == (data_root() / "workspace-volumes" / "ws1").resolve()
    assert snapshot.virtual_root == "/home/user/workspace/ws1"
    # 快照只拼路径，不建目录
    assert not Path(snapshot.root).exists()


def test_context_is_frozen() -> None:
    snapshot = ctx.build_context("ws1", ctx.RootProbe(ctx.ProbeReason.OK), now=1.0)
    with pytest.raises(Exception):
        snapshot.state = ctx.WorkspaceRootState.DENIED  # type: ignore[misc]
    assert snapshot.captured_at == 1.0


def test_unavailable_error_carries_state_and_detail() -> None:
    snapshot = ctx.build_context(
        "ws1", ctx.RootProbe(ctx.ProbeReason.PERMISSION_DENIED, "stat: access denied")
    )
    error = ctx.WorkspaceUnavailableError(snapshot)
    assert "denied" in str(error)
    assert "access denied" in str(error)

    # 快照之后才失效（目录被移走）：覆盖文案，但状态仍是快照时的
    later = ctx.WorkspaceUnavailableError(snapshot, "目录在本次执行期间已被移走")
    assert "已被移走" in str(later)
    assert later.context.state is ctx.WorkspaceRootState.DENIED


def test_workspace_root_dir_is_stable_string(tmp_path: Path, monkeypatch) -> None:
    """根路径只由 workspace_id 决定，与进程 cwd 无关。"""
    monkeypatch.setenv("ETHOS_DATA_DIR", str(tmp_path / "data"))
    before = ctx.workspace_root_dir("ws1")
    monkeypatch.chdir(tmp_path)
    assert ctx.workspace_root_dir("ws1") == before
    assert os.path.isabs(str(before))
