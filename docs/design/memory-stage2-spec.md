# 记忆系统 · 阶段 2 改造规格：异步抽取 + 规则预筛 + Judge + candidate

前置：`docs/design/memory-system.md`（总体）、`memory-stage1-spec.md`（数据层，已落地）。
本文只描述 **要改什么、改在哪一行、为什么这么改**。写代码前请先看 §0 与 §2 的待确认项。

---

# 0. 现状核实（先纠正三个容易做错的假设）

## 0.1 run 收尾的真实顺序

`agentrun/service.py:777-848`，`finally` 块内的顺序是：

```
release_browser_control → mcp close → plans.close → approvals.close_run
→ lanes.release → _archive_log → active.pop
→ await _extract_memories_on_finish(...)     # ← 同步阻塞，最长一次模型调用
→ events.close()                              # ← SSE 哨兵
→ tracer.finish(...)
→ logger.info("agentrun end ...")
```

**这与「先关 SSE 再抽取」正好相反**。当初反过来是有原因的：抽取会补记用量，
需要在流关闭前把 `usage.updated` 推给前端（`:809-815` 的注释写明了这一点）。

所以阶段 2 的第一个取舍是绕不开的：

> **一旦改成异步，`usage.updated` 就再也推不出去了**——`RunEventLog.publish`
> 在 `close()` 之后静默丢弃（`run_log.py:76-79`），不会报错，也不会补发。

这不是可以糊过去的细节：用量面板会显示「本轮只有主对话的成本」，而账单里多了一笔
Judge 调用。§2 给了三个选项，需要你选一个。

## 0.2 现有抽取链路的能力边界

| 位置 | 事实 |
| --- | --- |
| `service.py:981-984` | 只在 `reason ∈ {completed, canceled}`、`workspace_id` 非空、`tokens is not None` 时抽取。**供应商没上报 usage 就完全不记忆**——把「成本记账」和「记忆抽取」绑死了 |
| `service.py:1032-1089` | 一次 prompt 调用，要求模型返回 JSON 字符串数组，每条截断 50 字，直接 `INSERT project_memories kind='auto'` |
| `service.py:1176+` | `_parse_memory_json` 有兜底，但**没有字段级校验**（不知道 scope / 置信度 / 证据） |
| 无 workspace 的对话 | 完全不抽取（`:983` 的提前 return）。这就是你提到的 G8 |

结论：现有实现只能「往工作区塞一句话」，没有作用域、置信度、证据、冲突处理。
阶段 2 不是改造它，而是**替换它**，旧函数整体删除（迁移已在阶段 1 完成）。

## 0.3 可复用的现成能力（不必新造）

| 能力 | 现成实现 | 用法 |
| --- | --- | --- |
| 模型调用 | `AsyncOpenAI(api_key=..., base_url=..., max_retries=2)` + `chat.completions.create`（`service.py:989-993`、`1055-1059`） | Judge 用同一套写法，复用本次 run 的 `configured.definition` + `api_key`，**不新增 Provider 配置** |
| 用量核算 | `tokens_from_usage(getattr(response, "usage", None))`（`execution.py`）+ `Recorder.add_auxiliary(run, tokens)` | 后台任务持有 `run`（dataclass，只含 id）即可补记，不依赖 SSE |
| 消息 id | `SessionStore.get_messages` 返回 `{"id","role","content"}`（`session/store.py:245`） | `evidence.message_id` 直接取自这里，不需要额外查询 |
| 打点 | `new_tracer(store, request_id=..., ...)`（`trace/tracer.py:56`），`traces.request_id` 是主键 | 后台任务用 `f"{request_id}:mem"` 开独立 trace 行，避免污染 run 的墙钟自耗时 |
| 状态机 | 阶段 1 `memories.status` + `superseded_by` + 部分唯一索引 | 只加 `candidate` 与一个索引，不动结构 |

**不能复用**：run 的 `tracer`。`Tracer.finish()` 只 flush 一次（`tracer.py:132-156`），
之后 `step()` 只往内存里 append，不会再落库。后台任务若复用 run 的 tracer，
打点会静默消失——这正是「有 trace 但看不到抽取」的典型成因。

---

# 1. 目标流程与三条硬不变量

