# 记忆系统 · 阶段 1 实施前设计（建数据基础，不改抽取与注入）

前置文档：`docs/design/memory-system.md`（审计 / 总体设计 / 分期）。

本阶段**只做数据层与 API**。抽取链路（`agentrun/service.py`）、注入策略（`load_injectable`）、
Judge、Embedding 一律不动。

---

# 0. 先核对的既有实现：`constraint_store.py`

核对了 `session/constraint_store.py`（全文）、`session/schema.py`、`workspace/schema.py`、
`workspace/http.py`、`main.py` 的装配顺序。结论如下，**不是直接复制，而是有取有舍**。

## 0.1 可以照搬的三点

| 既有做法 | 照搬到记忆层 | 理由 |
| --- | --- | --- |
| `status ∈ active/superseded/revoked` + `superseded_by` | ✅ 同名字段同语义 | 两套长期信息用同一套词，UI 与审计不用学两遍 |
| 部分唯一索引 `WHERE status = 'active'` | ✅ 同构 | 去重必须在库里：应用层"先查再插"在并发下必漏；且 supersede 后允许重新加回同内容 |
| 注入预算 + `omitted` 上报，绝不静默丢弃 | ✅ 阶段 3 落地，本阶段先把 `priority` 存好 | 预算的意义是保护注意力，截断必须可见 |

## 0.2 不能照搬的三点

| 既有做法 | 为什么不照搬 | 记忆层的做法 |
| --- | --- | --- |
| 单条 `source_message_id` 内联在行上 | 一条记忆通常由多轮对话支撑，且原话可能很长，内联会把主表撑肥、也无法保留多段原文 | 独立 `memory_evidence` 表（1:N），存 `quote` 原文 |
| 无 `category`、无 `confidence` | 约束只有 hard/soft；记忆需要区分事实/偏好/决策，且 Judge 需要置信度 | 增加 `category`、`confidence` |
| 每个方法各 `await commit()` | 记忆写入是"主表 + N 条证据"，逐条 commit 会出现"记忆已存、证据没存"的半截数据 | 多步写入在**同一个 commit 前**完成，异常则显式 `rollback()` |

## 0.3 迁移机制（沿用项目现状，不引入版本号框架）

现有做法：每个模块一个 `schema.py`，`create_schema()` 里
「`CREATE TABLE IF NOT EXISTS` → `_migrate()` 幂等补列 → 建索引 → commit」，
在 `main.py:127-132` 依次调用。

记忆层沿用同一形状，**新增模块后加一行 `await create_memory_schema(db)`**，
并把"数据搬迁"（旧 `kind='auto'` → 新表）放在独立的 `migrate.py`，因为它是**数据**迁移不是**结构**迁移，
需要可重入、可校验、可回滚。

---

# 1. 数据库表、字段、索引、约束

## 1.1 `memories`（主表）

```sql
CREATE TABLE IF NOT EXISTS memories (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       TEXT NOT NULL,
    scope         TEXT NOT NULL,                    -- 'user' | 'workspace'
    scope_id      TEXT NOT NULL DEFAULT '',         -- user 级为空串；workspace 级为 workspace_id
    category      TEXT NOT NULL DEFAULT 'fact',     -- fact|preference|decision|convention|task_state
    content       TEXT NOT NULL,                    -- 提炼后的一句话，写入前 trim，上限 200 字（应用层校验）
    status        TEXT NOT NULL DEFAULT 'active',   -- 阶段1: active|superseded|revoked；阶段2 追加 candidate
    confidence    REAL NOT NULL DEFAULT 1.0,        -- 0..1；手工写入=1.0，legacy_auto=0.5
    source        TEXT NOT NULL DEFAULT 'user_explicit',  -- user_explicit|manual|legacy_auto|agent_inferred
    priority      INTEGER NOT NULL DEFAULT 100,
    superseded_by INTEGER,
    created_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
```

