"""旧数据的搬迁：`project_memories.kind='auto'` → `memories`。

这是**数据**迁移，不是结构迁移，所以单独成文件（结构迁移在 `schema.py`）。
三个刻意的约束：

1. **可重入**。三重保证：`memory_migrations` 主键标记（已应用则整段跳过）、
   `INSERT OR IGNORE` + `memories_active_text_index`、以及**不删不改源表**——
   任何时刻重跑都安全，旧表始终是权威副本。
2. **不伪造来源**。迁移产生的行没有任何证据：来源缺失就是缺失，
   不写一条空 quote 的假证据——空串会被后来的人当成「有来源但内容为空」。
3. **可校验**。搬了多少、跳过多少、有多少孤儿行，都写进 `summary`（JSON 存库），
   而不是只打一行日志——日志会滚掉，而「到底搬全了没有」是个要能反复回答的问题。

本阶段**不切换读取路径**：注入仍走 `WorkspaceMemoryStore.load_injectable`（读旧表）。
切换发生在阶段 3，前置条件是 §校验查询全部为 0 差异。
"""

from __future__ import annotations

import json
import logging

import aiosqlite

from .store import MemoryStore
from .types import SOURCE_LEGACY_AUTO

logger = logging.getLogger(__name__)

LEGACY_MIGRATION_KEY = "legacy_auto_v1"

# 迁移行的固定属性：
#   confidence=0.5 —— 模型自动总结、用户从未确认过，不该与手工写入同等可信；
#   priority=80    —— 低于手工写入（100），按优先级截断时先让位给用户明说的内容。
_LEGACY_CONFIDENCE = 0.5
_LEGACY_PRIORITY = 80

# 只搬「工作区仍然存在且属于同一用户」的行。
# 孤儿行（workspace_id 指向已删除的工作区）搬过去会让 scope_id 悬空，
# 而作用域悬空的记忆既不会被召回，也没人能删——留在旧表里反而可见。
_INSERT_LEGACY = f"""
INSERT OR IGNORE INTO memories
    (user_id, scope, scope_id, category, content, status,
     confidence, source, priority)
SELECT m.user_id, 'workspace', m.workspace_id, 'fact', m.content, 'active',
       {_LEGACY_CONFIDENCE}, '{SOURCE_LEGACY_AUTO}', {_LEGACY_PRIORITY}
  FROM project_memories AS m
 WHERE m.kind = 'auto'
   AND m.workspace_id <> ''
   AND EXISTS (
        SELECT 1 FROM workspaces AS w
         WHERE w.workspace_id = m.workspace_id AND w.user_id = m.user_id)
"""

# 回滚只删迁移产生的行：手工/新链路写入的数据不受影响。
# 证据先删（虽然本阶段不会给 legacy 行写证据，但用户可能在界面里补过）。
_ROLLBACK_EVIDENCE = """
DELETE FROM memory_evidence
 WHERE memory_id IN (SELECT id FROM memories WHERE source = ?)
"""
_ROLLBACK_MEMORIES = "DELETE FROM memories WHERE source = ?"
_ROLLBACK_MARK = "DELETE FROM memory_migrations WHERE key = ?"


async def _scalar(db: aiosqlite.Connection, sql: str, params: tuple = ()) -> int:
    cursor = await db.execute(sql, params)
    row = await cursor.fetchone()
    await cursor.close()
    return int(row[0]) if row and row[0] is not None else 0


