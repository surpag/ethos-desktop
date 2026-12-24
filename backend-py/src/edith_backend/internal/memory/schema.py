"""记忆层的表结构：memories（主表）+ memory_evidence（来源）+ memory_migrations（迁移登记）。

形状刻意与 `session/schema.py`、`workspace/schema.py` 一致：
「CREATE TABLE IF NOT EXISTS → _migrate() 幂等补列 → 建索引 → commit」，
由 `main.py` 的 lifespan 依次调用。不引入版本号框架。

几条刻意的取舍（详见 docs/design/memory-stage1-spec.md §1）：

1. **不加 `CHECK (status IN ...)`**。阶段 2 引入 `candidate` 时验证了这个取舍：
   只改 `types.ALLOWED_STATUS` 一行就够，表结构零改动。若当初加了 CHECK，
   这次就得重建表并搬迁数据。状态合法性放在应用层，供 API 与测试共用一份常量。
2. **不加 `FOREIGN KEY`**。项目未开启 `PRAGMA foreign_keys=ON`，声明了不会生效，
   反而让人以为删记忆会自动带走证据——实际删除语义由 `MemoryStore` 显式处理。
3. **不加 `workspace_id` 列**。`(scope, scope_id)` 已经表达了作用域，
   再冗余一列迟早会与 scope 打架。
4. **部分唯一索引 `WHERE status = ...`**。去重必须在库里：应用层「先查再插」
   在并发下必然漏；而只约束 active 行，使得 supersede / revoke 之后可以把同内容
   重新加回来（与 `constraints_active_text_index` 同构）。阶段 2 为 `candidate`
   加了第二个同构索引——一个部分索引只能有一个条件，两类行必须分开管。
"""

from __future__ import annotations

import aiosqlite

_STATEMENTS = [
    """CREATE TABLE IF NOT EXISTS memories (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       TEXT NOT NULL,
    scope         TEXT NOT NULL,                    -- 'user' | 'workspace'
    scope_id      TEXT NOT NULL DEFAULT '',         -- user 级为空串；workspace 级为 workspace_id
    category      TEXT NOT NULL DEFAULT 'fact',     -- fact|preference|decision|convention|task_state
    content       TEXT NOT NULL,                    -- 提炼后的一句话（应用层 trim 且限长）
    status        TEXT NOT NULL DEFAULT 'active',   -- active|superseded|revoked|archived
    confidence    REAL NOT NULL DEFAULT 1.0,        -- 0..1；手工写入=1.0，legacy_auto=0.5
    source        TEXT NOT NULL DEFAULT 'user_explicit',
    priority      INTEGER NOT NULL DEFAULT 100,     -- 注入超预算时按此截断（阶段 3 使用）
    superseded_by INTEGER,                          -- 继任者 id；仅 superseded 行有值
    created_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    -- 阶段 4：待确认行拟取代的旧记忆。放在末尾，与 ALTER TABLE 的追加顺序一致。
    contradicts_id INTEGER
)""",
    # 证据 1:N：一条记忆通常由多轮对话支撑，且原话可能很长。
    # 内联成主表上的单个 source_message_id（constraint_store 的做法）会把主表撑肥，
    # 也无法保留多段原文——而「原文不改写」正是这类数据唯一的价值。
    """CREATE TABLE IF NOT EXISTS memory_evidence (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id  INTEGER NOT NULL,
    user_id    TEXT NOT NULL,          -- 冗余一份：隔离查询不必 join，删除时也能按它校验
    session_id TEXT,
    request_id TEXT,
    message_id INTEGER,                -- chat_messages.id；legacy 迁移产生的行为 NULL
    quote      TEXT NOT NULL,          -- 原文片段，禁止改写
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)""",
    # 迁移登记（非业务表）。用途有两个：
    #   ① 让数据搬迁可重入——已应用就整段跳过，不必每次启动重扫源表；
    #   ② 把「搬了多少条、跳过多少条」变成可查询事实，而不是日志里的一行。
    """CREATE TABLE IF NOT EXISTS memory_migrations (
    key        TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    summary    TEXT NOT NULL DEFAULT ''
)""",
    # 抽取登记（阶段 2）。一张表同时承担三件事，所以字段才会这么杂：
    #   ① 幂等闸：request_id 主键 → 同一个 run 只抽一次（重连/重放/双进程都挡住）；
    #   ② 丢失检测：进程退出时 running 残留会在下次启动被标成 interrupted，
    #      不标记就等于「任务静默消失」，而这在日志里看不出来；
    #   ③ 可观测：候选数/通过数/失败原因/耗时可查，不必去翻 trace。
    """CREATE TABLE IF NOT EXISTS memory_extractions (
    request_id   TEXT PRIMARY KEY,
    user_id      TEXT NOT NULL,
    session_id   TEXT NOT NULL,
    workspace_id TEXT NOT NULL DEFAULT '',   -- 空串 = 无工作区（用户级抽取）
    status       TEXT NOT NULL DEFAULT 'pending',
                 -- pending|running|done|skipped|failed|interrupted
    candidates   INTEGER NOT NULL DEFAULT 0, -- 规则层产出的候选数
    judged       INTEGER NOT NULL DEFAULT 0, -- 交给 Judge 的条数
    accepted     INTEGER NOT NULL DEFAULT 0, -- 落库为 active
    pending_conf INTEGER NOT NULL DEFAULT 0, -- 落库为 candidate
    rejected     INTEGER NOT NULL DEFAULT 0, -- Judge 判为不值得/重复
    error        TEXT NOT NULL DEFAULT '',
    metrics      TEXT NOT NULL DEFAULT '',   -- JSON：窗口/耗时/tokens/阈值
    started_at   TEXT,
    finished_at  TEXT
)""",
]

