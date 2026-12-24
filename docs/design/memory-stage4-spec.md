# 记忆系统 · 阶段 4：冲突与生命周期

前置：`memory-system.md` §阶段 4、`memory-stage2-spec.md`（抽取 + candidate）、
`memory-stage3-spec.md`（召回与注入）。

验收（来自总体设计）：

> 用户新偏好可覆盖旧偏好；不同工作区决策互不覆盖；不确定项停在 candidate 不注入。

第三条阶段 2/3 已经满足（candidate 不参与注入），本文补的是前两条里**真实缺失的那一半**。

---

# 0. 先核实现状：哪些已经做了

| 能力 | 阶段 2 结束时的状态 |
| --- | --- |
| 同内容去重 | ✅ `memories_active_text_index` / `memories_candidate_text_index` |
| 高置信矛盾 → 直接取代 | ✅ `extraction._persist`：`status==active && action==contradicts` 时 `supersede` |
| 低置信矛盾 → candidate | ⚠️ **能落 candidate，但 `contradicts_id` 被丢掉了** |
| 用户确认候选 | ⚠️ `promote` 只处理「同内容」冲突，内容不同的矛盾确认后两条并存 |
| 取代的作用域 | ❌ 任意两条都能互相取代，跨工作区也会覆盖 |

所以本阶段要解决的核心不是「再加一个冲突表」，而是**让已经判定过的矛盾信息活到用户确认那一刻**。

---

# 1. 改动清单

| 项 | 文件 | 内容 |
| --- | --- | --- |
| 列 | `memory/schema.py` | `memories.contradicts_id`（`_migrate` 幂等 `ALTER TABLE`） |
| 写入 | `store.add(..., contradicts_id=)` | 校验：同 user、同 `(scope, scope_id)`、目标仍 active；不合法**丢指针不丢记忆** |
| 取代 | `store.promote()` | 先取代「同内容 active」+「`contradicts_id` 指向的 active」，再提升，同一事务 |
| 取代 | `store.supersede()` | WHERE 里加 `scope/scope_id`：跨作用域一律不取代 |
| 抽取 | `extraction._persist()` | `action=contradicts` 时把 `contradicts_id` 一起落库 |
| 契约 | `types.py` | `MemoryItemResponse.contradictsId`、`MemoryDetailResponse.supersedes{id,content}`、`MemoryCreateRequest.contradictsId` |
| HTTP | `http.py` | `_detail()` 统一解析「确认后会取代谁」，只对 candidate 生效 |
| 前端 | `type.ts` / `memory-detail.tsx` | 候选详情顶部显示「确认后将取代 #N 内容」，并说明旧行不会消失 |

没有新建 `memory_conflicts` 表。总体设计写的是「留到阶段 4 再建，先用 `superseded_by` + `status` 表达」，
实际落下来这个指针只有一个消费者（确认动作），单列足够；多一张表反而要维护两边的一致性。

---

# 2. 两个决定及理由

## 2.1 指针不合法时丢指针，不丢记忆

`store._resolve_contradiction()` 在写入前校验目标（存在 / 同 user / 同作用域 / 仍 active），
任何一条不满足就把它置为 `None` 并打一行 `memory_contradicts_dropped`。

理由是不对称的代价：丢了指针，用户确认时看到的是「两条并存」，可以自己删掉一条；
如果为了保住指针而让整条写入失败，这条新记忆就**根本不存在**了——用户说过的话被系统静默吞掉，
而界面上没有任何痕迹。前者可补，后者不可补。

## 2.2 取代必须同作用域

`supersede()` 和 `promote()` 的 UPDATE 都带 `scope = ? AND scope_id = ?`。

「我用 pnpm」和「这个仓库用 npm」并不矛盾——用户级偏好与项目约定是两层事实，
可以同时成立。允许跨作用域取代的直接后果是：某次项目里的一句「这次用 npm 装吧」，
会把用户自己的全局偏好顶掉，而那条偏好此后在任何项目里都不再出现。
这类事故在界面上完全看不出来，只会表现为「我明明设置过」。

跨作用域的真实冲突（用户级说用 pnpm、项目级说用 npm）**留着两条**，由人决定。
这不是未做项，是刻意的：模型不该替用户裁决「个人习惯」与「项目规定」谁优先。

---

# 3. 确认候选时的执行顺序

`promote()` 一个事务内完成：

```
1. 取候选行（必须仍是 candidate）
2. 找出要取代的目标：
   a. 同 (scope, scope_id) 且内容相同的 active 行   ← 唯一索引要求，不取代就插不进去
   b. 候选自己的 contradicts_id（仍 active 且同作用域）
3. 对每个目标：status=superseded, superseded_by=候选 id
4. 候选：status=active
5. 一次 commit
```

顺序不能反。先提升候选会撞上 `memories_active_text_index`（同内容 active 已存在），
而调用方看到的只是「确认失败」。先提交一半则会出现「旧行已失效、新行未生效」的窗口，
期间任何一次召回都拿不到这条事实。

---

# 4. 验证

`tests/test_memory_lifecycle.py`（8 个用例）：

| 用例 | 锁住的行为 |
| --- | --- |
| `test_promote_supersedes_contradicted_memory` | 确认候选 → 旧行 superseded 且 `superseded_by` 指向新行 |
| `test_contradiction_pointer_dropped_across_scopes` | 跨作用域的矛盾指针在写入时被丢弃，项目约定仍 active |
| `test_supersede_rejects_cross_workspace` | 两个工作区之间不互相取代 |
| `test_supersede_within_scope_links_successor` | 同作用域取代会写入继任链接 |
| `test_supersede_missing_target_is_noop` | 目标不存在时不产生悬空链接 |
| `test_low_confidence_contradiction_keeps_pointer` | 0.6 的矛盾落 candidate 且带指针，旧行不受影响 |
| `test_high_confidence_contradiction_replaces_immediately` | 0.95 的矛盾立即取代（阶段 2 行为不回退） |
| `test_confirm_exposes_supersedes_in_detail` | 详情契约：`contradictsId` + `supersedes`，确认后 `supersedes` 变 null |

全量回归：`990 passed, 1 skipped`。

手工验收（界面）：

1. 记忆页手动新增一条 `依赖用 npm`（生效中）。
2. 新对话里说一句明确的翻案：`以后依赖改用 yarn，不要再用 npm 了`。
3. 若 Judge 给高置信 → 旧的直接变「已取代」；若给低置信 → 「待确认」里出现一条，
   打开详情能看到「确认后将取代 #N 依赖用 npm」。
4. 点「确认生效」→ 旧条进入「已失效」，「全部」里能看到它的状态是已取代。

---

# 5. 仍未做

- **归档（archived）没有入口**：`store.archive()` 与状态词都在，但没有 HTTP/UI。
  它与「撤销」的区别是语义（「曾经有效，只是现在不注入」vs「记错了，作废」），
  等有整理需求时再加按钮，现在加只会让用户面对两个看不懂的删除。
- **冲突的批量处理**：待确认列表目前一条条确认，没有「全部确认」。
- **冲突置信度的人工修正**：用户确认时不回写 `confidence`，所以「我确认过」这件事
  在数据里看不出来——只有 `status=active`。要区分「模型有把握」与「用户拍板」，
  需要再加一列，属于阶段 5 的评测范围。
- **评测集**：冲突处理的准确率仍然没有量化基线。
