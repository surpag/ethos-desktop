"""旧 `project_memories.kind='auto'` → `memories` 的数据迁移测试。

迁移是本阶段唯一会动存量数据的动作，所以测试重点不是「搬过去了」，
而是「重跑安全、源表不动、可回滚、孤儿行不搬」这四件事——
任何一条做不到，将来都不敢在用户机器上执行第二次。
"""

from __future__ import annotations

import asyncio

import aiosqlite

from edith_backend.internal.memory import (
    LEGACY_MIGRATION_KEY,
    MemoryStore,
    create_schema as create_memory_schema,
    migrate_legacy_auto,
    rollback_legacy_auto,
    verify_legacy_auto,
)
from edith_backend.internal.workspace.schema import (
    create_schema as create_workspace_schema,
)

USER = "u-legacy"


async def _fresh() -> aiosqlite.Connection:
    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await create_workspace_schema(db)
    await create_memory_schema(db)
    return db


async def _add_workspace(db: aiosqlite.Connection, workspace_id: str, user_id: str = USER) -> None:
    await db.execute(
        "INSERT INTO workspaces (workspace_id, user_id, name) VALUES (?, ?, ?)",
        (workspace_id, user_id, f"ws-{workspace_id}"),
    )


async def _add_legacy(
    db: aiosqlite.Connection, workspace_id: str, content: str, user_id: str = USER
) -> None:
    await db.execute(
        "INSERT INTO project_memories (user_id, workspace_id, kind, content) "
        "VALUES (?, ?, 'auto', ?)",
        (user_id, workspace_id, content),
    )


async def _rows(db: aiosqlite.Connection, sql: str, params: tuple = ()) -> list[tuple]:
    """统一转成 tuple：`sqlite3.Row` 与 tuple 不相等，断言会变得难以阅读。"""
    cursor = await db.execute(sql, params)
    rows = await cursor.fetchall()
    await cursor.close()
    return [tuple(row) for row in rows]


def test_migration_copies_all_legacy_rows() -> None:
    """目标条数 == 源条数，且迁移行带上固定的可信度/优先级。"""

    async def go() -> None:
        db = await _fresh()
        try:
            await _add_workspace(db, "w1")
            await _add_workspace(db, "w2")
            await _add_legacy(db, "w1", "项目使用 FastAPI")
            await _add_legacy(db, "w1", "测试用 pytest")
            await _add_legacy(db, "w2", "前端用 Next.js")
            await db.commit()

            summary = await migrate_legacy_auto(db)
            assert summary["source"] == 3
            assert summary["inserted"] == 3
            assert summary["skipped"] == 0
            assert summary["orphaned"] == 0
            assert summary["verified"] is True

            rows = await _rows(
                db,
                "SELECT scope, scope_id, category, confidence, source, priority "
                "FROM memories WHERE source = 'legacy_auto' ORDER BY id",
            )
            assert [tuple(row) for row in rows] == [
                ("workspace", "w1", "fact", 0.5, "legacy_auto", 80),
                ("workspace", "w1", "fact", 0.5, "legacy_auto", 80),
                ("workspace", "w2", "fact", 0.5, "legacy_auto", 80),
            ]
            # 不伪造来源：迁移行没有任何证据
            assert await _rows(db, "SELECT id FROM memory_evidence") == []
        finally:
            await db.close()

    asyncio.run(go())


def test_migration_is_idempotent() -> None:
    """连跑两次：目标条数不变，登记表只有一行。"""

    async def go() -> None:
        db = await _fresh()
        try:
            await _add_workspace(db, "w1")
            await _add_legacy(db, "w1", "统一用 uv")
            await db.commit()

            first = await migrate_legacy_auto(db)
            second = await migrate_legacy_auto(db)
            assert first == second
            assert await _rows(db, "SELECT COUNT(*) FROM memories") == [(1,)]
            assert await _rows(db, "SELECT COUNT(*) FROM memory_migrations") == [(1,)]
        finally:
            await db.close()

    asyncio.run(go())


