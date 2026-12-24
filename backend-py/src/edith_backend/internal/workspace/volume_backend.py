"""工作区文件目录：`<data_root>/workspace-volumes/{id}`。

每个工作区对应磁盘上的**一个**真实目录。桌面版的沙箱也是一个目录，所以

- 上传就是把字节写进这个目录；
- Agent 的文件工具 / Shell / Git 通过虚拟路径 `/home/user/workspace/{id}`
  映射到同一个目录（见 `sandbox/local.py`）；
- 没有第二份副本，也就不存在"上传完再同步"这一步。

目录名里的 `volumes` 是历史遗留（云端时代每个工作区挂一个远端卷）。名字保留是因为
改名要迁移既有数据与沙箱联接，收益只是好看；**代码里的"卷"已经不是资源，
只是一个目录**。
"""

from __future__ import annotations

import logging
import os
import shutil
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from ...config import data_root
from ..fslinks import _is_link, _link_target, _make_link, _unlink_mount, _verify_mount

logger = logging.getLogger(__name__)


def default_volume_root() -> Path:
    """工作区目录的父目录。

    必须是**绝对路径**，而且必须**每次调用时解析**：原先缺省值是相对串
    `"workspace-volumes"`，落点由进程 cwd 决定（Electron 拉起 sidecar 时是安装
    目录，用户文件会写进 Program Files）；改成模块级常量则是在 import 时解析一次，
    测试与「切换数据目录」都会拿到旧值。两者都是同一类错误的两个方向。
    """
    configured = os.getenv("EDITH_WORKSPACE_VOLUME_DIR")
    return Path(configured) if configured else data_root() / "workspace-volumes"


class LocalLookupKind(str, Enum):
    """面板直读的两种结果。

    刻意不用 `Path | None`：`None` 会把「不是工作区路径（交给沙箱）」和
    「工作区目录还没建（也交给沙箱，它会创建）」压成同一个值。目前两者处置相同，
    但混在一起之后就没人能再加第三种情况。
    """

    #: 不是 `workspace/{id}/…`，交给沙箱解析
    SANDBOX = "sandbox"
    #: 是工作区路径且已解析成本地路径；**存在性由调用方判断**
    READY = "ready"


@dataclass(frozen=True)
class LocalLookup:
    kind: LocalLookupKind
    path: Path | None = None
    #: 本地没有时是否允许回落读沙箱。
    #:
    #: 工作区路径恒为 **False**：本地目录就是权威，回落只会绕一圈回到同一个目录，
    #: 而且路上要求「会话已绑定该工作区」——一个只读操作不该因此变成 403。
    #: 目录还没建时返回空列表/404 比"顺手建一个目录"更符合预期。
    fallback_allowed: bool = False
    #: `READY` 时的权威根。调用方用它做**真实路径**的越界核验：
    #: 逻辑路径可以完全干净，落点却是 `~/.ssh` 或根之外的链接。
    root: Path | None = None