**刻意不加的**：
- 不加 `CHECK (status IN (...))`。阶段 2 要引入 `candidate`，加 CHECK 就得改表；状态合法性放在应用层校验，
  并在 `types.py` 里维护一份 `ALLOWED_STATUS` 常量供 API 与测试共用。
- 不加 `FOREIGN KEY`。项目未开启 `PRAGMA foreign_keys=ON`，声明了也不会生效，反而误导。
  删除语义由 Store 在同一事务里显式处理（见 §3.5）。
- 不加 `workspace_id` 列。`scope_id` 已表达，冗余列迟早与 `scope` 打架。

**索引**

```sql
-- 召回主索引：一次 run 的查询恒定为 (user_id, (scope,scope_id) 集合, status)
CREATE INDEX IF NOT EXISTS memories_scope_index
    ON memories (user_id, scope, scope_id, status);

-- 去重：同作用域下同内容只允许一条 active（对齐 constraints_active_text_index）
CREATE UNIQUE INDEX IF NOT EXISTS memories_active_text_index
    ON memories (user_id, scope, scope_id, content)
    WHERE status = 'active';

-- 管理界面按更新时间倒序分页
CREATE INDEX IF NOT EXISTS memories_updated_index
    ON memories (user_id, scope, scope_id, updated_at DESC);
```

## 1.2 `memory_evidence`（来源证据，1:N）

```sql
CREATE TABLE IF NOT EXISTS memory_evidence (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id  INTEGER NOT NULL,
    user_id    TEXT NOT NULL,          -- 冗余存一份：隔离查询不必 join，且删记忆时可按它校验
    session_id TEXT,
    request_id TEXT,
    message_id INTEGER,                -- chat_messages.id；legacy 迁移为 NULL
    quote      TEXT NOT NULL,          -- 原文片段，禁止改写，上限 500 字
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS memory_evidence_memory_index
    ON memory_evidence (memory_id, id);
-- 反向审计："这句话被记成了哪几条记忆"
CREATE INDEX IF NOT EXISTS memory_evidence_message_index
    ON memory_evidence (user_id, message_id);
```

阶段 1 **不要求抽取链路写证据**（按你的要求），但手工创建记忆时可选附证据；
迁移产生的 legacy 行**没有证据**，`quote` 不存在而不是空串——用"没有 evidence 行"表达"来源缺失"，
避免空串被当成"有来源但内容为空"。

## 1.3 `memory_migrations`（迁移登记，非业务表）

```sql
CREATE TABLE IF NOT EXISTS memory_migrations (
    key        TEXT PRIMARY KEY,       -- 如 'legacy_auto_v1'
    applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    summary    TEXT NOT NULL DEFAULT '' -- JSON：源条数/新增条数/跳过条数/校验结果
);
```

用途：① 让迁移可重入（已应用则跳过）；② 把"搬了多少条"变成可查询事实，而不是日志里的一行。

## 1.4 与旧表的关系（本阶段）

| 表 | 状态 |
| --- | --- |
| `project_memories.kind='user'`（工作区指令） | 不动，继续读写 |
| `project_memories.kind='auto'` | **只读**：新代码不再写入；注入路径本阶段仍读它（不改行为） |
| `memories` | 新写入路径（手工 + 迁移数据） |

---

# 2. 模块边界与文件清单

## 2.1 新增文件

| 文件 | 内容 | 预估 |
| --- | --- | --- |
| `internal/memory/__init__.py` | 导出 `MemoryStore`、`create_schema`、`build_memory_router` | 15 行 |
| `internal/memory/schema.py` | §1 的三张表 + 索引 + `create_schema(db)` | 80 行 |
| `internal/memory/types.py` | Pydantic 请求/响应模型、`ALLOWED_SCOPES/CATEGORIES/STATUS` 常量 | 120 行 |
| `internal/memory/store.py` | `MemoryStore`（§3） | 260 行 |
| `internal/memory/migrate.py` | `migrate_legacy_auto(db, store)` + 校验 + 回滚 SQL 常量 | 90 行 |
| `internal/memory/http.py` | `build_memory_router(store, workspaces)` | 150 行 |
| `tests/test_memory_store.py` | 存储与状态机 | 200 行 |
| `tests/test_memory_migration.py` | 迁移幂等/校验/回滚 | 120 行 |
| `tests/test_memory_api.py` | 路由与隔离 | 160 行 |