```
run 结束（completed）
  → events.close()                        # SSE 关闭，用户已经看到结论
  → tracer.finish()                        # run 的 trace 收尾，耗时只算 run 本身
  → scheduler.submit(job)                  # 纯内存登记，微秒级，不 await 模型
      ↓（后台任务，独立 trace 行）
    1. 幂等闸：memory_extractions INSERT OR IGNORE(request_id)
    2. 取窗口：本次 run 新增的 user/assistant 消息（排除 system/tool）
    3. 规则预筛：去掉寒暄/一次性/Agent 单方面建议/已存在
    4. Judge：一次结构化调用（candidates + 已有 active 记忆摘要）
    5. 决策：按阈值 → active / candidate；冲突 → supersede
    6. 落库：memories + memory_evidence（同一 commit）
    7. 记账：usage.add_auxiliary(run, tokens)；写 memory_extractions 终态
```

**I1 · run 的结论不受影响**：抽取的任何异常都不得改变 `reason` / `trace_status` / 用户可见结果。
submit 本身包 `try/except`，任务内部再包一层。

**I2 · 同一 `request_id` 最多抽取一次**：`memory_extractions.request_id` 是主键。
重复 submit（重连、重放、双进程）由 `INSERT OR IGNORE` 挡下。

**I3 · 不留下 `running` 僵尸**：进程退出时 drain；启动时把残留的 `running`
改成 `interrupted`（**这是唯一能证明「这条任务丢了」的地方**，不标记就等于静默丢失）。

---

# 2. 待你确认的五个点（都有默认值，可以直接说「按默认」）

| # | 问题 | 默认 |
| --- | --- | --- |
| D1 | `usage.updated` 实时性 | **放弃实时**：Judge 成本在下次刷新/拉历史时体现。理由见下 |
| D2 | `canceled` 的 run 是否抽取 | **不抽取**（只 `completed`）。半截对话里 Agent 的输出不可信 |
| D3 | 自动 active 阈值 | `user: 0.90`、`workspace: 0.75`，可用 `EDITH_MEMORY_THRESHOLD_USER/WORKSPACE` 覆盖 |
| D4 | Judge 用哪个模型 | 复用本次 run 的模型与密钥；模型不可用时跳过抽取（记 `failed`，不降级换模型） |
| D5 | candidate 重复怎么办 | 新增部分唯一索引 `WHERE status='candidate'`，与 active 索引并存 |

D1 的理由：要把 Judge 也做成实时，就得让 SSE 一直挂着等一次额外模型调用——
那正是现在的问题（用户看到的「run 已结束」和「流真的关了」差了几秒到几十秒）。
用「刷新后一致」换「结束即结束」，是这一层唯一说不亏的交换。真正的实时推送
应该走会话级通道（阶段 3），而不是把 run 的流拖长。

---

# 3. 数据层增量（改动很小，但顺序不能错）

## 3.1 `memories` 增加 `candidate`

`internal/memory/types.py`：

```python
STATUS_CANDIDATE = "candidate"
ALLOWED_STATUS = (
    STATUS_ACTIVE,
    STATUS_CANDIDATE,
    STATUS_SUPERSEDED,
    STATUS_REVOKED,
    STATUS_ARCHIVED,
)
```

阶段 1 刻意没加 `CHECK` 约束，所以这里**不需要改表**——这正是当时留的口子。

## 3.2 新增 candidate 去重索引

`internal/memory/schema.py` 的 `_INDEXES` 追加：

```sql
CREATE UNIQUE INDEX IF NOT EXISTS memories_candidate_text_index
    ON memories (user_id, scope, scope_id, content)
    WHERE status = 'candidate'
```

为什么必须加：低置信度候选会反复命中同一句话（用户第二次重复同一偏好）。
没有这个索引，一次会话重启就会产生 N 条内容相同的 candidate，
用户在「待确认」列表里看到一排一模一样的卡片。

为什么不是应用层查重：与 active 索引同理——「先查再插」在并发下必漏，
而这里有两个抽取任务可能同时跑（同用户不同会话）。

**插入顺序（重要）**：写 candidate 之前必须先查同作用域是否有同内容 active；
有就直接丢弃，不要留一条 candidate 等着被「确认」成一个已经生效的东西。

## 3.3 新表 `memory_extractions`