def test_migration_skips_rows_conflicting_with_manual_data() -> None:
    """新表已有同内容 active 行时跳过，并把跳过数写进 summary。"""

    async def go() -> None:
        db = await _fresh()
        try:
            await _add_workspace(db, "w1")
            await _add_legacy(db, "w1", "统一用 uv")
            await _add_legacy(db, "w1", "统一用 ruff")
            await db.commit()

            store = MemoryStore(db)
            # 用户先手工加了同一条：迁移不该再插一条重复的 active
            assert await store.add(
                USER, scope="workspace", scope_id="w1", content="统一用 uv"
            )

            summary = await migrate_legacy_auto(db)
            assert summary["source"] == 2
            assert summary["inserted"] == 1
            assert summary["skipped"] == 1
            assert summary["verified"] is True
            assert await _rows(db, "SELECT COUNT(*) FROM memories") == [(2,)]
        finally:
            await db.close()

    asyncio.run(go())


def test_migration_keeps_legacy_table_untouched() -> None:
    """源表一行不改：它是权威副本，回滚与二次核对都依赖它。"""

    async def go() -> None:
        db = await _fresh()
        try:
            await _add_workspace(db, "w1")
            await _add_legacy(db, "w1", "统一用 uv")
            await db.commit()
            before = await _rows(
                db, "SELECT id, user_id, workspace_id, kind, content FROM project_memories"
            )

            await migrate_legacy_auto(db)

            after = await _rows(
                db, "SELECT id, user_id, workspace_id, kind, content FROM project_memories"
            )
            assert [tuple(r) for r in after] == [tuple(r) for r in before]
        finally:
            await db.close()

    asyncio.run(go())


def test_rollback_only_removes_legacy_rows() -> None:
    """回滚只删迁移产生的行；手工数据与源表都不受影响。"""

    async def go() -> None:
        db = await _fresh()
        try:
            await _add_workspace(db, "w1")
            await _add_legacy(db, "w1", "旧记忆")
            await db.commit()

            store = MemoryStore(db)
            assert await store.add(USER, scope="user", scope_id="", content="手工记忆")

            await migrate_legacy_auto(db)
            removed = await rollback_legacy_auto(db)
            assert removed == 1

            remaining = await _rows(db, "SELECT content FROM memories")
            assert [row[0] for row in remaining] == ["手工记忆"]
            assert await _rows(
                db, "SELECT key FROM memory_migrations WHERE key = ?", (LEGACY_MIGRATION_KEY,)
            ) == []
            # 源表仍在，可以重新迁移
            assert await _rows(db, "SELECT COUNT(*) FROM project_memories") == [(1,)]
            summary = await migrate_legacy_auto(db)
            assert summary["inserted"] == 1
        finally:
            await db.close()

    asyncio.run(go())


def test_orphan_legacy_rows_are_not_migrated() -> None:
    """workspace 已不存在的旧记忆不搬：搬过去会得到没人能删的悬空作用域。"""

    async def go() -> None:
        db = await _fresh()
        try:
            await _add_workspace(db, "w1")
            await _add_legacy(db, "w1", "有效记忆")
            # 孤儿：workspace_id 不在 workspaces 表里（工作区已被删除）
            await _add_legacy(db, "gone-workspace", "孤儿记忆")
            await db.commit()

            summary = await migrate_legacy_auto(db)
            assert summary["source"] == 2
            assert summary["eligible"] == 1
            assert summary["inserted"] == 1
            assert summary["orphaned"] == 1

            check = await verify_legacy_auto(db)
            assert check["legacy_source"] == 2
            assert check["migrated"] == 1
            assert check["workspace_orphans"] == 0
        finally:
            await db.close()

    asyncio.run(go())


def test_scope_ids_are_valid_workspaces() -> None:
    """§5.3 第三条校验：迁移行的 scope_id 必须能在 workspaces 里对上号。"""

    async def go() -> None:
        db = await _fresh()
        try:
            await _add_workspace(db, "w1", user_id=USER)
            await _add_workspace(db, "w1-other", user_id="u-other")
            await _add_legacy(db, "w1", "我的记忆")
            # 同 workspace_id 但属于别人：也不能算有效归属
            await _add_legacy(db, "w1-other", "别人的记忆")
            await db.commit()

            summary = await migrate_legacy_auto(db)
            assert summary["inserted"] == 1
            assert summary["orphaned"] == 1
            assert (await verify_legacy_auto(db))["workspace_orphans"] == 0
        finally:
            await db.close()

    asyncio.run(go())