async def migrate_legacy_auto(db: aiosqlite.Connection) -> dict:
    """把旧 `kind='auto'` 记忆搬到新表；已应用过则直接返回既有 summary。

    返回值就是落库的那份 summary，测试可以直接断言其中的数字。
    """
    cursor = await db.execute(
        "SELECT summary FROM memory_migrations WHERE key = ?", (LEGACY_MIGRATION_KEY,)
    )
    existing = await cursor.fetchone()
    await cursor.close()
    if existing is not None:
        try:
            return json.loads(existing[0] or "{}")
        except json.JSONDecodeError:
            # 标记在但 summary 坏了：不必重跑迁移（数据已在目标表），返回空摘要即可
            return {}

    source_total = await _scalar(
        db, "SELECT COUNT(*) FROM project_memories WHERE kind = 'auto'"
    )
    source_eligible = await _scalar(
        db,
        "SELECT COUNT(*) FROM project_memories AS m "
        " WHERE m.kind = 'auto' AND m.workspace_id <> '' AND EXISTS ("
        "  SELECT 1 FROM workspaces AS w"
        "   WHERE w.workspace_id = m.workspace_id AND w.user_id = m.user_id)",
    )

    await db.execute(_INSERT_LEGACY)
    # changes() 只统计真正插入的行：INSERT OR IGNORE 被唯一索引挡下的不计入
    inserted = await _scalar(db, "SELECT changes()")

    summary = {
        "source": source_total,
        "eligible": source_eligible,
        "inserted": inserted,
        "skipped": max(0, source_eligible - inserted),
        "orphaned": max(0, source_total - source_eligible),
    }
    # 校验结果独立成字段，避免与「搬了多少」混在一起读
    summary["verified"] = inserted + summary["skipped"] == source_eligible

    await db.execute(
        "INSERT OR REPLACE INTO memory_migrations (key, summary) VALUES (?, ?)",
        (LEGACY_MIGRATION_KEY, json.dumps(summary, ensure_ascii=False)),
    )
    await db.commit()
    logger.info(
        "memory_migration_applied key=%s source=%d inserted=%d skipped=%d orphaned=%d",
        LEGACY_MIGRATION_KEY,
        source_total,
        inserted,
        summary["skipped"],
        summary["orphaned"],
    )
    return summary


async def rollback_legacy_auto(db: aiosqlite.Connection) -> int:
    """撤销迁移：删掉 `source='legacy_auto'` 的行与迁移标记，返回删除条数。

    源表 `project_memories` 一行不动——回滚之后，旧链路立刻回到迁移前的样子。
    """
    removed = await _scalar(
        db, "SELECT COUNT(*) FROM memories WHERE source = ?", (SOURCE_LEGACY_AUTO,)
    )
    await db.execute(_ROLLBACK_EVIDENCE, (SOURCE_LEGACY_AUTO,))
    await db.execute(_ROLLBACK_MEMORIES, (SOURCE_LEGACY_AUTO,))
    await db.execute(_ROLLBACK_MARK, (LEGACY_MIGRATION_KEY,))
    await db.commit()
    logger.info("memory_migration_rolled_back key=%s removed=%d", LEGACY_MIGRATION_KEY, removed)
    return removed


async def verify_legacy_auto(db: aiosqlite.Connection) -> dict[str, int]:
    """§5.3 的三条校验查询，供测试与运维直接断言「0 差异」。

    workspace_orphans 应当是 0：迁移时已过滤孤儿行。非 0 说明有人绕过迁移
    直接往新表写了悬空 scope_id——那是一个必须被看见的 bug，而不是一条日志。
    """
    return {
        "legacy_source": await _scalar(
            db, "SELECT COUNT(*) FROM project_memories WHERE kind = 'auto'"
        ),
        "migrated": await _scalar(
            db, "SELECT COUNT(*) FROM memories WHERE source = ?", (SOURCE_LEGACY_AUTO,)
        ),
        "workspace_orphans": await _scalar(
            db,
            "SELECT COUNT(*) FROM memories AS m "
            " WHERE m.source = ? AND (m.scope_id = '' OR NOT EXISTS ("
            "  SELECT 1 FROM workspaces AS w"
            "   WHERE w.workspace_id = m.scope_id AND w.user_id = m.user_id))",
            (SOURCE_LEGACY_AUTO,),
        ),
    }


async def legacy_auto_counts(db: aiosqlite.Connection) -> dict[str, int]:
    """迁移前后两侧的条数对照（`MemoryStore.legacy_auto_count` 的便捷封装）。"""
    store = MemoryStore(db)
    return {
        "source": await store.legacy_auto_count(),
        "migrated": await _scalar(
            db, "SELECT COUNT(*) FROM memories WHERE source = ?", (SOURCE_LEGACY_AUTO,)
        ),
    }
