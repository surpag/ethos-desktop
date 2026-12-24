"""工作区实体的 HTTP 路由（含 Volume 文件上传与级联删除）。

对应 `docs/archive/p1-workspace-volume-design.md`：
- POST/GET /internal/workspaces + DELETE /internal/workspaces/{id}（级联删指令 + 清磁盘目录）
- POST /internal/workspaces/{id}/files（上传文件，首次上传才建目录）
- GET/PUT/DELETE /internal/workspaces/{id}/instructions（整段覆盖，等价 AGENTS.md）
- GET/PUT/DELETE /internal/workspaces/{id}/memories（自动记忆）
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from fastapi import APIRouter, File, Query, UploadFile, status

from ..gitops.ssrf import CloneUrlRejected, assert_safe_clone_url
from ..http_utils import EDITHError
from ..permissions.policy import InvalidLevelValue, parse_level_input
from .memory_store import WorkspaceMemoryStore
from .store import DuplicateWorkspace, WorkspaceStore
from .types import (
    GitRemoteRequest,
    GitRemoteResponse,
    InstructionRequest,
    InstructionResponse,
    WorkspaceCreateRequest,
    WorkspaceLevelRequest,
    WorkspaceLevelResponse,
    WorkspaceListResponse,
    WorkspaceMemoryCreateRequest,
    WorkspaceMemoryCreateResponse,
    WorkspaceMemoryItem,
    WorkspaceMemoryListResponse,
    WorkspaceRenameRequest,
    WorkspaceResponse,
)
from .volume_service import WorkspaceVolumeService

logger = logging.getLogger(__name__)

MAX_FILE_BYTES = 50 * 1024 * 1024  # 单文件 50MB（对齐现有上传）
MAX_TOTAL_BYTES = 200 * 1024 * 1024  # 单次请求总大小上限

# 注：这里原本有 `EDITH_WORKSPACE_LOCAL_ROOTS` 白名单与 `_validate_local_root`。
# 那是多租户时代的防线——云端进程可以读写任意路径，必须限制它能碰哪些目录。
# 桌面版的工作区固定在 `<data_root>/workspace-volumes/{id}`，外面没有第二个根，
# 白名单既无从配置也不再拦得住任何东西，已随绑定功能一起移除。


def build_workspace_router(
    store: WorkspaceStore, volume_service: WorkspaceVolumeService
) -> APIRouter:
    """工作区实体路由（含级联删除与文件上传）。"""
    router = APIRouter()

    @router.post("/internal/workspaces", response_model=WorkspaceResponse)
    async def create_workspace(req: WorkspaceCreateRequest):
        name = req.name.strip()
        metadata = dict(req.metadata or {})
        source = req.source_path.strip()
        if source:
            # 引用本机已有目录（零拷贝）。只做两件事：它必须是绝对路径、必须是
            # 一个真实存在的目录。相对路径没有可信基准——sidecar 的 cwd 是安装
            # 目录，猜一个基准等于把「用户以为的项目」换成「碰巧同名的目录」。
            candidate = Path(source).expanduser()
            if not candidate.is_absolute():
                raise EDITHError(400, "invalid_source_path", "sourcePath 必须是绝对路径")
            if not candidate.is_dir():
                raise EDITHError(
                    400, "invalid_source_path", f"目录不存在或不是目录：{candidate}"
                )
            metadata["localRoot"] = str(candidate.resolve())
        try:
            workspace_id = await store.create(
                req.user_id, name, metadata, req.session_id
            )
        except DuplicateWorkspace as exc:
            raise EDITHError(409, "workspace_exists", str(exc)) from exc
        if source:
            try:
                volume_service.link_local_root(workspace_id, source)
            except ValueError as exc:
                # 回滚记录：留下一条指向不存在目录的工作区，面板会显示为空，
                # 用户只会以为自己的文件丢了。
                await store.delete(req.user_id, workspace_id)
                raise EDITHError(400, "invalid_source_path", str(exc)) from exc
        return WorkspaceResponse(
            workspace_id=workspace_id,
            name=name,
            metadata=metadata,
            git_remote_url=metadata.get("gitRemoteUrl") or "",
        )

    @router.get("/internal/workspaces", response_model=WorkspaceListResponse)
    async def list_workspaces(
        user_id: str = Query(..., alias="userId", min_length=1),
    ):
        rows = await store.list(user_id)
        return WorkspaceListResponse(
            workspaces=[
                WorkspaceResponse(
                    workspace_id=row["workspaceId"],
                    name=row["name"],
                    metadata=row["metadata"],
                    git_remote_url=row["metadata"].get("gitRemoteUrl") or "",
                    permission_level=row["permissionLevel"],
                )
                for row in rows
            ]
        )

    @router.delete(
        "/internal/workspaces/{workspace_id}", status_code=status.HTTP_204_NO_CONTENT
    )
    async def delete_workspace(
        workspace_id: str,
        user_id: str = Query(..., alias="userId", min_length=1),
    ):
        deleted = await store.delete(
            user_id, workspace_id, on_destroy_storage=volume_service.on_delete
        )
        if not deleted:
            raise EDITHError(404, "not_found", "workspace not found")

    @router.patch(
        "/internal/workspaces/{workspace_id}", response_model=WorkspaceResponse
    )
    async def rename_workspace(
        workspace_id: str,
        req: WorkspaceRenameRequest,
    ):
        """本次新增：重命名工作区。返回更新后的工作区。"""
        name = req.name.strip()
        if not name:
            raise EDITHError(400, "invalid_request", "name is required")
        updated = await store.update_name(req.user_id, workspace_id, name)
        if not updated:
            raise EDITHError(404, "not_found", "workspace not found")
        record = await store.get(req.user_id, workspace_id)
        if record is None:
            raise EDITHError(404, "not_found", "workspace not found")
        return WorkspaceResponse(
            workspace_id=workspace_id,
            name=name,
            metadata=record["metadata"],
            git_remote_url=record["metadata"].get("gitRemoteUrl") or "",
            permission_level=record.get("permissionLevel", "") or "",
        )

    @router.put(
        "/internal/workspaces/{workspace_id}/permission-level",
        response_model=WorkspaceLevelResponse,
    )
    async def set_permission_level(workspace_id: str, req: WorkspaceLevelRequest):
        """设置/清除本项目的档位。

        语义是**覆盖**，不是「上限」：设了就用它，不设才跟用户级走
        （`permissions/policy.py::resolve_chain`）。定时任务创建时的授权快照仍会
        压在结果之上——那是「过去允许到这里」的记录，与项目设置无关。

        Agent 没有任何工具能调到这个接口：只读档下 `run_command` 被拒，命令层
        没有执行能力；能改档位的只有用户点这个按钮。
        """
        try:
            level = parse_level_input(req.permission_level)
        except InvalidLevelValue as exc:
            raise EDITHError(
                400,
                "invalid_permission_level",
                "permissionLevel 只能是 read_only / approval / full 或空",
            ) from exc
        updated = await store.set_permission_level(req.user_id, workspace_id, level)
        if not updated:
            raise EDITHError(404, "not_found", "workspace not found")
        return WorkspaceLevelResponse(
            workspace_id=workspace_id, permission_level=level
        )

    @router.put(
        "/internal/workspaces/{workspace_id}/git-remote",
        response_model=GitRemoteResponse,
    )
    async def set_git_remote(workspace_id: str, req: GitRemoteRequest):
        """绑定/解绑工作区的 Git 远端仓库地址（存于 metadata.gitRemoteUrl）。

        remoteUrl 为空 = 解绑。非空时做 SSRF 校验：只接受公网 https/ssh，
        内网与云元数据端点被拒绝。
        """
        remote = req.remote_url.strip()
        if remote:
            try:
                assert_safe_clone_url(remote)
            except CloneUrlRejected as exc:
                raise EDITHError(400, "invalid_remote", str(exc)) from exc
        updated = await store.update_metadata(
            req.user_id, workspace_id, {"gitRemoteUrl": remote}
        )
        if updated is None:
            raise EDITHError(404, "not_found", "workspace not found")
        logger.info(
            "workspace %s git remote set to %s", workspace_id, remote or "(cleared)"
        )
        return GitRemoteResponse(workspace_id=workspace_id, remote_url=remote)

    @router.post(
        "/internal/workspaces/{workspace_id}/files",
        response_model=dict,
        status_code=status.HTTP_200_OK,
    )
    async def upload_workspace_files(
        workspace_id: str,
        user_id: str = Query(..., alias="userId", min_length=1),
        files: list[UploadFile] = File(...),  # noqa: B008 - FastAPI 多文件上传标准用法
    ):
        """上传文件到工作区目录（multipart，字段名 file，文件名即相对路径）。

        桌面版的沙箱就是本机的一个目录，所以这里**直接写盘**：没有暂存区、
        没有"上传完成后再同步进沙箱"这一步，也没有第二份副本。

        文件名即工作区内相对路径（如 `src/main.py`），不能是绝对路径或包含 `..`。
        单文件 ≤50MB，单次请求 ≤200MB（沿用浏览器上传的限制；本地写盘本身没有上限，
        但一次请求塞几百 MB 会先把后端打满）。
        """
        if not files:
            raise EDITHError(400, "invalid_request", "no files provided")

        # 校验工作区归属
        workspace = await store.get(user_id, workspace_id)
        if workspace is None:
            raise EDITHError(404, "not_found", "workspace not found")

        # 读取并校验文件
        file_data: list[tuple[str, bytes]] = []
        total = 0
        for upload_file in files:
            rel_path = (upload_file.filename or "").replace("\\", "/").strip()
            if not volume_service.is_safe_rel_path(rel_path):
                raise EDITHError(400, "invalid_path", f"unsafe path: {rel_path}")
            content = await upload_file.read()
            if len(content) > MAX_FILE_BYTES:
                raise EDITHError(400, "file_too_large", f"file too large: {rel_path}")
            total += len(content)
            if total > MAX_TOTAL_BYTES:
                raise EDITHError(400, "total_too_large", "total size exceeds 200MB")
            file_data.append((rel_path, content))

        try:
            written = await volume_service.write_files(user_id, workspace_id, file_data)
        except OSError as exc:
            # 本地写盘失败只可能是磁盘/权限问题，原样带回原因。
            # 这里不再有 E2B 403 的分支：那是云端卷的失败模式，桌面端不可能出现。
            logger.error("failed to write files into workspace %s: %s", workspace_id, exc)
            raise EDITHError(
                507,
                "workspace_write_failed",
                f"写入工作区目录失败：{exc}",
            ) from exc

        return {
            "uploaded": written,
            "fileCount": written,
            "totalSize": total,
            # 落点：面板与排查都需要知道文件到底写进了哪个目录
            "root": volume_service.root_of(workspace_id),
        }

    return router


def build_instruction_router(store: WorkspaceMemoryStore) -> APIRouter:
    """工作区指令路由（整段覆盖式保存）。"""
    router = APIRouter()

    @router.get(
        "/internal/workspaces/{workspace_id}/instructions", response_model=InstructionResponse
    )
    async def get_instruction(
        workspace_id: str,
        user_id: str = Query(..., alias="userId", min_length=1),
    ):
        content = await store.load_instruction(user_id, workspace_id)
        return InstructionResponse(workspace_id=workspace_id, content=content)

    @router.put(
        "/internal/workspaces/{workspace_id}/instructions", response_model=InstructionResponse
    )
    async def save_instruction(
        workspace_id: str,
        req: InstructionRequest,
    ):
        content = req.content.strip()
        await store.save_instruction(req.user_id, workspace_id, content)
        return InstructionResponse(workspace_id=workspace_id, content=content)

    @router.delete(
        "/internal/workspaces/{workspace_id}/instructions",
        status_code=status.HTTP_204_NO_CONTENT,
    )
    async def clear_instruction(
        workspace_id: str,
        user_id: str = Query(..., alias="userId", min_length=1),
    ):
        await store.save_instruction(user_id, workspace_id, "")

    return router


def build_memory_router(store: WorkspaceMemoryStore) -> APIRouter:
    """自动记忆路由（kind='auto'，Phase B 由 AI 写入；前端可见可删）。"""
    router = APIRouter()

    @router.get(
        "/internal/workspaces/{workspace_id}/memories", response_model=WorkspaceMemoryListResponse
    )
    async def list_memories(
        workspace_id: str,
        user_id: str = Query(..., alias="userId", min_length=1),
    ):
        rows = await store.list(user_id, workspace_id)
        return WorkspaceMemoryListResponse(
            memories=[WorkspaceMemoryItem(**row) for row in rows]
        )

    @router.put(
        "/internal/workspaces/{workspace_id}/memories",
        response_model=WorkspaceMemoryCreateResponse,
    )
    async def create_memory(
        workspace_id: str,
        req: WorkspaceMemoryCreateRequest,
    ):
        new_id = await store.add(req.user_id, workspace_id, req.content)
        return WorkspaceMemoryCreateResponse(id=new_id, content=req.content)

    @router.delete(
        "/internal/workspaces/{workspace_id}/memories/{memory_id}",
        status_code=status.HTTP_204_NO_CONTENT,
    )
    async def delete_memory(
        workspace_id: str,
        memory_id: int,
        user_id: str = Query(..., alias="userId", min_length=1),
    ):
        await store.delete(memory_id, user_id)

    return router
