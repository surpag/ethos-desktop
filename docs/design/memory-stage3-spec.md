# 记忆系统 · 阶段 3：检索与注入

前置：`docs/design/memory-system.md` §2.4（读写流程）、`memory-stage1-spec.md`（数据层）、
`memory-stage2-spec.md`（抽取 + candidate）。本文记录**这一阶段实际改了什么**，以及
几个当时没写进总体设计、但落地时必须做的决定。

验收目标（来自总体设计）：

> 相关记忆能召回；无关记忆不因 id 小/时间早就优先注入；预算截断可见。

---

# 1. 落地清单

| 项 | 文件 | 内容 |
| --- | --- | --- |
| 召回实现 | `internal/memory/recall.py`（新） | `MemoryRecaller`：关键词抽取 → 打分排序 → 三段渲染 → 预算截断 |
| 窄接口 | 同上 | `MemoryRecallSource` 协议（只有 `recall()` 一个方法） |
| 装配 | `main.py` | `MemoryRecaller(store, summaries=session_store, plans=plan_store)` → `Dependencies(memory_recall=...)` |
| 依赖注入 | `agentrun/service.py` | `Dependencies.memory_recall: object \| None`，透传给 `RunConfigurations` |
| 注入接线 | `agentrun/configuration.py` | 新增 `memory.recall` 步骤；`load_injectable` → `load_instruction` |
| 测试 | `tests/test_memory_recall.py`（新） | 12 个用例，见 §4 |

`agentrun` 只导入 `memory_injection_enabled()` 一个函数，其余全部经 `object` 转发——
执行层不应该知道记忆表的形状。这与 `workspace_records` / `traces` 的可选依赖写法一致。

---

# 2. 注入位置与段落形状

`configuration.load()` 现在的顺序：

```
_BASE_IDENTITY + personality
→ 【硬约束】(constraints，原有)
→ 【长期记忆】(阶段 3 新增)        ← 本次插入点
→ 【项目背景】(工作区指令 kind='user')
→ 【当前会话工作区】/【绑定仓库】
```

为什么在约束**之后**：约束是「不许做什么」，措辞最硬、必须最先进入注意力；记忆是
「应该知道什么」，属于背景信息，放在它后面才不会抢走约束的语气。

渲染结果（三段都可为空，空则不出现标题）：

```
【长期记忆】
关于你（跨项目）：
- 回答尽量用中文
- （约定）提交信息统一用英文
关于当前项目：
- （已定）用 SQLite 存本地数据
- 依赖用 uv 管理
（另有 2 条记忆因长度限制未展示，需要时可追问用户）

【当前进展】
- 摘要：把抽取链路改成后台任务……
- 未完成：接线 configuration；补测试
```

- 只有 `decision` / `convention` 带「（已定）/（约定）」标记：它们需要被当成结论执行；
  偏好与事实加标记只会制造噪音。
- 省略条数写进 prompt 本身，而不只是 trace。模型不知道「还有别的」时会一口咬定
  「你没告诉过我」。

---

# 3. 预算、开关与检索策略

| 参数 | 默认 | 环境变量 |
| --- | --- | --- |
| 用户级预算 | 400 字符 | `EDITH_MEMORY_BUDGET_USER` |
| 项目级预算 | 1200 字符 | `EDITH_MEMORY_BUDGET_WORKSPACE` |
| 会话段预算 | 800 字符 | `EDITH_MEMORY_BUDGET_SESSION` |
| 零命中兜底条数 | 3（0 = 关） | `EDITH_MEMORY_RECALL_FALLBACK` |
| 注入总开关 | 开 | `EDITH_MEMORY_INJECT_ENABLED=0` 关 |

注入开关与抽取开关（`EDITH_MEMORY_EXTRACTION_ENABLED`）**刻意分开**：排查
「模型被记忆带偏了」和「抽取抽错了」是两件事，一个开关关不掉另一个。

策略：

