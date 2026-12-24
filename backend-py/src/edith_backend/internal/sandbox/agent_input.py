"""sandbox 的 Agent 输入：校验本次运行可引用的用户上传文件。

对应 Go 版 internal/sandbox/agent_input.go。
"""

from __future__ import annotations

import posixpath

from .service import Service
from .types import FileType
from .workspace import WORKSPACE, relative_path, workspace_path


class AgentInput:
    def __init__(self, service: Service) -> None:
        self._service = service

    async def validate_uploads(
        self, user_id: str, session_id: str, paths: list[str]
    ) -> list[str]:
        """只接受当前用户、当前会话 uploads/ 内已存在的普通文件。"""
        if not paths:
            return []
        sandbox = await self._service.existing_workspace(user_id, session_id)
        validated: list[str] = []
        seen: set[str] = set()
        for value in paths:
            relative = value.strip().replace("\\", "/")
            if (
                not relative.startswith(WORKSPACE.uploads + "/")
                or posixpath.normpath(relative) != relative
                or ".." in relative
            ):
                raise ValueError(f"file must be inside {WORKSPACE.uploads}/")
            if relative in seen:
                continue
            info = await sandbox.files.get_info(posixpath.join(WORKSPACE.root, relative))
            if info.type == FileType.DIR:
                raise ValueError(f"uploaded file does not exist: {relative}")
            seen.add(relative)
            validated.append(relative)
        return validated

    async def validate_workspace_files(
        self, user_id: str, session_id: str, paths: list[str]
    ) -> list[str]:
        """只接受**当前会话工作区内已存在**的普通文件。

        与 `validate_uploads` 的区别：这里不涉及复制或登记。用户是从文件面板里
        点选沙箱里本来就有的项目文件，所以只需要证明「这个路径属于当前工作区」。
        校验走 `workspace_path`——它负责补全/校验 `workspace/{id}` 段、拒绝 `..`
        与越权，和工具层用的是同一套规则，不另起一份。
        """
        if not paths:
            return []
        sandbox = await self._service.existing_workspace(user_id, session_id)
        workspace_id = await self._service.session_workspace_id(user_id, session_id)
        validated: list[str] = []
        seen: set[str] = set()
        for value in paths:
            relative = value.strip().replace("\\", "/").rstrip("/")
            if not relative.startswith(WORKSPACE.workspace + "/"):
                raise ValueError(f"file must be inside {WORKSPACE.workspace}/")
            try:
                absolute = workspace_path(
                    relative, allow_root=False, current_workspace_id=workspace_id
                )
            except (ValueError, PermissionError) as exc:
                raise ValueError(f"invalid workspace file: {relative}（{exc}）") from exc
            canonical = relative_path(absolute)
            if canonical in seen:
                continue
            try:
                info = await sandbox.files.get_info(absolute)
            except FileNotFoundError as exc:
                raise ValueError(f"workspace file does not exist: {canonical}") from exc
            if info.type == FileType.DIR:
                raise ValueError(
                    f"只支持单个文件：{canonical} 是目录（要看整个目录请用工作区）"
                )
            seen.add(canonical)
            validated.append(canonical)
        return validated
