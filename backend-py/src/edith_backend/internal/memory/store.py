"""记忆主表与证据表的访问器。

与 `session/constraint_store.py` 的关系是「有取有舍」：

照搬：`status + superseded_by` 状态机、部分唯一索引去重、`priority` 供注入截断。
不照搬：单条 `source_message_id` 内联（改独立 `memory_evidence` 表），
        以及「每个方法各 commit」的写法（记忆 + N 条证据必须在同一个 commit 之前写完，
        否则会留下「记忆已存、证据没存」的半截数据）。

事务边界（已知限制，本阶段不解决）：全进程共享一个 `aiosqlite` 连接，
一次 `commit` 会连带提交同一连接上其它协程尚未提交的语句。现有 `constraint_store`
就是这个模型，沿用而不在这里引入事务框架——真正的修复需要在连接层做 per-request
连接池，那是另一件事。
"""

from __future__ import annotations

import logging

import aiosqlite

from .types import (
    ALLOWED_CATEGORIES,
    ALLOWED_SCOPES,
    ALLOWED_STATUS,
    MAX_CONTENT_CHARS,
    MAX_EVIDENCE_PER_WRITE,
    MAX_QUOTE_CHARS,
    STATUS_ACTIVE,
    STATUS_ALL,
    STATUS_ARCHIVED,
    STATUS_CANDIDATE,
    STATUS_REVOKED,
    STATUS_SUPERSEDED,
    EvidenceInput,
    MemoryConflict,
    MemoryInvalid,
    MemoryNotFound,
)

logger = logging.getLogger(__name__)

_MEMORY_COLUMNS = (
    "id",
    "user_id",
    "scope",
    "scope_id",
    "category",
    "content",
    "status",
    "confidence",
    "source",
    "priority",
    "superseded_by",
    "created_at",
    "updated_at",
    # 阶段 4：追加在末尾，与 `ALTER TABLE ... ADD COLUMN` 的顺序一致。
    # 所有 SELECT 都按名字列出列，位置只在 `_row_to_dict` 的 zip 里起作用。
    "contradicts_id",
)
_SELECT_MEMORY = "SELECT " + ", ".join(_MEMORY_COLUMNS) + " FROM memories"

_EVIDENCE_COLUMNS = (
    "id",
    "memory_id",
    "user_id",
    "session_id",
    "request_id",
    "message_id",
    "quote",
    "created_at",
)
_SELECT_EVIDENCE = "SELECT " + ", ".join(_EVIDENCE_COLUMNS) + " FROM memory_evidence"

# 分组计数用的列名白名单：列名要拼进 SQL，绝不能来自请求参数。
_GROUPABLE = ("status", "scope", "category")


def _row_to_dict(row, columns=_MEMORY_COLUMNS) -> dict:
    return dict(zip(columns, row))


def _like(term: str) -> str:
    """把关键词转成 LIKE 模式：转义 `%` `_` `\\`，避免用户输入被当成通配符。"""
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