## 2.2 修改文件

| 文件 | 改动 |
| --- | --- |
| `main.py` | ① `from .internal.memory import ...`；② `await create_memory_schema(db)`（紧跟 `create_workspace_schema`）；③ `memory_store = MemoryStore(db)`；④ 迁移调用；⑤ `app.include_router(build_memory_router(...))` |
| `internal/workspace/memory_store.py` | 仅在 `add()` 上加注释："新代码不写入 `kind='auto'`，见 `internal/memory`"，**不改逻辑** |

**不改**：`agentrun/service.py`、`agentrun/configuration.py`、`web-v1/**`、任何抽取/注入逻辑。

---

# 3. `MemoryStore` 函数签名、输入输出、事务边界

约定：
- 所有方法首个参数为 `user_id`，**任何读写都必须带**（隔离由签名强制，不靠调用方记得）。
- 写方法内部 `commit`；多步写入共用一次 `commit`，异常时 `rollback`。
- 返回值一律是 `dict` 或 `list[dict]`（与 `workspace/memory_store.py` 一致的轻量风格），不引入 ORM。

```python
class MemoryStore:
    def __init__(self, db: aiosqlite.Connection) -> None: ...

    # ---- 写入 ----

    async def add(
        self,
        user_id: str,
        *,
        scope: str,                       # 'user' | 'workspace'
        scope_id: str,                    # user 级传 ""
        content: str,
        category: str = "fact",
        source: str = "manual",
        confidence: float = 1.0,
        priority: int = 100,
        evidence: list[EvidenceInput] | None = None,   # 可选：一次写入附多条证据
    ) -> int | None:
        """新增一条 active 记忆；同作用域已有同内容 active 时返回 None（幂等）。
        事务：INSERT memories + INSERT memory_evidence* 同一 commit。"""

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
        """编辑内容/分类/优先级。改 content 时重新走唯一索引，
        与已有 active 冲突则抛 MemoryConflict（不静默吞）。"""

    async def supersede(self, user_id: str, old_id: int, new_id: int) -> bool:
        """旧记忆 → superseded，superseded_by = new_id（对齐 constraint_store.supersede）。"""

    async def revoke(self, user_id: str, memory_id: int) -> bool:
        """→ revoked。软删除，保留证据以便审计。"""

    async def archive(self, user_id: str, memory_id: int) -> bool:
        """→ archived（阶段 4 用；本阶段先提供，供手工整理）。"""

    async def add_evidence(
        self, user_id: str, memory_id: int, *,
        quote: str, session_id: str | None = None,
        request_id: str | None = None, message_id: int | None = None,
    ) -> int:
        """追加一条证据。若记忆不属于该 user 则抛 MemoryNotFound。"""

    # ---- 读取 ----

    async def get(self, user_id: str, memory_id: int) -> dict | None:
        """单条（含 evidence 列表），供 UI 详情。"""

    async def list(
        self,
        user_id: str,
        *,
        scope: str | None = None,
        scope_id: str | None = None,
        category: str | None = None,
        status: str = "active",
        query: str | None = None,         # 关键词：content LIKE %q% AND quote LIKE %q%
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict]:
        """管理界面用。status='all' 表示不过滤。排序 updated_at DESC, id DESC。"""

    async def counts(self, user_id: str) -> dict[str, int]:
        """按 status / scope / category 分组计数，供 UI 与迁移校验。"""

    # ---- 迁移与运维 ----

    async def legacy_auto_count(self, user_id: str | None = None) -> int:
        """旧表 kind='auto' 条数（迁移校验用，只读）。"""
```