class LocalVolumeBackend:
    """workspace → 本地目录。"""

    def __init__(self, root: Path | str | None = None) -> None:
        # None 表示"用默认位置"：延迟到实例化时解析（见 `default_volume_root`）
        self._root = Path(root) if root is not None else default_volume_root()

    @property
    def root(self) -> Path:
        """所有工作区目录的父目录。"""
        return self._root

    def dir_of(self, workspace_id: str) -> Path:
        """该工作区的权威目录（可能尚未创建）。"""
        return self._root / workspace_id

    def lookup_workspace_path(self, relative: str) -> LocalLookup:
        """解析面板给的相对路径。

        - 不是 `workspace/{id}/…` → `SANDBOX`（交给沙箱，`skills/`、`uploads/` 等）；
        - 是工作区路径 → `READY` + 本地路径。存在性由调用方判断，且**不回落**：
          本地目录就是权威，没有就如实返回空/404。

        路径安全：拒绝 `..` 穿越与绝对路径子段（与 `write_files` 同一规则）。
        """
        rel = (relative or "").strip().replace("\\", "/")
        if not rel or rel == ".":
            return LocalLookup(LocalLookupKind.SANDBOX)
        parts = rel.split("/")
        if len(parts) < 2 or parts[0] != "workspace" or not parts[1]:
            return LocalLookup(LocalLookupKind.SANDBOX)

        workspace_id = parts[1]
        base = self.dir_of(workspace_id)
        sub = "/".join(parts[2:])
        if sub:
            if sub.startswith("/") or ".." in sub.split("/"):
                logger.warning("skip unsafe local sub path: %s", sub)
                return LocalLookup(LocalLookupKind.SANDBOX)
            target = base / sub
        else:
            target = base
        return LocalLookup(LocalLookupKind.READY, target, root=base)

    def resolve_workspace_path(self, relative: str) -> Path | None:
        """`lookup_workspace_path` 的路径视图（`READY` 时有值，否则 `None`）。"""
        found = self.lookup_workspace_path(relative)
        return found.path if found.kind is LocalLookupKind.READY else None

    async def write_files(
        self, workspace_id: str, files: list[tuple[str, bytes]]
    ) -> int:
        """把一批文件写进工作区目录（路径为工作区内相对路径）。

        直接写真实目录，没有暂存区、没有后续同步：桌面版沙箱读的就是这个目录。
        父目录按需创建（`a/b/c.txt` 这种多级路径）。
        """
        base = self.dir_of(workspace_id)
        written = 0
        for rel_path, content in files:
            # 路径安全：拒绝绝对路径与 .. 穿越（http 层已校验，此处再兜底）
            if not rel_path or rel_path.startswith("/") or ".." in rel_path.split("/"):
                logger.warning("skip unsafe local path: %s", rel_path)
                continue
            target = base / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            written += 1
        logger.info("workspace %s wrote %d files", workspace_id, written)
        return written

    def is_linked(self, workspace_id: str) -> bool:
        """这个工作区是不是「引用本地目录」（目录本身是个联接）。"""
        return _is_link(self.dir_of(workspace_id))

    def local_root_of(self, workspace_id: str) -> Path | None:
        """引用型工作区的真实目录；托管型（或链接已损坏）返回 `None`。"""
        link = self.dir_of(workspace_id)
        if not _is_link(link):
            return None
        return _link_target(link)

    def link_local_root(self, workspace_id: str, source: Path) -> Path:
        """把工作区目录接到用户选的本地目录上（零拷贝，不复制任何文件）。

        为什么用联接而不是"记住一个路径字段"：工作区根的推导式
        （`default_volume_root()/id`）被沙箱、面板、权限策略三处共用，改推导式
        等于同时动这三条路；而换掉 `{id}` 这一个目录项，三条路都原样继续工作。

        失败一律抛 `ValueError`（带原因），由调用方回滚已写入的记录：留下一条
        「指向不存在目录」的工作区记录，比创建失败更糟——它会在面板里显示为空，
        用户以为文件丢了。
        """
        link = self.dir_of(workspace_id)
        target = Path(source).expanduser().resolve()
        if link.exists() or _is_link(link):
            # 已经存在：只有当它是指向同一目标的联接时才算成功（幂等重试）。
            # 绝不在已有实体目录上做替换——那可能是之前上传上去的真实文件。
            if _is_link(link) and _verify_mount(link, target):
                return target
            raise ValueError(f"工作区目录已存在且不是指向该路径的联接：{link}")
        link.parent.mkdir(parents=True, exist_ok=True)
        if not _make_link(link, target):
            raise ValueError(f"无法创建工作区联接：{link} → {target}（跨盘或权限不足）")
        if not _verify_mount(link, target):
            _unlink_mount(link)
            raise ValueError(f"工作区联接创建后回读不符：{link} → {target}")
        logger.info("workspace %s linked to %s", workspace_id, target)
        return target

    async def destroy(self, workspace_id: str) -> None:
        """删除工作区目录。调用方保证它确实属于该工作区。

        **两种目录的删法必须分开**：
        - 托管型（实体目录）：整目录删掉，内容是本应用写进去的副本；
        - 引用型（联接）：只摘联接本身。`shutil.rmtree` 会顺着联接把用户自己的
          源码目录整个删掉——这是不可恢复的数据损失，不是"清理不彻底"。
        """
        target = self.dir_of(workspace_id)
        if _is_link(target):
            if _unlink_mount(target):
                logger.info("workspace link removed %s（本地目录保留）", workspace_id)
            else:
                logger.warning("workspace link kept %s（摘除失败，本地目录未被触碰）", workspace_id)
            return
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
            logger.info("workspace dir removed %s", workspace_id)
