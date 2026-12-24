# 记忆系统：现状审计 / 设计 / 分阶段改造

范围：仅 ETHOS 自身（Coding Agent）的记忆能力。Person-Copilot 接入不在本阶段。

本文件基于 `feat/desktop-browser-view` 本地工作区（含未提交改动）实测核验，
核验时间 2026-11-28。**本次不改任何业务代码**，只确定数据模型与改造边界。

---

# 一、现状审计报告

## 1.1 已有能力（实测）

| 能力 | 实现位置 | 状态 |
| --- | --- | --- |
| 工作区指令（整段覆盖，等价 AGENTS.md） | `workspace/memory_store.py:32-55`、`workspace/http.py:351-387` | ✅ 完整，有 UI |
| 工作区自动记忆 CRUD（`kind='auto'`） | `memory_store.py:59-96`、`workspace/http.py:389-427` | ✅ 后端完整 |
| 自动记忆注入 Prompt | `agentrun/configuration.py:173-180`（步骤 `workspace.memory`） | ✅ 生效 |
| **自动提取候选记忆** | `agentrun/service.py:964-1089`（步骤 `MEMORY/extract_workspace_memories`） | ✅ **已实现**（见 1.2 修正） |
| 记忆用户/工作区隔离 | `project_memories` 表 `(user_id, workspace_id)` | ✅ |
| 抽取用量计入账本 | `service.py:1018-1027`（`usage.add_auxiliary` + `usage.updated`） | ✅ |
| 会话摘要压缩 | `execution.py`（`MIN_SUMMARY_TURNS`、`session_summaries`） | ✅ |
| 断点/计划（会话内进展） | `run_checkpoints`、`run_plans` | ✅ |

## 1.2 需要修正的一条：自动提取**已经存在**

> 原判断「自动提取候选记忆：当前执行链路未发现」不成立。

`service.py:816-821` 在 run 的 `finally` 里 `await self._extract_memories_on_finish(...)`：

```
run 结束(reason in completed/canceled) 且 有 workspace_id
  → 取最近 20 条 user/assistant 消息
  → 一次模型调用，要求输出 JSON 数组
  → _parse_memory_json 兜底解析
  → 逐条截断到 50 字 → memories.add(kind='auto')（UNIQUE 幂等）
  → 用量补记 + 推 usage.updated
```

所以问题不是「没有抽取」，而是**抽取没有质量门、没有证据、且阻塞收尾**。

## 1.3 真实缺口（按严重度）

| # | 缺口 | 证据 |
| --- | --- | --- |
| G1 | **抽取是同步阻塞的**：`await` 在 `events.close()` 之前，用户看到回复后仍要等这次模型调用；而队列/会话锁在此之前已释放 | `service.py:816-821` |
| G2 | **无 Judge**：模型说什么就存什么，只有「长度 ≤50 字」和「UNIQUE 去重」两道闸 | `service.py:1069-1084` |
| G3 | **无证据**：只存一句 `content`，表里没有来源会话/消息/原话，事后无法回答「凭什么记这条」 | `project_memories` 只有 `content` |
| G4 | **无状态与生命周期**：没有 candidate/active/superseded/rejected，写入即长期生效 | 同上，无 `status` 列 |
| G5 | **无相关性检索**：`load_injectable` 取 `ORDER BY id` 前 200 条，与当前任务无关 | `memory_store.py:98-113`、`INJECT_LIMIT=200` |
| G6 | **无用户级记忆**：只有 `constraints.scope='user'`（那是"必须遵守的边界"，不是背景知识） | 全库无 user 级记忆表 |
| G7 | **无记忆管理界面**：`web-v1/app/api` 下没有 `memories` 路由，前端无任何记忆页面 | 只有删除工作区时的一句文案提到"自动记忆" |
| G8 | **截断不透明**：超过 200 条只打日志，不告诉模型/用户被省略了多少 | `memory_store.py:107-112` |
| G9 | **只对有工作区的 run 抽取**：普通对话（无 workspace）永远不产生记忆 | `service.py:983-984` |
| G10 | **无冲突处理**：新事实与旧事实并存，靠注入顺序碰运气 | 无 supersede 逻辑 |

## 1.4 可以复用的既有范式（强烈建议沿用）

`session/constraint_store.py` 已经把「长期信息」该有的形状做对了，记忆系统应当对齐它，而不是另发明一套：