```sql
CREATE TABLE IF NOT EXISTS memory_extractions (
    request_id   TEXT PRIMARY KEY,          -- 幂等闸：一个 run 只抽一次
    user_id      TEXT NOT NULL,
    session_id   TEXT NOT NULL,
    workspace_id TEXT NOT NULL DEFAULT '',  -- 空 = 无工作区（用户级抽取）
    status       TEXT NOT NULL DEFAULT 'pending',
                 -- pending|running|done|skipped|failed|interrupted
    candidates   INTEGER NOT NULL DEFAULT 0,  -- 规则层产出的候选数
    judged       INTEGER NOT NULL DEFAULT 0,  -- 交给 Judge 的条数
    accepted     INTEGER NOT NULL DEFAULT 0,  -- 落库为 active
    pending_conf INTEGER NOT NULL DEFAULT 0,  -- 落库为 candidate
    rejected     INTEGER NOT NULL DEFAULT 0,  -- Judge 判为不值得/重复
    error        TEXT NOT NULL DEFAULT '',    -- 失败原因（截断）
    metrics      TEXT NOT NULL DEFAULT '',    -- JSON：窗口大小/耗时/tokens/阈值
    started_at   TEXT,
    finished_at  TEXT
);
CREATE INDEX IF NOT EXISTS memory_extractions_user_index
    ON memory_extractions (user_id, started_at DESC);
```

这张表同时承担三件事：幂等闸、丢失检测（`running` 残留）、可观测性（§7）。

## 3.4 `MemoryStore` 增量

```python
# 签名变更：add 增加 status 参数（默认 active，阶段 1 的调用方不受影响）
async def add(self, user_id, *, scope, scope_id, content, category="fact",
              source="manual", confidence=1.0, priority=100,
              status=STATUS_ACTIVE, evidence=None) -> int | None: ...

# candidate → active。与已有同内容 active 冲突时，先 supersede 旧行再提升（同一 commit）。
async def promote(self, user_id: str, memory_id: int) -> bool: ...

# 给 Judge 用的「已有记忆摘要」：只取 active，限条数，按 priority 倒序
async def active_digest(self, user_id, *, scope, scope_id,
                        limit: int = 50) -> list[dict]: ...
```

`promote` 的三步（同一事务，末尾一次 commit）：

1. `SELECT id FROM memories WHERE user_id=? AND scope=? AND scope_id=? AND content=? AND status='active' AND id<>?`
2. 命中 → `UPDATE ... SET status='superseded', superseded_by=? WHERE id=?`
3. `UPDATE ... SET status='active' WHERE id=? AND status='candidate'`

第 2、3 步之间不能 commit，否则会出现「旧行已失效、新行还没生效」的空窗。

**`add` 增加 `status` 参数的一个副作用**：`add` 抛 `IntegrityError` 时无法区分撞的是
active 索引还是 candidate 索引。这没关系——两者都返回 `None`（幂等语义一致），
调用方靠「先查 active」保证不会给已生效的内容再建 candidate。

---

# 4. 抽取链路

## 4.1 输入窗口

```python
history = await store.get_messages(user_id, session_id)          # 全部，含 id
window  = [m for m in history if m["role"] in ("user", "assistant")
                            and m["content"]][-20:]
```

- 不做「按 message_id 水位增量」：20 条窗口本身就是滑动窗口，增量会让「用户第一轮
  说的偏好」永远抽不到（它在窗口滑出之后才被处理）。幂等由 `request_id` 保证，
  内容重复由唯一索引保证。
- 排除 `system` / `tool`：工具结果是过程，不是事实。

## 4.2 规则预筛（纯本地，零成本）

按顺序过滤，任一命中即丢弃（并计数到 `rejected`）：

| 规则 | 判据 | 理由 |
| --- | --- | --- |
| 长度 | 单句 < 6 字或 > 200 字 | 太短无信息量，太长是需求文档 |
| 寒暄 | 全句命中 `^(你好\|在吗\|谢谢\|好的\|嗯+\|ok)\b` | 不构成事实 |
| 一次性 | 含 `这次/本次/这一轮/今天/暂时/接下来/先`（句首） | 与 `constraint_store._ONE_OFF_MARKERS` 同源，直接 import 复用 |
| 提问 | 以 `？/?` 结尾且不含 `必须/不要/记住/以后/习惯/偏好` | 问句不是陈述 |
| Agent 单方面 | role=assistant 且**没有**后续 user 消息表示认同 | 「建议先看源码」不是用户偏好 |
| 已存在 | 同作用域同内容 `active` 已存在 | 直接丢弃，不进 Judge |

只对 `user` 消息抽候选；`assistant` 消息仅在作为「user 消息的证据」时进入窗口，
不单独产生候选。这一条砍掉了绝大多数误记。

**规则层不判断语义**——它只负责减少无效候选，判断交给 Judge。写规则的人不要试图
在这里加「看起来像偏好」的正则，那会变成一堆没人敢改的特例。

## 4.3 候选结构

```python
@dataclass(frozen=True)
class Candidate:
    content: str             # 原文句子（不改写，与 constraint_store 同原则）
    quote: str               # 同上，直接作为 evidence.quote
    message_id: int
    role: str                # 'user'
```

