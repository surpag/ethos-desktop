"""用户配置模块的表结构。

对应 Go 版 internal/userconfig/schema.go。
workspaces / project_memories 已迁到 workspace 模块（internal/workspace/schema.py）。
"""

from __future__ import annotations

import aiosqlite

_STATEMENTS = [
    """CREATE TABLE IF NOT EXISTS users (
        user_id TEXT PRIMARY KEY,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE TABLE IF NOT EXISTS user_agents (
        user_id TEXT PRIMARY KEY,
        personality TEXT NOT NULL DEFAULT '',
        default_model_id TEXT NOT NULL DEFAULT '',
        timezone TEXT NOT NULL DEFAULT '',
        git_author_name TEXT NOT NULL DEFAULT '',
        git_author_email TEXT NOT NULL DEFAULT '',
        permission_level TEXT NOT NULL DEFAULT 'full',
        memory_mode TEXT NOT NULL DEFAULT 'auto',
        memory_budget_chars INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS user_providers (
        user_id TEXT NOT NULL,
        provider_id TEXT NOT NULL,
        api_key TEXT NOT NULL,
        PRIMARY KEY (user_id, provider_id)
    )""",
    """CREATE TABLE IF NOT EXISTS user_mcp_servers (
        server_id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        name TEXT NOT NULL,
        url TEXT NOT NULL,
        transport TEXT NOT NULL,
        enabled INTEGER NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE TABLE IF NOT EXISTS user_mcp_headers (
        server_id TEXT NOT NULL,
        header_name TEXT NOT NULL,
        header_value TEXT NOT NULL,
        PRIMARY KEY (server_id, header_name)
    )""",
    """CREATE TABLE IF NOT EXISTS user_git_credentials (
        user_id TEXT NOT NULL,
        provider TEXT NOT NULL,
        token TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (user_id, provider)
    )""",
]


async def create_schema(db: aiosqlite.Connection) -> None:
    """创建本模块拥有的所有表，并补齐历史库缺失的列。"""
    for statement in _STATEMENTS:
        await db.execute(statement)
    await _migrate(db)
    await db.commit()


async def _migrate(db: aiosqlite.Connection) -> None:
    """旧库缺少 git 身份列时 ALTER TABLE 补齐（幂等，对齐 session/schema.py 的做法）。"""
    cursor = await db.execute("PRAGMA table_info(user_agents)")
    columns = {row[1] for row in await cursor.fetchall()}
    await cursor.close()
    if "git_author_name" not in columns:
        await db.execute(
            "ALTER TABLE user_agents ADD COLUMN git_author_name TEXT NOT NULL DEFAULT ''"
        )
    if "git_author_email" not in columns:
        await db.execute(
            "ALTER TABLE user_agents ADD COLUMN git_author_email TEXT NOT NULL DEFAULT ''"
        )
    if "permission_level" not in columns:
        # 老库补列：默认 'full' = 补列之前的行为。默认值必须是「不变」，
        # 否则一次升级会把所有人的写入静默关掉（也把他们的定时任务一起降权）。
        await db.execute(
            "ALTER TABLE user_agents ADD COLUMN permission_level TEXT NOT NULL DEFAULT 'full'"
        )
    if "memory_mode" not in columns:
        # 同上：补列之前的行为是「自动抽取 + 自动注入」，所以默认 'auto'。
        # 若默认成 'manual' 或 'off'，升级当天所有人的记忆功能会静默消失。
        await db.execute(
            "ALTER TABLE user_agents ADD COLUMN memory_mode TEXT NOT NULL DEFAULT 'auto'"
        )
    if "memory_budget_chars" not in columns:
        # 0 = 未配置，用内置默认（2400 字符）。存 0 而不是写死 2400，
        # 是为了让「默认值将来调整」只改一处代码，不用改所有用户的行。
        await db.execute(
            "ALTER TABLE user_agents ADD COLUMN memory_budget_chars INTEGER NOT NULL DEFAULT 0"
        )

    # `user_channel_bindings`（外部渠道账号 → 用户）随渠道绑定功能一起删除。
    # 这里显式 DROP 而不是「留着不管」：表里的数据没有第二个消费者，留着只会让
    # 后来的人以为「外部渠道是支持过的、只是没接线」，从而去修一个不存在的功能。
    await db.execute("DROP TABLE IF EXISTS user_channel_bindings")