| 约束层已解决 | 记忆层应照搬 |
| --- | --- |
| 原文存储、禁止改写（改写即失效） | Evidence 里存 `quote` 原文 |
| `status ∈ active/superseded/revoked` + `superseded_by` | 记忆生命周期用同一套词 |
| `source` + `source_message_id` 溯源 | Evidence 表 |
| 注入预算按 `priority` 截断，并把 `omitted` 上报 trace | 召回同样上报 `injected/omitted` |
| 部分唯一索引保证 active 不重复 | 去重下沉到索引 |

## 1.5 数据现状

```sql
project_memories(
  id, user_id, workspace_id, kind('user'|'auto'), content,
  created_at, updated_at,
  UNIQUE(user_id, workspace_id, kind, content)
)
```

- 无 `status / category / confidence / source / priority`
- 无独立证据表
- 迁移方式：各模块 `schema.py` 的 `CREATE TABLE IF NOT EXISTS` + 幂等 `_migrate()`（无版本号框架），见 `workspace/schema.py:50-109`

## 1.6 测试现状

| 区域 | 覆盖 |
| --- | --- |
| 工作区指令 / 自动记忆 HTTP | `tests/test_stage9.py`（含幂等、删除、级联） |
| 约束层 | `tests/test_constraints.py`（抽取规则、去重、预算） |
| **记忆抽取逻辑** | ❌ 无 |
| **记忆召回/注入** | ❌ 无（仅间接覆盖 `chars`） |
| **记忆冲突/生命周期** | ❌ 无 |

---

# 二、记忆系统设计

## 2.1 三层边界

| 层 | 作用域 | 存什么 | 存哪里 |
| --- | --- | --- | --- |
| User Memory | 跨工作区 | 技术偏好、沟通习惯、长期开发偏好 | 新表 `memories(scope='user')` |
| Workspace Memory | 单工作区 | 项目背景、技术栈、架构约定、开发规范、技术决策 | 新表 `memories(scope='workspace')` |
| Session Context | 单会话 | 任务进展、已完成步骤、结论、待办 | **不新建表**，复用 `session_summaries` + `run_plans` + `run_checkpoints`，只新增读取入口 |

**边界规则**：与"必须遵守的边界"（硬性禁止/必须）重合的内容，仍归 `constraints`，记忆不重复收。
判据：`constraints` 管"不许做什么"，`memories` 管"应该知道什么"。

## 2.2 数据模型

```sql
-- 主表：user / workspace 两级共用，靠 scope 区分
CREATE TABLE IF NOT EXISTS memories (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id       TEXT NOT NULL,
  scope         TEXT NOT NULL,              -- user | workspace
  scope_id      TEXT NOT NULL DEFAULT '',   -- user 级为空串；workspace 级为 workspace_id
  category      TEXT NOT NULL,              -- fact | preference | decision | convention | task_state
  content       TEXT NOT NULL,              -- 提炼后的一句话（可改写，≤200 字）
  status        TEXT NOT NULL DEFAULT 'candidate',  -- candidate|active|superseded|rejected|archived
  confidence    REAL NOT NULL DEFAULT 0.0,  -- 0..1，Judge 产出
  source        TEXT NOT NULL,              -- user_explicit | agent_inferred | agent_summarized | legacy_auto
  priority      INTEGER NOT NULL DEFAULT 100,
  superseded_by INTEGER,
  created_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- 证据：一条记忆至少一条；存用户/模型原话片段，禁止改写
CREATE TABLE IF NOT EXISTS memory_evidence (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  memory_id  INTEGER NOT NULL,
  user_id    TEXT NOT NULL,
  session_id TEXT,
  request_id TEXT,
  message_id INTEGER,          -- chat_messages.id，可回查原话
  quote      TEXT NOT NULL,    -- 原文片段（≤500 字，不加工）
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- 抽取批记录：让「这次为什么一条都没记」可查
CREATE TABLE IF NOT EXISTS memory_extractions (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id       TEXT NOT NULL,
  session_id    TEXT,
  request_id    TEXT,
  scope         TEXT NOT NULL,
  scope_id      TEXT NOT NULL DEFAULT '',
  model_id      TEXT,
  extracted     INTEGER NOT NULL DEFAULT 0,
  saved         INTEGER NOT NULL DEFAULT 0,
  rejected      INTEGER NOT NULL DEFAULT 0,
  prompt_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0,
  reason        TEXT NOT NULL DEFAULT '',   -- ok | empty | parse_failed | judge_rejected
  created_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX memories_recall_index  ON memories (user_id, scope, scope_id, status, category);
CREATE INDEX memories_evidence_index ON memory_evidence (memory_id);
-- 去重下沉到索引：同作用域下同内容只允许一条 active
CREATE UNIQUE INDEX memories_active_text_index
  ON memories (user_id, scope, scope_id, content) WHERE status = 'active';
```