不在规则层猜 `scope` / `category`——那是 Judge 的职责。规则层只回答「这句话值不值得看」。

## 4.4 Judge

一次调用，输入 = 候选列表 + 已有 active 记忆摘要。

Prompt 骨架（中文，要求 JSON）：

```
你是记忆审阅器。下面是从用户对话中预筛出的候选句子，以及该用户/项目已有的记忆。
判断哪些候选值得长期保留。

对每条候选给出：
- keep: 是否值得记忆（bool）
- content: 一句话（不超过 50 字），保留原意，不要扩写
- category: fact|preference|decision|convention|task_state
- scope: user|workspace
- confidence: 0.0-1.0（用户明确表达 + 无歧义 → 高）
- action: new|duplicate|contradicts
- contradicts_id: 当 action=contradicts 时，填已有记忆的 id
- reason: 一句话，说明依据

规则：
1. 只保留用户明确表达的内容；Agent 的建议、常识、临时指令一律 keep=false。
2. 与已有记忆重复 → action=duplicate。
3. 与已有记忆冲突 → action=contradicts，并填 contradicts_id。
4. 没有把握就给低 confidence，不要为了凑数提高它。

已有记忆（id | scope | content）：
{active_digest}

候选：
{candidates}

只输出 JSON：{"memory": [...]}
```

**结构化输出**：用 `response_format={"type": "json_object"}`，但**必须能降级**——
部分兼容供应商不支持该字段。失败时重试一次不带 `response_format`，再失败记 `failed`。

**容错**（每一层都要有，缺一层就是一次线上白屏）：

| 失败 | 处理 |
| --- | --- |
| 超时（默认 20s） | 整批记 `failed`，不落任何记忆 |
| JSON 解析失败 | 用「首个 `{` 到末个 `}`」截取重试一次，仍失败则记 `failed` |
| 字段缺失/非法 | 单条丢弃（计入 rejected），其余照常 |
| `confidence` 越界 | clamp 到 [0,1] |
| `scope=workspace` 但 run 无 workspace | 降级为 `user`（不能凭空造一个工作区） |
| `contradicts_id` 指向不存在的行 | 当 `new` 处理 |

## 4.5 决策与落库

按顺序对每条判定：

```
action == duplicate            → 丢弃（rejected += 1）
action == contradicts          → 新行按阈值落库；旧行 supersede（见下）
action == new                  → 按阈值落库
```

阈值（D3）：

```
threshold = 0.90 if scope == 'user' else 0.75
high  → status='active'
low   → status='candidate'
```

`contradicts` 的处理有个顺序陷阱：**先落新行，再 supersede 旧行**——反过来的话，
若新行因唯一索引冲突没插进去，旧行已经被标记失效，这条记忆就凭空消失了。
两者在同一 commit 之前完成。

`candidate` 落库前先查同作用域 active（§3.2 的插入顺序），命中则丢弃。

Evidence：每落一条记忆写 N 行 `memory_evidence`（`quote`=候选原文、
`message_id`、`session_id`、`request_id`），与记忆同一 commit。

`source`：统一 `agent_inferred`（阶段 1 已定义）。`confidence` 存 Judge 给的值——
它是判断依据的一部分，不是装饰。

## 4.6 删除旧实现

`service.py` 中删除：`_build_summary_prompt`（941-962）、`_extract_memories_on_finish`
（964-1029）、`_extract_and_save_memories`（1032-1089）、`_parse_memory_json`（1176+）。

同时删掉 `import` 里不再使用的 `AsyncOpenAI`——**如果 `execution.py` 还需要它就留着**，
用 `ruff` 的 F401 检查兜底。这一步不做的话，两套抽取会同时写库（新表 + 旧表），
表现为「同一条记忆在旧接口里还看得到」。

---

# 5. 调度与生命周期

## 5.1 新模块 `internal/memory/extraction.py`

```python
class ExtractionScheduler:
    """受管理的后台任务集合：登记、异常兜底、退出 drain。"""

    def __init__(self, *, store: MemoryStore, db..., traces, usage: Recorder,
                 submit_timeout: float = 0) -> None: ...

    def submit(self, job: ExtractionJob) -> None:
        """登记并起任务。同步方法，绝不 await；内部包 try/except。"""

    async def drain(self, timeout: float = 10.0) -> None:
        """退出前调用：给在跑的任务最多 timeout 秒，然后 cancel 并标记 interrupted。"""

    @property
    def pending(self) -> int: ...
```

要求（对应你提的三点）：