_INDEXES = [
    # 召回主索引：一次 run 的查询恒定为 (user_id, 作用域集合, status)
    """CREATE INDEX IF NOT EXISTS memories_scope_index
        ON memories (user_id, scope, scope_id, status)""",
    # 去重：同一作用域下同内容只允许一条 active
    """CREATE UNIQUE INDEX IF NOT EXISTS memories_active_text_index
        ON memories (user_id, scope, scope_id, content)
        WHERE status = 'active'""",
    # 候选同理，但必须是**另一个**索引：SQLite 的部分索引条件各不相同，
    # 一个索引无法同时覆盖 active 与 candidate。没有它，同一句偏好被反复抽取
    # 会堆出一排内容相同的待确认卡片——用户看到的第一反应是「这系统在乱记」。
    """CREATE UNIQUE INDEX IF NOT EXISTS memories_candidate_text_index
        ON memories (user_id, scope, scope_id, content)
        WHERE status = 'candidate'""",
    # 管理界面按更新时间倒序分页
    """CREATE INDEX IF NOT EXISTS memories_updated_index
        ON memories (user_id, scope, scope_id, updated_at DESC)""",
    """CREATE INDEX IF NOT EXISTS memory_evidence_memory_index
        ON memory_evidence (memory_id, id)""",
    # 反向审计：「这句话被记成了哪几条记忆」
    """CREATE INDEX IF NOT EXISTS memory_evidence_message_index
        ON memory_evidence (user_id, message_id)""",
    # 抽取登记按用户倒序翻：排查「这个用户的记忆为什么没涨」时的入口
    """CREATE INDEX IF NOT EXISTS memory_extractions_user_index
        ON memory_extractions (user_id, started_at DESC)""",
]


async def create_schema(db: aiosqlite.Connection) -> None:
    """创建记忆层所有表（先建表，再迁移补列，最后建索引）。"""
    for statement in _STATEMENTS:
        await db.execute(statement)
    await _migrate(db)
    for statement in _INDEXES:
        await db.execute(statement)
    await db.commit()


async def _migrate(db: aiosqlite.Connection) -> None:
    """幂等补列入口（与 `session/schema.py` / `workspace/schema.py` 同形状）。

    阶段 4 给 `memories` 加了 `contradicts_id`：一条**待确认**的矛盾记忆要记住
    「我打算取代谁」。不存这个指针的话，`action=contradicts` 的信息会在落库那一刻
    丢掉——用户之后点「确认」，就只剩一条与旧记忆并存的新记忆，而旧的那条还在
    继续被注入。两句话互相矛盾，模型只能看运气。
    """
    columns = {row[1] for row in await (await db.execute("PRAGMA table_info(memories)")).fetchall()}
    if "contradicts_id" not in columns:
        await db.execute("ALTER TABLE memories ADD COLUMN contradicts_id INTEGER")