`EvidenceInput` 是 `types.py` 里的 TypedDict/dataclass：`{quote, session_id?, request_id?, message_id?}`。

**事务边界汇总**

| 方法 | 事务 |
| --- | --- |
| `add` | 1 次 commit（记忆 + 全部证据） |
| `update / supersede / revoke / archive` | 各自 1 次 commit |
| `add_evidence` | 1 次 commit |
| 只读方法 | 无事务 |
| 迁移 | 逐条 `INSERT OR IGNORE` + 最后 1 次 commit；`memory_migrations` 标记同一次 commit |

**已知限制（记录，不在本阶段解决）**：全进程共享一个 `aiosqlite` 连接，一次 `commit` 会提交同一连接上
其它协程尚未提交的语句。现有 `constraint_store` 也是这个模型；本阶段沿用，不引入事务框架。

---

# 4. API 路由、请求、响应

约定沿用 `workspace/http.py`：`/internal/...` 前缀，camelCase 别名，`userId` 作为**必填** query 参数。

| 方法 | 路径 | 请求 | 响应 |
| --- | --- | --- | --- |
| GET | `/internal/memories` | `userId`*, `scope?`, `scopeId?`, `category?`, `status?=active`, `q?`, `limit?=50`, `offset?=0` | `{memories: [...], total: int}` |
| POST | `/internal/memories` | `{userId, scope, scopeId?, category?, content, evidence?: [{quote, messageId?}]}` | `{id, status, created: bool}`（幂等命中返回 `created:false` + 已存在 id） |
| GET | `/internal/memories/{id}` | `userId`* | `{id, scope, scopeId, category, content, status, confidence, source, priority, createdAt, updatedAt, evidence: [...]}` |
| PATCH | `/internal/memories/{id}` | `{userId, content?, category?, priority?}` | 同上（更新后） |
| DELETE | `/internal/memories/{id}` | `userId`* | `{id, status: "revoked"}`（软删除） |
| GET | `/internal/memories/{id}/evidence` | `userId`* | `{evidence: [{id, quote, sessionId, requestId, messageId, createdAt}]}` |
| GET | `/internal/memories/stats` | `userId`* | `{byStatus, byScope, byCategory, legacyAuto: int}` |

**错误语义**

| 情况 | 状态码 | 说明 |
| --- | --- | --- |
| 缺 `userId` | 400 | **实现修正**：`http_utils` 把 `RequestValidationError` 统一折成 400，应用层校验也随之为 400。原来设计的 422 会让前端要处理两套含义相同的码 |
| 记忆不存在 / 不属于该 user | 404 | **不返回 403**，避免泄露"这个 id 存在但不是你的" |
| workspace 级写入但工作区不存在或不属于该 user | 404 | 由 `WorkspaceStore.get` 校验 |
| `scope`/`category`/`status` 非法 | 400 | 应用层白名单校验 |
| `content` 为空或 >200 字 | 400 | |
| 编辑后与已有 active 同内容 | 409 | `MemoryConflict` |

**越权边界**：所有按 id 的操作都以 `WHERE id=? AND user_id=?` 落地，
`workspace` 作用域额外校验工作区归属；不提供跨用户查询接口。

---

# 5. 旧数据迁移：幂等、校验、回滚

## 5.1 步骤（`migrate.py`）

```
migrate_legacy_auto(db, store):
  1. 查 memory_migrations['legacy_auto_v1']；已存在 → 直接返回（幂等，不重复扫表）
  2. SELECT id, user_id, workspace_id, content FROM project_memories WHERE kind='auto'
  3. 逐行 INSERT OR IGNORE INTO memories
       (user_id, scope='workspace', scope_id=workspace_id, category='fact',
        content=content, status='active', source='legacy_auto', confidence=0.5, priority=80)
     —— 不写 evidence（来源缺失就是缺失，不伪造 quote）
  4. 校验：new_count = count(memories WHERE source='legacy_auto')
             期望 = 源条数 - 因 active 唯一索引冲突被跳过的条数
  5. 写 memory_migrations(key='legacy_auto_v1', summary=JSON{源, 新增, 跳过, 校验结果})
  6. 同一次 commit
```