`memory_conflicts`（冲突待确认）留到阶段 4 再建，先用 `superseded_by` + `status` 表达。

## 2.3 模块边界

```
internal/memory/
  schema.py        建表 + 幂等迁移（沿用 workspace/schema.py 的写法）
  store.py         MemoryStore：CRUD、状态流转、证据读写、检索查询
  extraction.py    规则预过滤 + Judge（模型调用）+ 落库
  recall.py        检索与渲染（关键词/分类/作用域/预算），输出 trace metadata
  worker.py        异步队列：run 结束 enqueue，独立消费，失败重试
  http.py          /internal/memories 系列接口（列表/搜索/编辑/删除/确认）
```

`agentrun` 只依赖两个窄接口（对齐 `WorkspaceRecordSource` 的写法，避免把整个 memory 模块拖进执行层）：

```python
class MemoryRecallSource(Protocol):
    async def recall(self, user_id, *, session_id, workspace_id, budget_chars) -> RecallResult: ...

class MemoryWriteQueue(Protocol):
    def enqueue(self, user_id, session_id, workspace_id, request_id, reason) -> None: ...
```

## 2.4 读写流程

**注入（每次 run，同步、必须在预算内）**

```
configuration.py 步骤 memory.recall
  → recall(user_id, session_id, workspace_id, budget)
      · user 级：全部 active（数量少，不检索）
      · workspace 级：分类过滤 + 关键词命中 + 时间衰减，取 top-K
      · session 级：从 summary / plan / checkpoint 派生「当前进展」段
  → 渲染三段，各自带省略计数
  → trace metadata: injected / omitted / byScope / byCategory
```

**抽取（run 结束，异步）**

```
service.py finally
  → worker.enqueue(...)            # 立即返回，不 await 模型
worker（独立 task，串行消费）:
  1. 规则闸：消息数 < 4、纯闲聊、纯命令执行 → 直接丢（reason=empty）
  2. 模型抽取：要求输出 [{category, content, confidence, quote, message_id}]
  3. Judge：置信度阈值 + 与已有 active 记忆比对（相同→跳过；矛盾→候选冲突）
  4. 落库：confidence ≥ 阈值 → active；低于阈值 → candidate（待确认）
  5. 证据：每条至少一条 memory_evidence（quote 必填，缺失则拒绝入库）
  6. 记账：memory_extractions 一行 + usage 补记
```

## 2.5 权限与预算

- 所有查询强制带 `user_id`；workspace 级额外校验工作区归属，防止跨用户/跨工作区串读。
- 注入预算（字符数，可配）：user 400 / workspace 1200 / session 800，合计不超过 2400。
- 超预算按 `priority DESC, confidence DESC, updated_at DESC` 截断，并把 `omitted` 写进 trace 与系统提示（"另有 N 条未展示"），**绝不静默丢弃**。

## 2.6 与现有实现的关系

| 现有 | 处置 |
| --- | --- |
| `project_memories.kind='user'`（工作区指令） | **保留不动**，它不是记忆而是"用户手写规则" |
| `project_memories.kind='auto'` | 阶段 1 迁移到 `memories(scope='workspace', source='legacy_auto', status='active', confidence=0.5)`，evidence 留空并标注；旧行删除前保留一份只读快照 |
| `service.py` 的 `_extract_*` | 阶段 2 整体搬进 `memory/extraction.py`，`service.py` 只留 `enqueue` |
| `load_injectable` | 阶段 3 由 `recall` 取代；工作区指令仍在最前面注入 |

---

# 三、分阶段改造清单

## 阶段 1：记忆基础设施（不动抽取逻辑）

