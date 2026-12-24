"""记忆存储层（memories / memory_evidence）的回归测试。

核心断言不是「能存能取」，而是三件更容易做错的事：
1. 去重发生在**数据库层**（部分唯一索引），并发下也不会出两条 active；
2. 记忆与证据**同一个 commit**，不会留下「记忆在、来源丢了」的半截数据；
3. 隔离靠签名 + WHERE 落地，别人的 id 一律查不到、删不掉。
"""

from __future__ import annotations

import asyncio

import aiosqlite

from edith_backend.internal.memory import (
    STATUS_ACTIVE,
    STATUS_ARCHIVED,
    STATUS_REVOKED,
    STATUS_SUPERSEDED,
    EvidenceInput,
    MemoryConflict,
    MemoryInvalid,
    MemoryStore,
    create_schema,
)


async def _fresh() -> tuple[aiosqlite.Connection, MemoryStore]:
    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await create_schema(db)
    return db, MemoryStore(db)


# ---------------------------------------------------------------- 写入与幂等


def test_add_then_get() -> None:
    """写入后能读回，且 status/confidence/source 与入参一致。"""

    async def go() -> None:
        db, store = await _fresh()
        try:
            memory_id = await store.add(
                "u1",
                scope="user",
                scope_id="",
                content="偏好用 pnpm 管理依赖",
                category="preference",
                source="user_explicit",
                confidence=0.9,
                priority=120,
            )
            assert memory_id
            row = await store.get("u1", memory_id)
            assert row is not None
            assert row["status"] == STATUS_ACTIVE
            assert row["content"] == "偏好用 pnpm 管理依赖"
            assert row["category"] == "preference"
            assert row["source"] == "user_explicit"
            assert row["confidence"] == 0.9
            assert row["priority"] == 120
            assert row["evidence"] == []
        finally:
            await db.close()

    asyncio.run(go())


def test_add_is_idempotent() -> None:
    """同作用域同内容第二次写入返回 None，表内仍只有一条。"""

    async def go() -> None:
        db, store = await _fresh()
        try:
            first = await store.add(
                "u1", scope="workspace", scope_id="w1", content="统一用 uv"
            )
            second = await store.add(
                "u1", scope="workspace", scope_id="w1", content="统一用 uv"
            )
            assert first and second is None
            rows = await store.list("u1", status="all")
            assert len(rows) == 1
        finally:
            await db.close()

    asyncio.run(go())


def test_same_content_different_scope_allowed() -> None:
    """用户级与工作区级是不同作用域，同内容可以各存一条。"""

    async def go() -> None:
        db, store = await _fresh()
        try:
            user_level = await store.add(
                "u1", scope="user", scope_id="", content="回答尽量短"
            )
            workspace_level = await store.add(
                "u1", scope="workspace", scope_id="w1", content="回答尽量短"
            )
            assert user_level and workspace_level
            assert user_level != workspace_level
        finally:
            await db.close()

    asyncio.run(go())


def test_add_with_evidence_is_atomic() -> None:
    """证据不合法时整条写入被拒：不留「记忆在、证据没存」的半截数据。"""

    async def go() -> None:
        db, store = await _fresh()
        try:
            try:
                await store.add(
                    "u1",
                    scope="user",
                    scope_id="",
                    content="使用 Python 3.11",
                    evidence=[EvidenceInput(quote="x" * 501)],
                )
            except MemoryInvalid:
                pass
            else:  # pragma: no cover - 校验失效才会走到这里
                raise AssertionError("expected MemoryInvalid")

            assert await store.list("u1", status="all") == []

            # 合法证据则整体成功，证据可按记忆取回
            memory_id = await store.add(
                "u1",
                scope="user",
                scope_id="",
                content="使用 Python 3.11",
                evidence=[
                    EvidenceInput(quote="我们统一用 Python 3.11", message_id=7),
                    EvidenceInput(quote="别升到 3.12", session_id="s1"),
                ],
            )
            assert memory_id
            evidence = await store.list_evidence("u1", memory_id)
            assert [e["quote"] for e in evidence] == [
                "我们统一用 Python 3.11",
                "别升到 3.12",
            ]
            assert evidence[0]["message_id"] == 7
            assert evidence[1]["session_id"] == "s1"
        finally:
            await db.close()

    asyncio.run(go())


# ---------------------------------------------------------------- 隔离


def test_scope_isolation_between_users() -> None:
    """A 用户查不到 B 用户的记忆（list 为空、get 为 None）。"""

    async def go() -> None:
        db, store = await _fresh()
        try:
            memory_id = await store.add(
                "u1", scope="user", scope_id="", content="只看中文文档"
            )
            assert memory_id
            assert await store.list("u2", status="all") == []
            assert await store.get("u2", memory_id) is None
        finally:
            await db.close()

    asyncio.run(go())