1. **用户级全量**。跨项目的个人偏好数量少，且「总是该生效」，检索反而会漏
   （说「装个依赖」时不该漏掉「回答用中文」）。按 `priority DESC, updated_at DESC`。
2. **项目级检索**。先算与当前用户输入的字面交集（英文词 + 中文二元组），命中数
   为 0 的行**不进注入**——这正是「无关记忆因 id 小/时间早而长期占位」的老问题。
3. **零命中兜底**。一条都不命中时，按 `priority` 取 top-K 兜底，并在 trace 里
   写 `memory.recall.fallback=true`。兜底的理由是漏召的代价更大（模型在一个有
   约定的项目里从零猜），但兜底必须可见，否则没人会去调关键词表。
4. **不引入向量检索**。embedding 要额外一次网络调用 + 一个索引存储，收益在记忆
   条数到几百以上才明显。接缝留在 `MemoryRecallSource`，换实现不必改执行层。

---

# 4. 阶段 3 才暴露出来的两个坑

## 4.1 旧表 `kind='auto'` 会被注入两遍

阶段 1 的迁移明确「**不删不改源表**」（`memory/migrate.py`），所以 `project_memories`
里 `kind='auto'` 的行在迁移后依然存在。如果这一阶段只把 `load_injectable` 换成
`recall` 而没有一起改，同一批内容会从新表、旧表各注入一次——模型会当成两条独立约定。

处理：`memory_recall is not None` 时只读 `load_instruction`（`kind='user'`）。
`load_injectable` 保留给 `memory_recall is None` 的老路径（单测、降级），
行为与阶段 2 逐字节一致，trace 里用 `workspace.memory.source = instruction|legacy` 区分。

## 4.2 会话段的取数失败不能连带召回失败

摘要（`session_summaries`）与计划（`run_plans`）都是辅助信息，读失败只丢那一段。
`_render_session` 对两个来源各自包了 `try/except`，失败打 warning 后继续——
否则一次表结构异常会让整个 run 的记忆注入消失，而现象只是「模型好像忘事了」。

---

# 5. 验证

自动化：`tests/test_memory_recall.py`（12 个用例）

| 用例 | 锁住的行为 |
| --- | --- |
| `test_user_memories_always_injected` | 用户级不检索、全量注入 |
| `test_other_users_and_workspaces_do_not_leak` | 用户/工作区隔离 |
| `test_workspace_candidates_rank_by_hit_not_by_id` | 高优先级但零命中的记忆不占位 |
| `test_workspace_fallback_is_visible_and_capped` | 兜底可见、受条数上限约束 |
| `test_candidate_is_never_injected` | 待确认记忆不改变行为 |
| `test_budget_truncation_reports_omitted` | 截断条数写进 prompt |
| `test_decision_and_convention_carry_a_tag` | 只有决策/约定带来源标记 |
| `test_session_section_uses_summary_and_pending_items` | 已完成计划项不重复注入 |
| `test_session_read_failure_does_not_break_recall` | 会话段失败不连带失败 |

全量回归：`982 passed, 1 skipped`（含既有 run / 抽取 / 管理接口用例）。

手工核对（跑一次真实对话后）：

```powershell
Select-String -Path d:/agent/ethos-desktop/desktop/start.log -Pattern 'memory_recall_truncated|memory.recall'
```

trace 里 `prepare.memory.recall` 的 metadata 有
`injected / omitted / byScope / byCategory`，零命中兜底时额外有 `fallback: true`。

---

# 6. 仍未做

- **向量检索 / 相关性排序**：目前是字面命中 + priority。中文二元组的召回率足够
  支撑几十条记忆，到几百条时再谈。
- **记忆模式设置项**（自动 / 仅手动 / 关闭）与预算的界面配置：只有环境变量。
- **冲突与生命周期**（阶段 4）：`superseded_by` 已在表里，但「新事实与旧事实矛盾时
  自动取代」仍只在抽取侧按 Judge 的 `contradicts` 处理，用户侧没有冲突待确认列表。
- **评测集**（阶段 5）：召回命中率、注入 token 量还没有量化基线。