| 项 | 文件 | 内容 |
| --- | --- | --- |
| 建表 | `internal/memory/schema.py`（新） | 三张表 + 索引；在 `main.py` 组合根调用 `create_schema` |
| 存储 | `internal/memory/store.py`（新） | `add / update / archive / supersede / list / search / add_evidence / list_evidence` |
| 迁移 | `internal/memory/migrate.py`（新） | `project_memories.kind='auto'` → `memories`；幂等、可重跑 |
| API | `internal/memory/http.py`（新） | `GET /internal/memories`、`PATCH`、`DELETE`、`GET /{id}/evidence`、`POST /{id}/confirm` |
| 装配 | `main.py` | `MemoryStore` 建实例 + router 注册 |

验收：增删改查 + 来源可查；`user_id`/`workspace_id` 双向隔离测试通过；旧数据迁移后条数一致。

## 阶段 2：自动提取（替换现有实现）

| 项 | 文件 | 内容 |
| --- | --- | --- |
| 规则闸 | `memory/extraction.py`（新） | 消息数/闲聊/重复/纯命令过滤 |
| Judge | 同上 | 置信度 + 与 active 记忆比对；低置信 → candidate |
| 证据 | 同上 | 每条附 `quote` + `message_id`，缺失即拒 |
| 异步 | `memory/worker.py`（新） | `asyncio.Queue` 消费，失败重试 1 次，绝不阻塞 run |
| 接线 | `agentrun/service.py:816-821` | 改成 `enqueue`；删除 `_extract_memories_on_finish/_extract_and_save_memories/_parse_memory_json/_build_summary_prompt` |

验收：正样本（明确事实/偏好/决策）入库；负样本（闲聊、临时状态、重复、无依据推断）不入库；抽取失败不影响 run 结果；run 结束到流关闭的耗时不含抽取时间（用测试断言）。

## 阶段 3：检索与注入

| 项 | 文件 | 内容 |
| --- | --- | --- |
| 召回 | `memory/recall.py`（新） | 先分类+作用域+关键词；预留 embedding 接口（默认关闭） |
| 渲染 | 同上 | 三段式 + 省略计数 |
| 接线 | `agentrun/configuration.py:173-180` | `load_injectable` → `recall`；metadata 写 `injected/omitted/byScope` |
| 会话段 | `memory/recall.py` | 从 `session_summaries` + `run_plans` 派生"当前进展"，不新增表 |

验收：相关记忆能召回；无关记忆不因 id 小/时间早就优先注入；预算截断可见。

## 阶段 4：冲突与生命周期

| 项 | 文件 | 内容 |
| --- | --- | --- |
| 冲突检测 | `memory/store.py` + `extraction.py` | 相同内容→跳过；矛盾→`memory_conflicts`（pending） |
| 生命周期 | `store.py` | `active → superseded / archived`；`superseded_by` 指向继任 |
| 用户确认 | `http.py` + UI | 待确认列表（对齐你截图里的"待确认事项"） |

验收：用户新偏好可覆盖旧偏好；不同工作区决策互不覆盖；不确定项停在 candidate 不注入。

## 阶段 5：管理 UI 与评测

| 项 | 文件 | 内容 |
| --- | --- | --- |
| API 路由 | `web-v1/app/api/memories/**`（新） | 代理后端 |
| 页面 | `web-v1/components/memory/*`（新） | 列表/分类筛选/搜索/编辑/删除/来源详情/待确认 |
| 设置项 | `userconfig/settings.py` + 设置页 | 记忆模式（自动/仅手动/关闭）+ 预算 |
| 评测 | `tests/test_memory_eval.py`（新） | 提取准确率、召回命中率、冲突处理准确率、注入 token 量 |

验收：用户能看懂"为什么记住了这条"（证据可点开原文），并能纠正错误记忆。

---

# 四、需要先确认的三个决策

1. **是否接受"会话记忆不新增存储"**：复用 `session_summaries` + `run_plans` + `run_checkpoints` 派生，而不是再建一张 `session_memories`。少一套存储，但召回逻辑要理解三张表。
2. **异步后用量如何呈现**：抽取不再阻塞 run，`usage.updated` 事件会在流关闭后才产生。可选 A（推荐）在前端做一次延迟刷新；可选 B 保持同步但移到 `events.close()` 之后（用户无感，改动最小）。
3. **旧 `kind='auto'` 数据**：迁移到新表并删除旧行，还是保留旧表只读、新表接管（更保守，但注入要兼容两处）。
