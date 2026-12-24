"""记忆层的 HTTP 路由（管理界面 + 后续抽取链路的写入端）。

惯例沿用 `workspace/http.py`：`/internal/...` 前缀、camelCase 别名、
`userId` 作为必填参数。几处刻意选择：

- **越权一律 404，不用 403**。403 等于告诉调用方「这个 id 确实存在，只是不是你的」，
  那本身就是信息泄露。所有按 id 的操作都以 `WHERE id=? AND user_id=?` 落地。
- **workspace 作用域必须校验归属**：否则用户 A 可以把记忆写进用户 B 的工作区，
  等 B 打开项目时被注入一段自己没写过的「约定」。
- **冲突返回 409**，不静默覆盖：改内容撞上已有 active 记忆时，让用户决定是
  supersede 还是改文案，而不是替他选一个。
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Query

from ..http_utils import EDITHError
from ..workspace.store import WorkspaceStore
from .store import MemoryStore
from .types import (
    ALLOWED_CATEGORIES,
    ALLOWED_SCOPES,
    ALLOWED_STATUS,
    MAX_CONTENT_CHARS,
    MAX_EVIDENCE_PER_WRITE,
    MAX_QUOTE_CHARS,
    SCOPE_USER,
    STATUS_ACTIVE,
    STATUS_ALL,
    STATUS_CANDIDATE,
    STATUS_REVOKED,
    EvidenceInput,
    EvidenceListResponse,
    EvidenceResponse,
    MemoryConfirmRequest,
    MemoryConflict,
    MemoryCreateRequest,
    MemoryCreateResponse,
    MemoryDeleteResponse,
    MemoryDetailResponse,
    MemoryInvalid,
    MemoryItemResponse,
    MemoryListResponse,
    MemoryStatsResponse,
    MemorySupersedes,
    MemoryUpdateRequest,
)

logger = logging.getLogger(__name__)


def _invalid(message: str) -> EDITHError:
    """参数不合法 → 400。

    与 `http_utils` 把 `RequestValidationError` 折成 400 保持一致：前端只需处理
    「400 = 入参不对」一种情况。混入 422 会让同一个界面要判断两套码，
    而两套码背后的含义完全相同。
    """
    return EDITHError(400, "invalid_request", message)


def _not_found() -> EDITHError:
    return EDITHError(404, "not_found", "memory not found")


def _check_scope(scope: str) -> None:
    if scope not in ALLOWED_SCOPES:
        raise _invalid(f"scope must be one of {', '.join(ALLOWED_SCOPES)}")


def _check_category(category: str) -> None:
    if category not in ALLOWED_CATEGORIES:
        raise _invalid(f"category must be one of {', '.join(ALLOWED_CATEGORIES)}")


def _check_status(status: str) -> None:
    if status != STATUS_ALL and status not in ALLOWED_STATUS:
        raise _invalid(f"status must be one of {', '.join(ALLOWED_STATUS)} or all")


def _check_content(content: str) -> str:
    content = (content or "").strip()
    if not content:
        raise _invalid("content is required")
    if len(content) > MAX_CONTENT_CHARS:
        raise _invalid(f"content exceeds {MAX_CONTENT_CHARS} characters")
    return content


# 创建时只允许这两个初始状态：superseded / revoked / archived 是流转结果，
# 让它们出现在请求里等于绕过状态机（用户可以直接把一条记忆标成「已被取代」）。
_CREATABLE_STATUS = (STATUS_ACTIVE, STATUS_CANDIDATE)


def _check_creatable_status(status: str) -> None:
    if status not in _CREATABLE_STATUS:
        raise _invalid("status must be active or candidate when creating")


def build_memory_router(store: MemoryStore, workspaces: WorkspaceStore) -> APIRouter:
    """记忆 CRUD + 证据 + 计数。挂载点见 `main.py`。"""
    router = APIRouter()

    async def _detail(user_id: str, row: dict) -> MemoryDetailResponse:
        """详情响应：把 `contradicts_id` 解成「确认后会取代谁」。

        只有 candidate 才解析。已生效/已取代的行走这个字段没有意义，
        而且旧得快——把它显示出来只会让用户以为还有一件待办。
        """
        supersedes = None
        target = row.get("contradicts_id")
        if row.get("status") == STATUS_CANDIDATE and isinstance(target, int):
            old = await store.get(user_id, target)
            if old is not None and int(old["id"]) != int(row["id"]):
                supersedes = MemorySupersedes(
                    id=int(old["id"]), content=str(old["content"])
                )
        return MemoryDetailResponse(**row, supersedes=supersedes)

    async def _resolve_scope_id(user_id: str, scope: str, scope_id: str) -> str:
        """把作用域归一化成落库值，并校验工作区归属。

        user 级强制空串：作用域与 scope_id 不一致的行，会在召回时既不命中
        user 级也不命中 workspace 级——一条存下来却永远读不到的记忆。
        """
        if scope == SCOPE_USER:
            return ""
        target = (scope_id or "").strip()
        if not target:
            raise _invalid("scopeId is required when scope is workspace")
        if await workspaces.get(user_id, target) is None:
            # 不存在与不属于同一处理：都是 404，避免探测他人的工作区 id
            raise EDITHError(404, "not_found", "workspace not found")
        return target

    # 注意：`/internal/memories/stats` 必须注册在 `/internal/memories/{memory_id}` 之前。
    # 否则 "stats" 会被当成路径参数交给 int 解析，得到 422 而不是计数结果。
    @router.get("/internal/memories/stats", response_model=MemoryStatsResponse)
    async def memory_stats(
        user_id: str = Query(..., alias="userId", min_length=1),
    ):
        counts = await store.counts(user_id)
        return MemoryStatsResponse(
            by_status=counts["byStatus"],
            by_scope=counts["byScope"],
            by_category=counts["byCategory"],
            legacy_auto=await store.legacy_auto_count(user_id),
        )

    @router.get("/internal/memories", response_model=MemoryListResponse)
    async def list_memories(
        user_id: str = Query(..., alias="userId", min_length=1),
        scope: str | None = None,
        scope_id: str | None = Query(None, alias="scopeId"),
        category: str | None = None,
        status: str = STATUS_ACTIVE,
        q: str | None = None,
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
    ):
        if scope is not None:
            _check_scope(scope)
        if category is not None:
            _check_category(category)
        _check_status(status)

        rows = await store.list(
            user_id,
            scope=scope,
            scope_id=scope_id,
            category=category,
            status=status,
            query=q,
            limit=limit,
            offset=offset,
        )
        total = await store.count_filtered(
            user_id,
            scope=scope,
            scope_id=scope_id,
            category=category,
            status=status,
            query=q,
        )
        return MemoryListResponse(
            memories=[MemoryItemResponse(**row) for row in rows], total=total
        )

    @router.post("/internal/memories", response_model=MemoryCreateResponse)
    async def create_memory(req: MemoryCreateRequest):
        _check_scope(req.scope)
        _check_category(req.category)
        _check_creatable_status(req.status)
        content = _check_content(req.content)
        scope_id = await _resolve_scope_id(req.user_id, req.scope, req.scope_id)

        if len(req.evidence) > MAX_EVIDENCE_PER_WRITE:
            raise _invalid(
                f"at most {MAX_EVIDENCE_PER_WRITE} evidence items per write"
            )
        evidence: list[EvidenceInput] = []
        for item in req.evidence:
            quote = (item.quote or "").strip()
            if not quote:
                raise _invalid("evidence quote is empty")
            if len(quote) > MAX_QUOTE_CHARS:
                raise _invalid(f"quote exceeds {MAX_QUOTE_CHARS} characters")
            evidence.append(
                EvidenceInput(
                    quote=quote,
                    session_id=item.session_id,
                    request_id=item.request_id,
                    message_id=item.message_id,
                )
            )

        try:
            memory_id = await store.add(
                req.user_id,
                scope=req.scope,
                scope_id=scope_id,
                content=content,
                category=req.category,
                source=req.source,
                priority=req.priority,
                status=req.status,
                evidence=evidence,
                contradicts_id=req.contradicts_id,
            )
        except MemoryInvalid as exc:
            raise _invalid(str(exc)) from exc

        created = memory_id is not None
        if memory_id is None:
            # 幂等命中：把已存在那条的 id 回给调用方，让它能继续挂证据
            memory_id = await store.find_active_id(
                req.user_id,
                scope=req.scope,
                scope_id=scope_id,
                content=content,
                status=req.status,
            )
            if memory_id is None:
                raise EDITHError(409, "memory_conflict", "memory conflicts with an existing row")
        return MemoryCreateResponse(id=memory_id, status=req.status, created=created)

    @router.get("/internal/memories/{memory_id}", response_model=MemoryDetailResponse)
    async def get_memory(
        memory_id: int,
        user_id: str = Query(..., alias="userId", min_length=1),
    ):
        row = await store.get(user_id, memory_id)
        if row is None:
            raise _not_found()
        return await _detail(user_id, row)

    @router.patch("/internal/memories/{memory_id}", response_model=MemoryDetailResponse)
    async def update_memory(memory_id: int, req: MemoryUpdateRequest):
        if req.category is not None:
            _check_category(req.category)
        content = _check_content(req.content) if req.content is not None else None
        try:
            updated = await store.update(
                req.user_id,
                memory_id,
                content=content,
                category=req.category,
                priority=req.priority,
                confidence=req.confidence,
            )
        except MemoryConflict as exc:
            raise EDITHError(409, "memory_conflict", str(exc)) from exc
        except MemoryInvalid as exc:
            raise _invalid(str(exc)) from exc
        if not updated:
            raise _not_found()
        row = await store.get(req.user_id, memory_id)
        if row is None:  # 极小概率：更新成功但随即被撤销，按不存在处理
            raise _not_found()
        return await _detail(req.user_id, row)

    @router.delete("/internal/memories/{memory_id}", response_model=MemoryDeleteResponse)
    async def delete_memory(
        memory_id: int,
        user_id: str = Query(..., alias="userId", min_length=1),
    ):
        """软删除：置为 revoked。行与证据都留着，审计才追得回「当时凭什么这么记」。"""
        if not await store.revoke(user_id, memory_id):
            raise _not_found()
        return MemoryDeleteResponse(id=memory_id, status=STATUS_REVOKED)

    @router.get(
        "/internal/memories/{memory_id}/evidence", response_model=EvidenceListResponse
    )
    async def list_evidence(
        memory_id: int,
        user_id: str = Query(..., alias="userId", min_length=1),
    ):
        if await store.get(user_id, memory_id) is None:
            raise _not_found()
        rows = await store.list_evidence(user_id, memory_id)
        return EvidenceListResponse(
            evidence=[EvidenceResponse(**row) for row in rows]
        )

    @router.post(
        "/internal/memories/{memory_id}/confirm", response_model=MemoryDetailResponse
    )
    async def confirm_memory(memory_id: int, req: MemoryConfirmRequest):
        """确认一条候选记忆（candidate → active）。

        确认的语义是「以这条为准」：若已存在同内容的 active，`promote` 会先取代
        旧行再提升，不需要用户手动去删旧的那条。

        重复点击不报错：已经不是候选时原样返回当前状态。报 404 会让用户以为
        记录丢了，而他刚刚只是点了两下。
        """
        row = await store.get(req.user_id, memory_id)
        if row is None:
            raise _not_found()
        if row["status"] != STATUS_CANDIDATE:
            return await _detail(req.user_id, row)
        if not await store.promote(req.user_id, memory_id):
            raise _not_found()
        promoted = await store.get(req.user_id, memory_id)
        if promoted is None:  # 极小概率：提升后立刻被撤销
            raise _not_found()
        return await _detail(req.user_id, promoted)

    return router