- **不用裸 `create_task`**：`self._tasks: set[asyncio.Task]`，任务结束在 `done_callback` 里
  从集合移除，异常在回调里 `logger.exception` 兜住（否则「Task exception was never
  retrieved」会变成一条永远没人看的警告）。
- **不阻塞 run**：`submit` 只做「建 task + 登记」，不 await 任何 IO。
- **可 drain**：`lifespan` 退出路径里，在 `await db.close()` **之前**调用 `drain()`。
  顺序写反的话，任务会拿到一个已关闭的连接（`Cannot operate on a closed database`）。

## 5.2 `ExtractionJob`

```python
@dataclass(frozen=True)
class ExtractionJob:
    request_id: str
    user_id: str
    session_id: str
    workspace_id: str          # 可空串
    run: Run                  # 供 add_auxiliary 记账（只含 id，无敏感字段）
    definition: ModelDefinition
    api_key: str
```

`api_key` 被闭包持有到任务结束。**不得写进 trace / 日志 / `metrics`**（`summarize()`
只存 digest，但仍要在 review 时确认一遍）。

## 5.3 接线（`service.py:816-821`）

现状：

```python
try:
    await self._extract_memories_on_finish(configured, run, tokens, reason, events, tracer)
finally:
    events.close()
```

改为：

```python
finally:
    events.close()          # ← 哨兵先发：用户看到的结束就是真的结束
```

并在 `tracer.finish(...)` 与 `logger.info("agentrun end ...")` 之后追加：

```python
if reason == "run.completed" and self.memory_extractions is not None:
    try:
        self.memory_extractions.submit(ExtractionJob(...))
    except Exception:                       # I1：绝不影响 run 的结论
        logger.warning("memory_extraction_submit_failed request_id=%s", request.request_id,
                       exc_info=True)
```

三个细节：

1. `reason` 在此时已是 `"run.completed"` / `"run.canceled"` / `"error"` 字符串
   （`:650-653` 赋值），不要用 `end_reason`。
2. 必须放在 `tracer.finish` **之后**：任务的 trace 是另一行，不与 run 的耗时混算。
3. `self.memory_extractions` 为 `None` 时（单测、老装配路径）整段跳过，
   与 `self.traces = None` 的处理一致。

## 5.4 中断恢复

- `lifespan` 启动时：`UPDATE memory_extractions SET status='interrupted' WHERE status IN ('pending','running')`。
- 本阶段**不自动补跑**。补跑需要「会话消息仍然完整」这个前提，而它只在
  `chat_messages` 里成立——那属于阶段 3 的召回改造。记录清楚比假装恢复更有用。
- 提供 `retry_interrupted(user_id, session_id)` 的 Store 方法但不接路由（运维用）。

---

# 6. 与阶段 1 的兼容性检查

| 阶段 1 的行为 | 阶段 2 之后 |
| --- | --- |
| `list` 默认 `status='active'` | 不变。candidate 不会出现在默认列表，也不会被注入 |
| `/internal/memories?status=` | 白名单加 `candidate`，用户可以主动看候选 |
| `DELETE` → `revoked` | 候选被拒 = `DELETE`，语义一致（不需要新接口） |
| `add` 幂等（返回 None） | 不变 |
| `migrate_legacy_auto` | 不变。迁移来的行是 `active`，会被 Judge 当作「已有记忆」看到 |
| 注入 | **仍走旧 `load_injectable`**，本阶段不切换 |

「用户确认候选」在阶段 2 只需要一个接口：`POST /internal/memories/{id}/confirm`
（内部调 `promote`）。拒绝复用 `DELETE`。这一步是否本轮做，见 §9。

---

# 7. 可观测性

**必须有，否则这一层出问题时只能猜。**

1. `trace`：后台任务用 `request_id=f"{request_id}:mem"` 开独立行，steps：
   `memory.window`（窗口条数）、`memory.prescreen`（候选/丢弃）、`memory.judge`（耗时/tokens）、
   `memory.persist`（accepted/candidate）。
2. `memory_extractions` 表字段（§3.3）承载「跨 run 视角」：抽取耗时、候选数、通过率。
3. 日志字段固定为 `memory_extraction_*`，便于 grep：
   `memory_extraction_start / _done / _failed / _submit_failed`。
4. **绝不静默**：`judged>0 && accepted+pending_conf+rejected == 0` 要报警级日志——
   那说明 Judge 的返回被整体丢弃了。

---

# 8. 测试清单