class MemoryStore:
    """记忆的读写门面。所有方法都要求 `user_id`，隔离由签名强制而非调用方自觉。"""

    def __init__(self, db: aiosqlite.Connection) -> None:
        self._db = db

    # ------------------------------------------------------------------ 写入

    async def add(
        self,
        user_id: str,
        *,
        scope: str,
        scope_id: str,
        content: str,
        category: str = "fact",
        source: str = "manual",
        confidence: float = 1.0,
        priority: int = 100,
        status: str = STATUS_ACTIVE,
        evidence: list[EvidenceInput] | None = None,
        contradicts_id: int | None = None,
    ) -> int | None:
        """新增一条记忆；同作用域已有同内容、**同状态**的记录时返回 None（幂等）。

        `status` 是阶段 2 新增的：抽取链路的低置信度结果直接落 `candidate`，
        不经过「先写 active 再改状态」——那会在两个 commit 之间露出一条本该
        待确认、却已经生效的记忆。

        证据在**同一个 commit** 之前写完：任何一步失败都整体回滚，
        不会出现「记忆在、来源丢了」的记录——那种记忆无法审计，也无法判断能否删除。
        """
        content = (content or "").strip()
        if not content:
            return None
        self._validate(scope=scope, category=category, content=content)
        if status not in ALLOWED_STATUS:
            raise MemoryInvalid(f"invalid status: {status}")
        items = self._prepare_evidence(evidence)
        contradicts_id = await self._resolve_contradiction(
            user_id, contradicts_id, scope=scope, scope_id=scope_id
        )

        memory_id = 0
        try:
            # `INSERT OR IGNORE` 而不是裸 INSERT + 捕获 IntegrityError：
            # 全进程共享一个连接，`rollback()` 会把**同连接上其它协程**尚未提交的
            # 写入一起撤销。抽取是并发的（两个 run 同时结束），一次去重失败就能
            # 把另一个任务刚写好的记忆抹掉——症状是「日志说成功，库里没有」。
            # 用 IGNORE 让冲突根本不产生事务回滚点。
            cursor = await self._db.execute(
                """
                INSERT OR IGNORE INTO memories
                    (user_id, scope, scope_id, category, content, status,
                     confidence, source, priority, contradicts_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    scope,
                    scope_id,
                    category,
                    content,
                    status,
                    float(confidence),
                    source,
                    int(priority),
                    contradicts_id,
                ),
            )
            if not await self._changes():
                return None  # 部分唯一索引挡下了重复：幂等命中，不是错误
            memory_id = int(cursor.lastrowid or 0)
            for item in items:
                await self._db.execute(
                    """
                    INSERT INTO memory_evidence
                        (memory_id, user_id, session_id, request_id, message_id, quote)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        memory_id,
                        user_id,
                        item.session_id,
                        item.request_id,
                        item.message_id,
                        item.quote,
                    ),
                )
            await self._db.commit()
        except Exception:
            await self._db.rollback()
            raise
        return memory_id

    async def update(
        self,
        user_id: str,
        memory_id: int,
        *,
        content: str | None = None,
        category: str | None = None,
        priority: int | None = None,
        confidence: float | None = None,
    ) -> bool:
        """编辑 active 记忆的内容/分类/优先级/置信度。

        改 content 会重新走唯一索引：与已有 active 冲突时抛 `MemoryConflict`，
        而不是静默吞掉——用户以为改成了，界面却还是旧的那条，是最难排查的一类 bug。
        """
        assignments: list[str] = []
        params: list[object] = []

        if content is not None:
            content = content.strip()
            if not content:
                raise MemoryInvalid("content is empty")
            if len(content) > MAX_CONTENT_CHARS:
                raise MemoryInvalid(
                    f"content exceeds {MAX_CONTENT_CHARS} characters"
                )
            assignments.append("content = ?")
            params.append(content)
        if category is not None:
            if category not in ALLOWED_CATEGORIES:
                raise MemoryInvalid(f"invalid category: {category}")
            assignments.append("category = ?")
            params.append(category)
        if priority is not None:
            assignments.append("priority = ?")
            params.append(int(priority))
        if confidence is not None:
            assignments.append("confidence = ?")
            params.append(float(confidence))
        if not assignments:
            raise MemoryInvalid("no fields to update")

        assignments.append("updated_at = CURRENT_TIMESTAMP")
        params.extend([memory_id, user_id, STATUS_ACTIVE])
        # 同样用 OR IGNORE 避开 rollback：冲突时这条 UPDATE 被整条跳过，
        # 没有任何语句需要撤销，也就不必去动共享连接的事务状态。
        cursor = await self._db.execute(
            f"UPDATE OR IGNORE memories SET {', '.join(assignments)} "
            "WHERE id = ? AND user_id = ? AND status = ?",
            tuple(params),
        )
        if cursor.rowcount > 0:
            await self._db.commit()
            return True
        # 没有改动，两种可能：唯一索引挡下了（冲突），或行不存在/已非 active。
        if await self._is_active(user_id, memory_id):
            raise MemoryConflict("active memory with same content exists")
        return False

    async def supersede(self, user_id: str, old_id: int, new_id: int) -> bool:
        """用新记忆取代旧记忆：旧的不删，标记失效并指向继任者。

        `new_id` 必须存在且属于该 user 且仍是 active——否则会造出指向
        「不存在的继任者」的悬空链接，历史从此读不懂。

        **两个作用域必须一致**。这条限制是阶段 4 加的：用户级偏好与某个项目的
        约定可以同时成立（「我用 pnpm」和「这个仓库用 npm」并不矛盾），跨作用域
        取代会把一个项目的决定悄悄扩散成全局事实。跨作用域的两条记忆由人决定
        去留，不交给模型。
        """
        if old_id == new_id:
            return False
        if not await self._is_active(user_id, new_id):
            return False
        old_scope = await self._scope_of(user_id, old_id)
        new_scope = await self._scope_of(user_id, new_id)
        if old_scope is None or new_scope is None or old_scope != new_scope:
            logger.info(
                "memory_supersede_scope_mismatch user=%s old=%s new=%s",
                user_id,
                old_id,
                new_id,
            )
            return False
        cursor = await self._db.execute(
            """
            UPDATE memories
               SET status = ?, superseded_by = ?, updated_at = CURRENT_TIMESTAMP
             WHERE id = ? AND user_id = ? AND status = ?
               AND scope = ? AND scope_id = ?
            """,
            (
                STATUS_SUPERSEDED,
                new_id,
                old_id,
                user_id,
                STATUS_ACTIVE,
                old_scope[0],
                old_scope[1],
            ),
        )
        await self._db.commit()
        return cursor.rowcount > 0

    async def revoke(self, user_id: str, memory_id: int) -> bool:
        """撤销：软删除，保留行与证据以便审计「为什么当时那么记」。"""
        return await self._set_status(user_id, memory_id, STATUS_REVOKED)

    async def archive(self, user_id: str, memory_id: int) -> bool:
        """归档：退出注入但不算撤销（阶段 4 的整理功能使用）。"""
        return await self._set_status(user_id, memory_id, STATUS_ARCHIVED)

    async def promote(self, user_id: str, memory_id: int) -> bool:
        """候选 → 生效（用户确认）。与已有同内容 active 冲突时先取代旧行。

        顺序不能反：**先**把冲突的旧行标 superseded，**再**提升候选。反过来（先提升）
        会撞上 active 唯一索引直接失败，而调用方看到的只是「确认没成功」，
        完全不知道是因为库里已有一条同内容的记忆。

        两步必须在同一个 commit 之前完成，否则中间那一瞬「旧行已失效、新行未生效」，
        期间任何一次召回都拿不到这条事实。
        """
        cursor = await self._db.execute(
            f"{_SELECT_MEMORY} WHERE id = ? AND user_id = ? AND status = ?",
            (memory_id, user_id, STATUS_CANDIDATE),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return False
        candidate = _row_to_dict(row)

        cursor = await self._db.execute(
            "SELECT id FROM memories "
            " WHERE user_id = ? AND scope = ? AND scope_id = ? AND content = ? "
            "   AND status = ? AND id <> ?",
            (
                user_id,
                candidate["scope"],
                candidate["scope_id"],
                candidate["content"],
                STATUS_ACTIVE,
                memory_id,
            ),
        )
        conflict = await cursor.fetchone()
        await cursor.close()

        # 要取代的目标可能有两个，来源不同但语义一致：
        #   ① 同内容的 active（唯一索引挡着，不取代它就无法提升）；
        #   ② 这条候选自己在抽取时记下的矛盾对象（内容不同、观点相反）。
        # 阶段 2 只处理 ①：低置信度的矛盾落成 candidate 后，②的信息就丢了，
        # 用户点「确认」只会得到一条与旧记忆并存的新记忆，两条互相矛盾。
        targets: list[int] = []
        if conflict is not None:
            targets.append(int(conflict[0]))
        contradiction = candidate.get("contradicts_id")
        if isinstance(contradiction, int) and contradiction not in targets:
            if contradiction != memory_id:
                targets.append(contradiction)

        try:
            for target in targets:
                # 作用域条件写进 WHERE：跨工作区的「矛盾」不构成取代关系，
                # 这里静默跳过而不是报错——确认一条记忆不该因为旧目标
                # 已经换了作用域而失败。
                await self._db.execute(
                    "UPDATE memories SET status = ?, superseded_by = ?, "
                    "       updated_at = CURRENT_TIMESTAMP "
                    " WHERE id = ? AND user_id = ? AND status = ? "
                    "   AND scope = ? AND scope_id = ?",
                    (
                        STATUS_SUPERSEDED,
                        memory_id,
                        target,
                        user_id,
                        STATUS_ACTIVE,
                        candidate["scope"],
                        candidate["scope_id"],
                    ),
                )
            cursor = await self._db.execute(
                "UPDATE memories SET status = ?, updated_at = CURRENT_TIMESTAMP "
                " WHERE id = ? AND user_id = ? AND status = ?",
                (STATUS_ACTIVE, memory_id, user_id, STATUS_CANDIDATE),
            )
        except aiosqlite.IntegrityError:
            # 极小概率：查完冲突到 UPDATE 之间别人插了一条同内容 active
            await self._db.rollback()
            return False
        await self._db.commit()
        return cursor.rowcount > 0

    async def active_digest(
        self,
        user_id: str,
        *,
        scope_id: str = "",
        limit: int = 50,
    ) -> list[dict]:
        """给 Judge 的「已有记忆」摘要：用户级全给，工作区级只给当前这个。

        不带证据、不带正文全文（截 60 字）：Judge 需要的是「有没有重复/冲突」，
        不是完整内容。给多了既贵又会让它把注意力花在无关条目上。
        """
        clauses = ["user_id = ?", "status = ?"]
        params: list[object] = [user_id, STATUS_ACTIVE]
        if scope_id:
            clauses.append("((scope = 'user') OR (scope = 'workspace' AND scope_id = ?))")
            params.append(scope_id)
        else:
            clauses.append("scope = 'user'")

        cursor = await self._db.execute(
            f"{_SELECT_MEMORY} WHERE {' AND '.join(clauses)} "
            "ORDER BY priority DESC, updated_at DESC LIMIT ?",
            (*params, max(1, int(limit))),
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [
            {
                "id": int(row[0]),
                "scope": str(row[2]),
                "content": str(row[5])[:60],
            }
            for row in rows
        ]

    async def add_evidence(
        self,
        user_id: str,
        memory_id: int,
        *,
        quote: str,
        session_id: str | None = None,
        request_id: str | None = None,
        message_id: int | None = None,
    ) -> int:
        """追加一条证据。记忆不属于该 user 时抛 `MemoryNotFound`。"""
        quote = (quote or "").strip()
        if not quote:
            raise MemoryInvalid("evidence quote is empty")
        if len(quote) > MAX_QUOTE_CHARS:
            raise MemoryInvalid(f"quote exceeds {MAX_QUOTE_CHARS} characters")
        if not await self._exists(user_id, memory_id):
            raise MemoryNotFound(f"memory not found: {memory_id}")

        cursor = await self._db.execute(
            """
            INSERT INTO memory_evidence
                (memory_id, user_id, session_id, request_id, message_id, quote)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (memory_id, user_id, session_id, request_id, message_id, quote),
        )
        await self._db.commit()
        return int(cursor.lastrowid or 0)

    # ------------------------------------------------------------------ 读取

    async def get(self, user_id: str, memory_id: int) -> dict | None:
        """单条（含证据列表）。不属于该 user 时返回 None，与「不存在」不可区分。"""
        cursor = await self._db.execute(
            f"{_SELECT_MEMORY} WHERE id = ? AND user_id = ?", (memory_id, user_id)
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return None
        data = _row_to_dict(row)
        data["evidence"] = await self.list_evidence(user_id, memory_id)
        return data

    async def list(
        self,
        user_id: str,
        *,
        scope: str | None = None,
        scope_id: str | None = None,
        category: str | None = None,
        status: str = STATUS_ACTIVE,
        query: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict]:
        """管理界面用列表。`status='all'` 表示不过滤；排序固定为最新更新优先。"""
        where, params = self._filters(
            user_id,
            scope=scope,
            scope_id=scope_id,
            category=category,
            status=status,
            query=query,
        )
        cursor = await self._db.execute(
            f"{_SELECT_MEMORY} WHERE {where} "
            "ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
            (*params, max(0, int(limit)), max(0, int(offset))),
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [_row_to_dict(row) for row in rows]

    async def count_filtered(
        self,
        user_id: str,
        *,
        scope: str | None = None,
        scope_id: str | None = None,
        category: str | None = None,
        status: str = STATUS_ACTIVE,
        query: str | None = None,
    ) -> int:
        """与 `list` 同一套过滤条件的总数（分页需要它，但不能靠 len(rows)）。"""
        where, params = self._filters(
            user_id,
            scope=scope,
            scope_id=scope_id,
            category=category,
            status=status,
            query=query,
        )
        cursor = await self._db.execute(
            f"SELECT COUNT(*) FROM memories WHERE {where}", tuple(params)
        )
        row = await cursor.fetchone()
        await cursor.close()
        return int(row[0]) if row else 0

    async def list_evidence(self, user_id: str, memory_id: int) -> list[dict]:
        """某条记忆的全部证据（按 id 升序 = 写入顺序）。"""
        cursor = await self._db.execute(
            f"{_SELECT_EVIDENCE} WHERE memory_id = ? AND user_id = ? ORDER BY id",
            (memory_id, user_id),
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [_row_to_dict(row, _EVIDENCE_COLUMNS) for row in rows]

    async def find_active_id(
        self,
        user_id: str,
        *,
        scope: str,
        scope_id: str,
        content: str,
        status: str = STATUS_ACTIVE,
    ) -> int | None:
        """按唯一索引的维度反查已存在的同状态 id。

        名字沿用 `find_active_id`（阶段 1），但 `status` 可传 candidate——
        调用方需要知道「幂等命中的是哪一条」才能把 id 回给前端。
        """
        cursor = await self._db.execute(
            f"{_SELECT_MEMORY} WHERE user_id = ? AND scope = ? AND scope_id = ? "
            "AND content = ? AND status = ?",
            (user_id, scope, scope_id, (content or "").strip(), status),
        )
        row = await cursor.fetchone()
        await cursor.close()
        return int(row[0]) if row else None

    async def counts(self, user_id: str) -> dict[str, dict[str, int]]:
        """按状态 / 作用域 / 分类分组计数（管理界面与迁移校验共用）。"""
        return {
            "byStatus": await self._group_count(user_id, "status"),
            "byScope": await self._group_count(user_id, "scope"),
            "byCategory": await self._group_count(user_id, "category"),
        }

    # ------------------------------------------------------------------ 迁移与运维

    async def legacy_auto_count(self, user_id: str | None = None) -> int:
        """旧表 `project_memories.kind='auto'` 的条数（只读，迁移校验用）。"""
        if user_id is None:
            cursor = await self._db.execute(
                "SELECT COUNT(*) FROM project_memories WHERE kind = 'auto'"
            )
        else:
            cursor = await self._db.execute(
                "SELECT COUNT(*) FROM project_memories WHERE kind = 'auto' AND user_id = ?",
                (user_id,),
            )
        row = await cursor.fetchone()
        await cursor.close()
        return int(row[0]) if row else 0

    # ------------------------------------------------------------------ 内部

    def _validate(self, *, scope: str, category: str, content: str) -> None:
        if scope not in ALLOWED_SCOPES:
            raise MemoryInvalid(f"invalid scope: {scope}")
        if category not in ALLOWED_CATEGORIES:
            raise MemoryInvalid(f"invalid category: {category}")
        if len(content) > MAX_CONTENT_CHARS:
            raise MemoryInvalid(f"content exceeds {MAX_CONTENT_CHARS} characters")

    def _prepare_evidence(
        self, evidence: list[EvidenceInput] | None
    ) -> list[EvidenceInput]:
        """写入前把证据全部校验一遍：宁可整体拒绝，也不要写一半。"""
        if not evidence:
            return []
        if len(evidence) > MAX_EVIDENCE_PER_WRITE:
            raise MemoryInvalid(
                f"at most {MAX_EVIDENCE_PER_WRITE} evidence items per write"
            )
        prepared: list[EvidenceInput] = []
        for item in evidence:
            quote = (item.quote or "").strip()
            if not quote:
                raise MemoryInvalid("evidence quote is empty")
            if len(quote) > MAX_QUOTE_CHARS:
                raise MemoryInvalid(f"quote exceeds {MAX_QUOTE_CHARS} characters")
            prepared.append(
                EvidenceInput(
                    quote=quote,
                    session_id=item.session_id,
                    request_id=item.request_id,
                    message_id=item.message_id,
                )
            )
        return prepared

    def _filters(
        self,
        user_id: str,
        *,
        scope: str | None,
        scope_id: str | None,
        category: str | None,
        status: str | None,
        query: str | None,
    ) -> tuple[str, list[object]]:
        """拼 WHERE 子句。纯字符串处理，不涉及 IO，所以是同步函数。"""
        clauses = ["user_id = ?"]
        params: list[object] = [user_id]
        if scope:
            clauses.append("scope = ?")
            params.append(scope)
        if scope_id is not None:
            clauses.append("scope_id = ?")
            params.append(scope_id)
        if category:
            clauses.append("category = ?")
            params.append(category)
        if status and status != STATUS_ALL:
            clauses.append("status = ?")
            params.append(status)
        term = (query or "").strip()
        if term:
            pattern = _like(term)
            # 关键词同时匹配正文与证据原文：用户记得的往往是原话，而正文是提炼后的句子
            clauses.append(
                "(content LIKE ? ESCAPE '\\' OR EXISTS ("
                "SELECT 1 FROM memory_evidence AS e "
                "WHERE e.memory_id = memories.id AND e.quote LIKE ? ESCAPE '\\'))"
            )
            params.extend([pattern, pattern])
        return " AND ".join(clauses), params

    async def _group_count(self, user_id: str, column: str) -> dict[str, int]:
        if column not in _GROUPABLE:  # 列名拼进 SQL，只接受白名单
            raise MemoryInvalid(f"invalid group column: {column}")
        cursor = await self._db.execute(
            f"SELECT {column}, COUNT(*) FROM memories WHERE user_id = ? GROUP BY {column}",
            (user_id,),
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return {str(row[0]): int(row[1]) for row in rows}

    async def _changes(self) -> int:
        """最近一条 DML 实际影响的行数。

        `INSERT OR IGNORE` 被唯一索引挡下时 `changes()` 为 0，而 `cursor.lastrowid`
        仍可能是上一条语句的值——所以「有没有插进去」必须靠这个判断。
        """
        cursor = await self._db.execute("SELECT changes()")
        row = await cursor.fetchone()
        await cursor.close()
        return int(row[0]) if row else 0

    async def _exists(self, user_id: str, memory_id: int) -> bool:
        cursor = await self._db.execute(
            "SELECT 1 FROM memories WHERE id = ? AND user_id = ?",
            (memory_id, user_id),
        )
        row = await cursor.fetchone()
        await cursor.close()
        return row is not None

    async def _scope_of(self, user_id: str, memory_id: int) -> tuple[str, str] | None:
        cursor = await self._db.execute(
            "SELECT scope, scope_id FROM memories WHERE id = ? AND user_id = ?",
            (memory_id, user_id),
        )
        row = await cursor.fetchone()
        await cursor.close()
        return (str(row[0]), str(row[1])) if row else None

    async def _resolve_contradiction(
        self,
        user_id: str,
        contradicts_id: int | None,
        *,
        scope: str,
        scope_id: str,
    ) -> int | None:
        """校验「拟取代对象」是否可用；不可用就丢掉这个指针，而不是让整条写入失败。

        丢掉指针的代价是「确认时不会自动取代旧行」，用户仍然看到两条并手动处理；
        让写入失败的代价是这条新记忆根本不存在。前者可以补，后者不能。
        """
        if not isinstance(contradicts_id, int) or contradicts_id <= 0:
            return None
        target = await self._scope_of(user_id, contradicts_id)
        if target is None or target != (scope, scope_id):
            logger.info(
                "memory_contradicts_dropped user=%s target=%s reason=scope_or_owner",
                user_id,
                contradicts_id,
            )
            return None
        if not await self._is_active(user_id, contradicts_id):
            return None
        return contradicts_id

    async def _is_active(self, user_id: str, memory_id: int) -> bool:
        cursor = await self._db.execute(
            "SELECT 1 FROM memories WHERE id = ? AND user_id = ? AND status = ?",
            (memory_id, user_id, STATUS_ACTIVE),
        )
        row = await cursor.fetchone()
        await cursor.close()
        return row is not None

    async def _set_status(self, user_id: str, memory_id: int, status: str) -> bool:
        cursor = await self._db.execute(
            """
            UPDATE memories SET status = ?, updated_at = CURRENT_TIMESTAMP
             WHERE id = ? AND user_id = ? AND status = ?
            """,
            (status, memory_id, user_id, STATUS_ACTIVE),
        )
        await self._db.commit()
        return cursor.rowcount > 0