def test_scope_isolation_between_workspaces() -> None:
    """同一 user 下 workspace-a 的记忆不出现在 workspace-b。"""

    async def go() -> None:
        db, store = await _fresh()
        try:
            await store.add(
                "u1", scope="workspace", scope_id="w-a", content="A 项目用 pnpm"
            )
            await store.add(
                "u1", scope="workspace", scope_id="w-b", content="B 项目用 npm"
            )
            in_a = await store.list("u1", scope="workspace", scope_id="w-a")
            assert [row["content"] for row in in_a] == ["A 项目用 pnpm"]
            everything = await store.list("u1", status="all")
            assert len(everything) == 2
        finally:
            await db.close()

    asyncio.run(go())


# ---------------------------------------------------------------- 状态机


def test_supersede_marks_old_and_links_new() -> None:
    """取代后旧行 superseded、superseded_by 指向新行；同内容可重新加回。"""

    async def go() -> None:
        db, store = await _fresh()
        try:
            old = await store.add(
                "u1", scope="user", scope_id="", content="用 npm"
            )
            new = await store.add(
                "u1", scope="user", scope_id="", content="用 pnpm"
            )
            assert old and new
            assert await store.supersede("u1", old, new) is True

            archived = await store.get("u1", old)
            assert archived is not None
            assert archived["status"] == STATUS_SUPERSEDED
            assert archived["superseded_by"] == new
            active = await store.list("u1")
            assert [row["content"] for row in active] == ["用 pnpm"]

            # 已 superseded 的行不再占唯一索引，同内容可以重新加回
            again = await store.add(
                "u1", scope="user", scope_id="", content="用 npm"
            )
            assert again and again != old
        finally:
            await db.close()

    asyncio.run(go())


def test_supersede_rejects_missing_successor() -> None:
    """继任者不存在时拒绝：否则会留下指向空 id 的悬空链接。"""

    async def go() -> None:
        db, store = await _fresh()
        try:
            old = await store.add("u1", scope="user", scope_id="", content="甲")
            assert old
            assert await store.supersede("u1", old, 9999) is False
        finally:
            await db.close()

    asyncio.run(go())


def test_revoke_keeps_row_and_evidence() -> None:
    """撤销只改状态：行与证据都留着，审计才追得回「当时凭什么这么记」。"""

    async def go() -> None:
        db, store = await _fresh()
        try:
            memory_id = await store.add(
                "u1",
                scope="user",
                scope_id="",
                content="提交信息用中文",
                evidence=[EvidenceInput(quote="以后 commit message 写中文")],
            )
            assert memory_id
            assert await store.revoke("u1", memory_id) is True

            row = await store.get("u1", memory_id)
            assert row is not None
            assert row["status"] == STATUS_REVOKED
            assert len(row["evidence"]) == 1
            assert await store.list("u1") == []
        finally:
            await db.close()

    asyncio.run(go())


def test_archive_is_not_active_but_not_revoked() -> None:
    """归档退出注入，但语义上与撤销不同（行仍可被详情页取回）。"""

    async def go() -> None:
        db, store = await _fresh()
        try:
            memory_id = await store.add(
                "u1", scope="user", scope_id="", content="旧的技术选型"
            )
            assert memory_id
            assert await store.archive("u1", memory_id) is True
            row = await store.get("u1", memory_id)
            assert row is not None
            assert row["status"] == STATUS_ARCHIVED
            assert await store.list("u1") == []
        finally:
            await db.close()

    asyncio.run(go())


def test_delete_by_other_user_is_noop() -> None:
    """用别人的 id 调用 revoke / update 一律返回 False，且不改变原行。"""

    async def go() -> None:
        db, store = await _fresh()
        try:
            memory_id = await store.add(
                "u1", scope="user", scope_id="", content="只有我能改"
            )
            assert memory_id
            assert await store.revoke("u2", memory_id) is False
            assert await store.update("u2", memory_id, content="被篡改") is False

            row = await store.get("u1", memory_id)
            assert row is not None
            assert row["status"] == STATUS_ACTIVE
            assert row["content"] == "只有我能改"
        finally:
            await db.close()

    asyncio.run(go())


# ---------------------------------------------------------------- 编辑与查询


def test_update_conflicting_content_raises() -> None:
    """改成与已有 active 相同内容 → MemoryConflict（不静默覆盖）。"""

    async def go() -> None:
        db, store = await _fresh()
        try:
            first = await store.add(
                "u1", scope="user", scope_id="", content="用 pnpm"
            )
            second = await store.add(
                "u1", scope="user", scope_id="", content="用 npm"
            )
            assert first and second
            try:
                await store.update("u1", second, content="用 pnpm")
            except MemoryConflict:
                pass
            else:  # pragma: no cover - 冲突未被拦住才会走到这里
                raise AssertionError("expected MemoryConflict")

            row = await store.get("u1", second)
            assert row is not None and row["content"] == "用 npm"
        finally:
            await db.close()

    asyncio.run(go())