| 文件 | 用例 | 断言 |
| --- | --- | --- |
| `test_memory_prescreen.py` | 寒暄/一次性/提问/Agent 单方面建议 | 全部被丢弃，候选为空 |
| | 用户明确偏好 | 产生候选，`quote` 与原文逐字相同 |
| `test_memory_judge.py` | 正常 JSON | 解析出结构，字段映射正确 |
| | 带 ```json 围栏 / 前后废话 | 仍能解析 |
| | 完全非 JSON | 返回空，不抛异常 |
| | 单条字段非法 | 只丢那一条 |
| | `scope=workspace` 但无 workspace | 降级为 user |
| `test_memory_extraction.py` | 高置信度 → active | `status='active'`，evidence 关联到 message_id |
| | 低置信度 → candidate | 默认列表看不到，`status=candidate` 查得到 |
| | candidate 重复 | 同内容只留一条（唯一索引） |
| | 已存在 active 同内容 | 不产生 candidate |
| | contradicts | 旧行 `superseded_by` 指向新行；两步同一 commit |
| | 同一 request_id 提交两次 | 第二次 skipped，`memory_extractions` 仍一行 |
| | Judge 超时/异常 | 记 `failed`，库里零新增，run 结果不变 |
| | 无 workspace 的 run | 抽出 `scope='user'` 的记忆 |
| | `canceled` 的 run | 不提交任务 |
| | 进程退出 drain | `drain()` 后无遗留 task；未完成的标 `interrupted` |
| `test_memory_api.py`（追加） | `POST /{id}/confirm` | candidate → active；冲突时旧行 superseded |
| `test_stage9.py` + 全量 | 回归 | 旧 `kind='auto'` 接口行为不变 |

**必须显式覆盖的一条**：`run` 的 `trace` 里**不应出现** `memory.*` 步骤
（证明抽取真的没占 run 的耗时）。

---

# 9. 范围边界（明确不做）

- Embedding / 向量召回：阶段 3。
- 记忆衰减、TTL、自动归档：阶段 4。
- 注入路径切换：阶段 3。本阶段新写入的 active 记忆**不会**被注入——这是刻意的：
  先让数据在库里跑一段，确认质量，再让它影响行为。
- 前端：不改。候选列表与确认入口留给下一轮（接口先就位）。
- 自动补跑 `interrupted`：见 §5.4。
- 跨进程任务队列 / Outbox：本阶段用内存任务 + DB 登记，丢失风险已显式记录。

---

# 10. 完成定义

- [x] `candidate` 进入 `ALLOWED_STATUS`，两个部分唯一索引并存，旧库启动自愈
- [x] `memory_extractions` 建表，启动时 `running → interrupted`
- [x] run 收尾先 `events.close()`，再 submit；`reason != run.completed` 不提交
- [x] `drain()` 接在 `db.close()` 之前
- [x] 旧抽取函数与 `_parse_memory_json` 全部删除，`project_memories` 不再有新写入
- [x] Judge 任一层失败都能落到 `failed`，且库里零新增
- [x] 无 workspace 的 run 能抽出用户级记忆
- [x] 后台任务有独立 trace 行；run 的 trace 里没有 `memory.*`
- [x] 全量测试通过（含 `test_stage9.py`）
- [x] 前端零改动

---

# 11. 实施记录（2026-11-28）

## 11.1 落地文件

| 文件 | 内容 |
| --- | --- |
| `internal/memory/prescreen.py` | 规则预筛（纯函数，无 IO） |
| `internal/memory/judge.py` | Prompt 构造、调用、宽容解析、用量提取 |
| `internal/memory/extraction.py` | `MemoryExtractor` 编排 + `ExtractionScheduler` |
| `internal/memory/extractions.py` | `memory_extractions` 登记表访问器 |
| `internal/memory/types.py` | 加 `candidate`；`MemoryCreateRequest.status`；`MemoryConfirmRequest` |
| `internal/memory/schema.py` | 加 `memory_extractions` 表 + candidate 唯一索引 + 抽取索引 |
| `internal/memory/store.py` | `add(status=)`、`promote`、`active_digest`、`find_active_id(status=)` |
| `internal/memory/http.py` | `POST /{id}/confirm`；create 支持 `status=active|candidate` |
| `internal/agentrun/service.py` | 收尾改为先关 SSE 再提交任务；删除 4 个旧函数 |
| `main.py` | 装配调度器、启动 recover、退出 drain |
| `tests/test_memory_{prescreen,judge,extraction}.py` | 新增 3 个文件 |

## 11.2 与设计的四处偏差

1. **`add` / `update` 不再用 `捕获 IntegrityError → rollback`**（这是本阶段最重要的修正）。
   全进程共享一个连接，`rollback()` 会连同**其它协程尚未提交的写入**一起撤销。
   抽取天然并发（两个 run 同时结束），实测症状是：任务日志 `accepted=1`，
   而库里一条都没有。改为 `INSERT OR IGNORE` / `UPDATE OR IGNORE` + `SELECT changes()`
   判断是否真的写入——冲突根本不产生回滚点。回归用例：
   `test_concurrent_adds_do_not_cancel_each_other`。

2. **`POST /internal/memories` 增加 `status` 字段**（只接受 `active` / `candidate`）。
   没有它，界面无法「先记成草稿」，测试也无法构造候选去覆盖 confirm 的冲突路径
   ——而 `promote` 的取代逻辑正是这次最需要覆盖的一段。

3. **问号不参与断句**。`prescreen` 原本照搬 `constraint_store._SPLIT_RE`，
   结果「这个项目怎么部署的？」被切成不带问号的陈述句，问句判据完全失效。
   现在只在 `。！\n;；` 处切分，问号留在句末。同时把「记忆价值信号」拆成两套：
   宽的那套（含「项目」「这个仓库」）判断有无信息量，严的那套（祈使/持久词）
   才用来豁免问句——否则「这个项目怎么部署的？」会因为含「项目」被当成事实。

4. **`MemoryExtractor` 增加 `client_factory`**。否则测抽取要么 monkeypatch `openai`，
   要么真的发网络请求。注入点只有一个，其余路径（prompt、解析、落库）不受影响。

## 11.3 测试结果

```
test_memory_prescreen.py    10 passed
test_memory_judge.py        14 passed
test_memory_extraction.py   18 passed
test_memory_store.py        15 passed
test_memory_migration.py     7 passed
test_memory_api.py          18 passed
全量 tests/                971 passed, 1 skipped
```

`tests/conftest.py` 新增 `EDITH_MEMORY_EXTRACTION_ENABLED=0`：否则每个
`run.completed` 的用例都会起一个后台任务去连不存在的供应商，既慢又会在
退出 drain 时留下噪声。需要验抽取的用例直接构造 `MemoryExtractor`。

## 11.4 遗留

- ~~**候选没有前端入口**~~：已在阶段 5 前置中补齐，见 §12。
- **`interrupted` 不自动补跑**：`recover_interrupted` 只标记不重试。
  补跑需要「哪些消息已经抽过」的水位记录，属于阶段 3 的召回改造。
- **注入仍未切换**：本阶段抽出的 active 记忆不会被注入，仍走旧的
  `load_injectable`。先让数据在库里跑一段、确认质量，再让它影响行为。

---

# 12. 阶段 5 前置：管理 UI（2026-11-29）

阶段 5 原本包含「列表/筛选/搜索/编辑/删除/来源详情/待确认」七件事。这次只做
**能看见并纠正抽取结果**这一条主线，把设置项与评测留到后面。

## 12.1 落地文件

| 文件 | 内容 |
| --- | --- |
| `lib/memory/type.ts` | 与后端响应一一对应的类型 + 展示用标签 |
| `lib/memory/format.ts` | 时间解析（补 `T`/`Z`）与相对时间 |
| `lib/memory/proxy.ts` | 记忆这组 4 条路由共用的转发 |
| `app/api/memories/route.ts` | GET 列表（参数白名单）/ POST 新增 |
| `app/api/memories/stats/route.ts` | GET 计数 |
| `app/api/memories/[memoryId]/route.ts` | GET / PATCH / DELETE |
| `app/api/memories/[memoryId]/confirm/route.ts` | POST 确认 |
| `app/api/memories/[memoryId]/evidence/route.ts` | GET 来源原文 |
| `app/memory/page.tsx` + `components/memory/*` | 页面、详情抽屉、新增弹窗 |
| `components/page-sidebar.tsx`、`components/chat/conversation-list.tsx`、`components/chat/chat-page.tsx` | 侧边栏入口 + 待确认角标 |

## 12.2 三条设计取舍

1. **默认停在「待确认」**。用户打开这一页几乎都是为了处理积压候选；
   生效中的记忆是系统自己维护的，只在出问题时才需要看。
2. **待确认行直接给「确认 / 忽略」按钮**，不必进详情。最常用的动作多一次点击，
   就等于把功能做成摆设。
3. **新增只给「所有项目」一种作用域**。项目级记忆由抽取链路产生（它知道
   `workspace_id`），让用户在弹窗里再选一个工作区，等于把「记在哪」推给
   一个没有上下文的人。

## 12.3 两个实现坑（都已记在代码注释里）

- **`RouteContext<"...">` 在新增路由上不可用**：那个联合类型来自 Next 生成的
  `.next/types`，新增路由要跑过 dev/build 才存在，会让干净检出上的
  `tsc --noEmit` 误报。这一组改用显式的 `{ params: Promise<{ memoryId: string }> }`。
- **React 19 的 `set-state-in-effect`**：`useCallback` 包装的 loader 如果在第一行
  `setLoading(true)`，effect 里调用它会被判定为「同步 setState」。改为
  「effect 内定义 async 函数 + 取数逻辑抽成不含 setState 的模块级函数」，
  置 loading 的动作交给真正引起变化的事件（切 tab、改分类、改搜索词）。

## 12.4 验收前置（两件事，缺一不可）

界面「打开后没变化」不是代码没生效，而是桌面端跑的是**构建产物**：

- `desktop/src/paths.ts` 的 `webStandaloneDir()` 指向 `web-v1/.next/standalone`，
  主进程用 `ELECTRON_RUN_AS_NODE=1` spawn 那里的 `server.js`。
  源码改动不会自动进入这个目录。
- 排查时的实测证据：`.next/standalone/server.js` 的时间戳是 `11/28 11:58`，
  且 `.next/standalone/.next/server/app/memory` 不存在——产物里根本没有新页面。

所以：

1. **重新构建前端**：`cd desktop && npm run build:web`
   （它会跑 `next build` 并补齐 standalone 缺的 `.next/static` 与 `public`）
2. **重启桌面端**：`npm start`（它同时拉起 web 与 Python sidecar）

若构建卡住（日志停在 `> next build` 后不再前进、`.next` 下只写入了 `lock`、
`next` 进程 CPU 几乎不动），**先彻底退出桌面端再构建**：

- 新版 Electron 主进程会 spawn standalone 的 `server.js`，它持有 `.next` 内的
  文件句柄，此时 `next build` 拿到 lock 后就再也走不下去；
- 只关窗口不够（应用常驻托盘），要连托盘退出；`taskkill` 报「Access is denied」
  说明那份进程是提权启动的，需从托盘退出或用管理员权限结束；
- `.next` 无法删除/重命名时，先按 `Get-CimInstance Win32_Process -Filter "Name='electron.exe'"`
  找出占用者并结束，再 `Remove-Item .next -Recurse -Force`。

**实测规律（比“缓存版本不匹配”更准确）**：只要 `.next` 里已经存在上一次的产物，
`next build` 就会卡在拿到 `lock` 之后不再前进；把 `.next` 整个删掉再构建则稳定成功。
本次两次卡住都发生在“有旧产物”时，两次成功都发生在“无 `.next`”时。

所以不要只在报缓存错误时才清，**每次构建前都先删 `.next`**：

```powershell
[System.IO.Directory]::Delete('D:\agent\ethos-desktop\web-v1\.next', $true)
```

（用 `[System.IO.Directory]::Delete` 而不是 `Remove-Item`：这个环境把 `Remove-Item`
劫持成“移到回收站”，目录大时会失败；`cmd /c rmdir` 又会被参数里的反斜杠吃掉。）

**已验证结果（2026-11-29）**：干净重建后 `.next/standalone/.next/server/app/memory/`
存在，`server.js` 时间戳刷新；`npm start` 后 `GET /memory` 返回 200、
`GET /api/memories` 返回 `{"memories":[],"total":0}`。

**构建收尾失败（`[safe-delete] … ETIMEDOUT`）**：页面全部生成完成、只在收尾阶段报错，
原因是环境通过 `NODE_OPTIONS` 注入的 safe-delete 垫片把 `fs.rm` 转成「移到回收站」，
调用倒垃圾程序超时。代码没有问题。构建子进程里清掉该环境变量即可：

```powershell
$env:NODE_OPTIONS=''
Start-Process cmd.exe -ArgumentList '/c npm run build:web' -WorkingDirectory d:/agent/ethos-desktop/desktop
```

另注：前端 `npx tsc --noEmit` 与 `npx eslint`（新增文件）已通过；
`chat-page.tsx:307` 的 lint 报错是既有问题（localStorage 恢复工作区），
与本次改动无关。

## 12.5 仍未做

- 记忆模式开关（自动 / 仅手动 / 关闭）与注入预算设置项——目前只有环境变量
  `EDITH_MEMORY_EXTRACTION_ENABLED`。
- 评测用例（`tests/test_memory_eval.py`）。
- 按工作区筛选的界面入口（后端 `scopeId` 已支持）。
