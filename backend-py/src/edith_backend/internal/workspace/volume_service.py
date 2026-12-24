"""工作区文件服务：写入、目录销毁、执行上下文快照。

存储只有一个实现（本地目录）**而且只有一个位置**（`workspace-volumes/{id}`），
所以这里没有"后端选择"、没有"绑定"、也没有"上传后同步"。
"""

from __future__ import annotations

import logging
from pathlib import Path

from .context import WorkspaceContext, build_context, probe_root, workspace_root_dir
from .store import WorkspaceStore
from .volume_backend import LocalVolumeBackend

logger = logging.getLogger(__name__)


class WorkspaceVolumeService:
    """工作区文件存储的门面。"""

    def __init__(
        self, store: WorkspaceStore, backend: LocalVolumeBackend | None = None
    ) -> None:
        self._store = store
        self._backend = backend or LocalVolumeBackend()

    # 暴露后端实例：文件面板与 sandbox 层要直接解析本地路径
    @property
    def backend(self) -> LocalVolumeBackend:
        return self._backend

    async def write_files(
        self, user_id: str, workspace_id: str, files: list[tuple[str, bytes]]
    ) -> int:
        """写入一批文件到工作区目录（路径为工作区内相对路径）。"""
        if not files:
            return 0
        written = await self._backend.write_files(workspace_id, files)
        written_paths = [p for p, _ in files[:written]]
        if written_paths:
            await self._store.update_files_metadata(
                user_id, workspace_id, written_paths
            )
        logger.info(
            "wrote %d files to workspace %s (%s total)",
            written,
            workspace_id,
            len(files),
        )
        return written

    def root_of(self, workspace_id: str) -> str:
        """工作区根的绝对路径（可能尚未创建）。"""
        return str(workspace_root_dir(workspace_id))

    def link_local_root(self, workspace_id: str, source: str) -> str:
        """把工作区接到本地已有目录上（零拷贝）。返回真实根。

        抛 `ValueError` 时调用方必须回滚工作区记录——一条指向不存在目录的
        记录会让面板显示为空，用户会以为文件丢了。
        """
        return str(self._backend.link_local_root(workspace_id, Path(source)))

    def is_linked(self, workspace_id: str) -> bool:
        """是不是引用型工作区（目录本身是联接）。"""
        return self._backend.is_linked(workspace_id)

    async def capture(self, user_id: str, workspace_id: str) -> WorkspaceContext:
        """抓取一次不可变的工作区上下文快照（agentrun 的 `WorkspaceContextSource`）。

        工作区根唯一且已知，所以这里**不读库、不改任何状态**：只探测磁盘，
        如实回答「能用 / 还没建 / 建不出来」。要不要因此失败由调用方按
        `context.executable` 决定。
        """
        return build_context(workspace_id, probe_root(workspace_root_dir(workspace_id)))

    async def on_delete(self, user_id: str, workspace_id: str) -> None:
        """删除工作区时调用：清理磁盘目录。"""
        try:
            await self._backend.destroy(workspace_id)
        except Exception as exc:  # noqa: BLE001 - 销毁失败不影响删除
            logger.warning("failed to destroy workspace storage %s: %s", workspace_id, exc)

    async def destroy(self, user_id: str, workspace_id: str) -> None:
        """销毁工作区存储。"""
        await self._backend.destroy(workspace_id)

    @staticmethod
    def is_safe_rel_path(rel_path: str) -> bool:
        """工作区内相对路径安全校验：拒绝绝对路径与 .. 穿越。"""
        if not rel_path or rel_path.startswith("/"):
            return False
        return ".." not in rel_path.split("/")