## 5.2 幂等性保证（三重）

1. `memory_migrations` 主键标记：已应用则整段跳过。
2. `INSERT OR IGNORE` + `memories_active_text_index`：重复执行不会产生第二条。
3. **不删除、不修改 `project_memories`**：任何时刻都可以重跑，旧数据始终是权威副本。

## 5.3 校验查询（可直接用于测试断言）

```sql
-- 源
SELECT COUNT(*) FROM project_memories WHERE kind='auto';
-- 目标
SELECT COUNT(*) FROM memories WHERE source='legacy_auto';
-- 归属一致性：不应存在 scope_id 为空或不在 workspaces 表里的行
SELECT COUNT(*) FROM memories m
 WHERE m.source='legacy_auto'
   AND (m.scope_id = '' OR NOT EXISTS (
         SELECT 1 FROM workspaces w
          WHERE w.workspace_id = m.scope_id AND w.user_id = m.user_id));
```

## 5.4 回滚

```sql
-- 只删迁移产生的行，手工/新数据不受影响
DELETE FROM memories WHERE source = 'legacy_auto';
DELETE FROM memory_migrations WHERE key = 'legacy_auto_v1';
```

可作为 `python -m edith_backend.internal.memory.migrate --rollback` 的运维入口（阶段 1 只提供 SQL 常量 + 函数，不做 CLI）。

## 5.5 读取切换时机

本阶段**不切换**：注入仍走 `load_injectable`（读旧表）。
切换发生在阶段 3（召回改造），前置条件是 §5.3 的三条校验全部为 0 差异。

---

# 6. 测试清单与预期结果

| 文件 | 用例 | 预期 |
| --- | --- | --- |
| `test_memory_store.py` | `test_add_then_get` | 返回 id，`status=active`，`confidence/source` 与入参一致 |
| | `test_add_is_idempotent` | 同作用域同内容第二次返回 `None`，表内仍 1 条 |
| | `test_same_content_different_scope_allowed` | 用户级与工作区级可各存一条 |
| | `test_add_with_evidence_is_atomic` | 证据写入失败时记忆不存在（构造超长 quote 触发校验） |
| | `test_scope_isolation_between_users` | A 用户查不到 B 用户的记忆（`list`/`get` 都为空/None） |
| | `test_scope_isolation_between_workspaces` | 同一 user 下 workspace-a 的记忆不出现在 workspace-b |
| | `test_supersede_marks_old_and_links_new` | 旧行 `status=superseded`、`superseded_by=new_id` |
| | `test_revoke_keeps_row_and_evidence` | `status=revoked`，证据仍在 |
| | `test_delete_by_other_user_is_noop` | 用别人 id 调用 `revoke` 返回 False |
| | `test_list_filters_and_pagination` | category/status/关键词/limit/offset 生效，`total` 正确 |
| `test_memory_migration.py` | `test_migration_copies_all_legacy_rows` | 目标条数 == 源条数（无重复时） |
| | `test_migration_is_idempotent` | 连跑两次，目标条数不变，`memory_migrations` 只有一行 |
| | `test_migration_skips_duplicate_content` | 源有重复内容时，跳过数与 summary 记录一致 |
| | `test_migration_keeps_legacy_table_untouched` | 迁移后 `project_memories` 行数与内容不变 |
| | `test_rollback_only_removes_legacy_rows` | 回滚后新表只剩手工数据 |
| | `test_scope_ids_are_valid_workspaces` | §5.3 第 3 条查询结果为 0 |
| `test_memory_api.py` | `test_list_requires_user_id` | 缺 `userId` → 422 |
| | `test_create_returns_camel_case` | 响应键为 `scopeId`/`createdAt` 等 |
| | `test_get_other_user_memory_is_404` | 别人的 id → 404（不是 403） |
| | `test_workspace_scope_requires_owned_workspace` | 不存在/不属于该 user 的 workspace → 404 |
| | `test_patch_conflicting_content_is_409` | 改成与已有 active 相同内容 → 409 |
| | `test_delete_is_soft` | 返回 `status=revoked`，`GET` 仍能取到该行 |
| | `test_stats_matches_counts` | 按状态/作用域/分类的计数与 `counts()` 一致 |

