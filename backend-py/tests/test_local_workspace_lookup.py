"""面板直读的分类契约。

只有两种结果，因为工作区根只有一个（`<data_root>/workspace-volumes/{id}`）：

- `SANDBOX`：不是工作区路径（`skills/…`、`uploads/…`、空路径），交给沙箱；
- `READY`：工作区路径，已解析成真实路径。**存在性由调用方判断**——
  目录还没建是新工作区的常态，由调用方 `is_dir()` 为假后回落到沙箱按需创建。

把这两者压成 `Path | None` 的后果是没人能再加第三种情况；曾经"绑定目录不可用"
就是第三种，现在它不存在了。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from edith_backend.internal.workspace.volume_backend import (
    LocalLookupKind,
    LocalVolumeBackend,
)

WS = "ws1"


@pytest.fixture
def backend(tmp_path: Path) -> LocalVolumeBackend:
    return LocalVolumeBackend(tmp_path / "volumes")


# ---- 交给沙箱 ----


@pytest.mark.parametrize("relative", ["", ".", "skills/x/SKILL.md", "uploads/a.txt"])
def test_non_workspace_paths_go_to_sandbox(backend, relative: str) -> None:
    assert backend.lookup_workspace_path(relative).kind is LocalLookupKind.SANDBOX


# ---- READY ----


def test_workspace_path_is_ready_even_when_dir_missing(backend, tmp_path: Path) -> None:
    """目录还没建也是 READY：存在性交给调用方，避免把「新工作区」判成故障。"""
    lookup = backend.lookup_workspace_path(f"workspace/{WS}/a.txt")
    assert lookup.kind is LocalLookupKind.READY
    assert lookup.path == tmp_path / "volumes" / WS / "a.txt"
    # 本地确实没有这个文件——调用方如实返回空/404，不回落
    assert not lookup.path.exists()
    assert lookup.fallback_allowed is False
    assert lookup.root == tmp_path / "volumes" / WS


def test_ready_carries_root_for_real_path_guard(backend, tmp_path: Path) -> None:
    """`root` 必须给出来：越界核验看的是真实落点，不是逻辑路径。"""
    lookup = backend.lookup_workspace_path(f"workspace/{WS}")
    assert lookup.kind is LocalLookupKind.READY
    assert lookup.path == tmp_path / "volumes" / WS
    assert lookup.root == tmp_path / "volumes" / WS


# ---- 安全 ----


@pytest.mark.parametrize(
    "relative",
    [
        f"workspace/{WS}/../../../etc/passwd",
        f"workspace/{WS}/..",
        "workspace//a.txt",
        "workspace",
    ],
)
def test_unsafe_or_incomplete_paths_fall_back(backend, relative: str) -> None:
    assert backend.lookup_workspace_path(relative).kind is LocalLookupKind.SANDBOX


def test_nested_subpath_is_allowed(backend, tmp_path: Path) -> None:
    lookup = backend.lookup_workspace_path(f"workspace/{WS}/src/app/main.py")
    assert lookup.kind is LocalLookupKind.READY
    assert lookup.path == tmp_path / "volumes" / WS / "src" / "app" / "main.py"


# ---- 兼容视图 ----


def test_resolve_workspace_path_returns_path_or_none(backend, tmp_path: Path) -> None:
    assert backend.resolve_workspace_path(f"workspace/{WS}/app.py") == (
        tmp_path / "volumes" / WS / "app.py"
    )
    assert backend.resolve_workspace_path("skills/x") is None