def test_update_rejects_empty_payload() -> None:
    """一个字段都没传是调用方 bug，不该被当成成功。"""

    async def go() -> None:
        db, store = await _fresh()
        try:
            memory_id = await store.add(
                "u1", scope="user", scope_id="", content="有内容"
            )
            assert memory_id
            try:
                await store.update("u1", memory_id)
            except MemoryInvalid:
                pass
            else:  # pragma: no cover - 空更新未被拦住才会走到这里
                raise AssertionError("expected MemoryInvalid")
        finally:
            await db.close()

    asyncio.run(go())


def test_list_filters_and_pagination() -> None:
    """分类 / 状态 / 关键词 / limit / offset 都生效，且 total 不受分页影响。"""

    async def go() -> None:
        db, store = await _fresh()
        try:
            await store.add(
                "u1",
                scope="workspace",
                scope_id="w1",
                content="用 ruff 做 lint",
                category="convention",
            )
            await store.add(
                "u1",
                scope="workspace",
                scope_id="w1",
                content="部署走 GitHub Actions",
                category="decision",
            )
            await store.add(
                "u1",
                scope="user",
                scope_id="",
                content="喜欢简洁的解释",
                category="preference",
            )

            by_category = await store.list("u1", category="convention")
            assert [row["content"] for row in by_category] == ["用 ruff 做 lint"]

            by_scope = await store.list("u1", scope="workspace", scope_id="w1")
            assert len(by_scope) == 2

            by_keyword = await store.list("u1", query="GitHub")
            assert [row["content"] for row in by_keyword] == ["部署走 GitHub Actions"]

            page1 = await store.list("u1", limit=2, offset=0)
            page2 = await store.list("u1", limit=2, offset=2)
            assert len(page1) == 2 and len(page2) == 1
            assert await store.count_filtered("u1") == 3
            assert await store.count_filtered("u1", category="preference") == 1
        finally:
            await db.close()

    asyncio.run(go())


def test_list_keyword_matches_evidence_quote() -> None:
    """关键词也搜证据原文：用户记得的往往是原话，正文是提炼后的句子。"""

    async def go() -> None:
        db, store = await _fresh()
        try:
            await store.add(
                "u1",
                scope="user",
                scope_id="",
                content="数据库用 SQLite",
                evidence=[EvidenceInput(quote="别上 PostgreSQL，桌面端装不动")],
            )
            hits = await store.list("u1", query="PostgreSQL")
            assert [row["content"] for row in hits] == ["数据库用 SQLite"]
        finally:
            await db.close()

    asyncio.run(go())


def test_counts_groups_by_status_scope_category() -> None:
    """分组计数供界面与迁移校验共用，必须与实际行一致。"""

    async def go() -> None:
        db, store = await _fresh()
        try:
            first = await store.add(
                "u1", scope="user", scope_id="", content="甲", category="fact"
            )
            await store.add(
                "u1", scope="workspace", scope_id="w1", content="乙", category="decision"
            )
            assert first
            await store.revoke("u1", first)

            counts = await store.counts("u1")
            assert counts["byStatus"] == {STATUS_ACTIVE: 1, STATUS_REVOKED: 1}
            assert counts["byScope"] == {"user": 1, "workspace": 1}
            assert counts["byCategory"] == {"fact": 1, "decision": 1}
        finally:
            await db.close()

    asyncio.run(go())


def test_concurrent_adds_do_not_cancel_each_other() -> None:
    """全进程共享一个连接：一次去重失败不能回滚掉另一个协程刚写的行。

    这不是理论问题——两个 run 同时结束时，抽取任务就是并发写这张表的。
    早期实现用「裸 INSERT + 捕获 IntegrityError + rollback」，实测会把
    并发任务已插入但未提交的行一起撤销，表现为「日志说成功、库里没有」。
    """

    async def go() -> None:
        db, store = await _fresh()
        try:
            await asyncio.gather(
                store.add("u1", scope="user", scope_id="", content="必须用 uv"),
                store.add("u1", scope="user", scope_id="", content="必须用 ruff"),
                store.add("u1", scope="user", scope_id="", content="必须用 uv"),
            )
            rows = await store.list("u1", status="all")
            assert sorted(row["content"] for row in rows) == ["必须用 ruff", "必须用 uv"]
        finally:
            await db.close()

    asyncio.run(go())