**回归要求**：`tests/test_stage9.py`（工作区指令 + 旧 `kind='auto'` 接口）必须全绿—
本阶段不触碰旧接口，它仍应保持原行为。

---

# 7. 完成定义（Definition of Done）

- [x] 三张表 + 三个索引建好，旧库启动即可自愈（幂等）
- [x] `MemoryStore` 全部方法有测试，隔离与状态机覆盖
- [x] 迁移可重入、可校验、可回滚，`test_stage9.py` 无回归
- [x] API 全部 camelCase、`userId` 必填、越权一律 404
- [x] 抽取链路与注入策略**零改动**（`agentrun/` 无变化）
- [x] 前端零改动

---

# 8. 实施记录（2026-11-28）

## 8.1 落地文件

| 文件 | 内容 |
| --- | --- |
| `internal/memory/schema.py` | 三张表 + 五个索引 + `create_schema` |
| `internal/memory/types.py` | 常量 / 异常 / `EvidenceInput` / Pydantic 契约 |
| `internal/memory/store.py` | `MemoryStore`（含 `find_active_id`、`count_filtered` 两个设计外补充） |
| `internal/memory/migrate.py` | `migrate_legacy_auto` / `rollback_legacy_auto` / `verify_legacy_auto` |
| `internal/memory/http.py` | 7 条路由 |
| `internal/memory/__init__.py` | 模块导出 |
| `tests/test_memory_store.py` | 14 例 |
| `tests/test_memory_migration.py` | 7 例 |
| `tests/test_memory_api.py` | 13 例 |

`main.py` 改动：导入、`create_memory_schema`（排在 workspace 之后）、`MemoryStore` 实例 +
启动时迁移（失败只告警不阻塞）、挂载路由。`workspace/memory_store.py` 仅加注释。

## 8.2 与设计的四处偏差（都是实现时发现的必要修正）

1. **422 → 400**。项目 `http_utils` 已把 `RequestValidationError` 折成 400，应用层校验若用 422，
   前端要为同一个含义判断两种码。统一 400。
2. **`archive()` 引入 `archived` 状态**。设计里 §1 的 status 注释只列了三个，但 §3 又要求
   `archive` 方法——补进 `ALLOWED_STATUS`，语义上区分「记错了作废」与「曾经有效，暂不注入」。
3. **迁移过滤孤儿行**。`project_memories` 里可能存在 `workspace_id` 指向已删除工作区的行；
   直接搬会得到 scope 悬空、召回不到也删不掉的记忆。改为只搬「工作区存在且属于同一 user」的行，
   跳过数记入 `summary.orphaned`，使 §5.3 第三条校验天然为 0。
4. **`_filters` 是同步函数**。它只拼 SQL 字符串、不碰 IO；写成 async 会被误当协程 await，
   第一版就是这么错的（`RuntimeError: cannot unpack non-iterable coroutine`）。

## 8.3 测试结果

```
tests/test_memory_store.py      14 passed
tests/test_memory_migration.py   7 passed
tests/test_memory_api.py        13 passed
全量 tests/                    918 passed, 1 skipped
```

## 8.4 遗留：注入路径未切换

`WorkspaceMemoryStore.load_injectable` 仍读 `project_memories`，行为与阶段 1 之前完全一致。
切换在阶段 3，前置条件是 `verify_legacy_auto()` 的 `workspace_orphans == 0` 且两侧条数对得上。
