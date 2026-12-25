# ETHOS Agent 执行能力：长期问题清单

这是一份**登记表**，不是设计稿。它的作用是让同一问题不被反复分析，也不让未经验证的推测被当成工程事实。

- 维护方式：新增问题先登记（状态 `待取证`），调查完成后补证据与结论，改造完成后补验收结果。
- 数据来源优先级：`traces` / `trace_steps` 结构化字段 > 工具调用日志 > 复盘文档推断。
- 每个条目必须写**证据等级**（见 §5），没有证据的条目只能是 `待取证`。

---

## 1. 两个衡量目标

| 目标 | 含义 | 反面 |
|---|---|---|
| **准确性** | 正确理解任务、选对工具、执行到位、验证结果 | 误操作、漏步骤、错误判定完成、上下文丢失 |
| **执行速度** | 不牺牲质量地减少无效模型调用、工具调用、进程启动、重复读写与等待 | 靠跳过验证或减少思考换来的"快" |

**硬约束：任何性能优化都必须设置质量不退化的门槛。** 指标下降不是目标，指标下降且质量不降才是。

## 2. 六个通用优化方向

| 方向 | 核心问题 | 典型优化 |
|---|---|---|
| 任务理解与规划 | 是否正确理解目标、拆解步骤 | 任务约束、计划质量、动态调整 |
| 工具选择与执行 | 是否选对工具、避免低效调用 | 工具描述、渐进式加载、批量操作 |
| 文件与代码操作 | 是否高效准确读写代码 | read/edit/write/search、增量修改 |
| 上下文管理 | 是否丢信息、重复携带历史 | 压缩、摘要、关键信息保留 |
| 执行调度 | 是否有无效等待、重复构建 | 后台任务、并行、增量验证 |
| 结果验证与恢复 | 是否真完成、失败能否恢复 | 验收机制、证据校验、重试回滚 |

方向之间会互相抵消：压缩过度伤准确性，并行判断错伤结果。**任何单方向优化都要检查是否拖累其他方向。**

## 3. 每项优化必须过的四道判断

1. 问题是否普遍存在（不只在一个任务样本上出现）？
2. 是否有数据支撑（trace / 工具分布 / 耗时 / 失败原因）？
3. 是否存在准确性风险（会不会跳过验证、丢信息）？
4. 是否有可复现的验收（测试集 / 对照实验 / 端到端任务）？

## 4. 问题清单

状态取值：`待取证` / `已取证·待改造` / `已改造·待验收` / `已验收` / `暂缓`。

| # | 方向 | 问题 | 证据来源 | 影响范围 | 准确性风险 | 性能影响 | 优先级 | 状态 | 调查文档 |
|---|---|---|---|---|---|---|---|---|---|
| 1 | 工具选择 / 文件操作 | 用 `python - <<EOF` heredoc 做「读-替换-写回」，而不走 `sandbox_edit_file` | 三条 trace 横切：花房 36 条 / 312.4s、`50c165b4` 87 条 / 1667.0s、`85070560` 12 条 / 51.1s；**M0 实测（2026-12-14）：27 工具 1 次 + 71 工具单处 3 次 + 71 工具三处 4 次，全部选 `edit_file`（批量 `edits`）；C3（2026-12-18）：两文件各两处 + 真实 unittest，3/3 有效样本选 `edit_file`，`shell_edit=0`** | 历史跨三类任务；当前受控任务（单/多文件、多编辑点、构建验证）均不复现 | 中：heredoc 无唯一性校验，`str.replace` 可误改多处或静默改不到 | 单条 6–38s（含 srt 启动），合计约 2030s | P1 | **已实测（M0-A/B/C1/C2/C3 共 15/15 全 A）·暂不改造**；剩余变量：历史运行时是否真正暴露过 `edit_file`、技能注入/前序上下文影响 | `investigations/shell-write-overhead.md` §8.6 |
| 2 | 文件与代码操作 | 全量重写文件（51 次 / 352KB / 均值 6.9KB / 峰值 32.4KB） | 花房 trace `sandbox_write_file` 51 次 | 长任务 | 低（结果正确） | 中：每次整篇重写进入下一轮 prompt，是上下文从 10 万涨到 33 万的主因之一 | P1 | 已取证·待改造 | 同上 §6 |
| 3 | 上下文管理 | 周期性压缩不触发，仅撞 `0.8×window` 红线才压 | 全库 52 个有 token 的 run：越线 3 个且全部 0 次压缩，可省 input 61M；12-23 花房 run `6dd1d790`：224 轮 `llm_call`，上下文 2.6 万→30 万 token 线性增长、0 次压缩，单 run input 合计 3800 万 token | 少数长任务，但占全库 input 的 **78.7%** | 中：过度压缩会丢任务目标与已完成步骤 | 高：3 个 run 合计 176.7M input | P1 | **已改造·待验收**（2026-12-24：run 内压缩新增 0.3 软触发线 + 20 轮冷却，0.8 硬线语义不变；`test_inline_compact.py` 14 passed、相关回归 117+60 passed；真实任务 A/B 未跑，收益待实测） | 本文 §9.4 |
| 4 | 工具选择 | 同参浏览器快照重复（22 次里 19 次） | `85070560` trace；12-03 复盘 §5.2 | 浏览器类任务 | 低（不可用只读缓存，会拿过期 ref） | 低 | P2 | 已取证·暂缓 | — |
| 5 | 结果验证 | 验证粒度过细（46 次开同一页面、31 次全量构建） | 花房 trace；11-30 复盘 §3.2 | 长任务 | 中：合并验证会削弱"看结果"的证据链 | 高 | P2 | 已取证·暂缓 | — |
| 6 | 执行调度 | 命令内 `sleep` 盲等 | 花房 44 条；`85070560` 10 条 | 需等待服务就绪的任务 | 低 | 中：花房累计 625.7s | P1 | 已改造·待验收（提示 + 服务端 wait；采纳率未验证） | 12-03 复盘 |
| 7 | 任务理解与规划 | 计划停更 | 花房 323 轮仅 2 次 `plan_update` | 长任务 | 中 | 中 | P1 | 已改造·待验收（计划心跳 4 轮 + 收尾闸门） | 11-30 复盘 §3.2 |
| 8 | 执行调度 | 单轮单工具，`asyncio.gather` 并发分支几乎不触发 | 319/323 轮仅 1 个调用 | 长任务 | **高**：并发依赖判断错误会破坏结果 | 中 | 暂缓 | 暂缓（风险与收益不匹配） | — |
| 9 | 可观测性 | trace 无法回答"这条命令到底改了什么" | `input_digest` 对长参数截断成 `…(sha256:…, len=N)`：花房 60/143、`50c165b4` 137/161 被截断 | 所有复盘 | —（影响结论可靠性本身） | — | P1 | 已取证·待改造 | `investigations/shell-write-overhead.md` §4 |
| 10 | 执行可靠性 | 首轮并行工具调用触发沙箱创建竞态，整轮 run 被熔断为 `error` | `sandbox/service.py:121-136` 先查后插无事务；C2 采集期间 **11/15 次尝试**死于 `UNIQUE constraint failed: user_sandboxes.user_id, user_sandboxes.session_id` → `tool_circuit_breaker` | 多文件并行读取、首轮即发多工具的任务 | **高**：任务直接失败，且 trace 的 error 步骤为空（只能从后端日志定位） | 高：每次作废整段 run | **P1** | 已改造·待验收（2026-12-18：`service.py` 改单条原子 upsert + 8 路并发回归；C3 3/3 未再触发） | 主清单 #10 |
| 11 | 结果验证 / 工具选择 | `run_shell` 退出码未纳入计划证据核验（`plan_update` 命令证据只认 `sandbox_run_command`） | C3 3 次有效样本：`run_shell` 返回 `{"exitCode":0}` 且 status=ok，`plan_update {"expect_exit_code":0}` 被拒「本轮命令退出码：无」（样本 1/3 后端日志 `plan_update_partial`，样本 2 继续改用 `sandbox_run_command` 后才通过）；源码 `run_plan.py:118,225-236`；最小函数复现：run_shell fact → 拒绝，sandbox_run_command fact → 通过 | 所有用 `run_shell` 执行构建/测试并维护计划的任务 | 中：成功被当失败导致重复验证；且 `_is_successful`（L106）对 `run_shell` 非零退出未判失败，可能把失败当成功 | 高：每次重复 shell 冷启动 60–160s（C3 每样本多跑 1–2 次测试） | **P1** | **已完成·验收通过**（2026-12-19：单测 48 passed；计划工具相关 54 passed；C3 离线回放通过；Agent 端到端验证 1 次测试执行后成功推进计划；未改 Shell 执行器、Prompt 和实验运行器） | 本文 §9.1 |
| 12 | 执行调度 / 工具执行 | shell 密集任务被 ASRT 每命令启动成本放大：云上花房 12-19 run 墙钟 153m37s，其中 `run_shell` 63 次 137m50s（89.7%），LLM 仅 13m12s | trace `080b8981`：65 条 shell 审计全部 `backend=asrt`，`run_shell` 均值 131.3s/中位 115.2s；`echo hello` 137.3s；33 条浏览器/构建/截图命令合计 6112s（101.9m）；7 条 timeout 合计 1963s（32.7m） | 所有在 Windows + ASRT 上做构建/截图/环境检查的长任务 | 中：减少 shell 次数若靠跳过验证或强迫合并会伤证据链 | 极高：占本次 run 墙钟 89.7%；相比旧 run 命令均值 10.6s→131.3s | **P1** | 已验收（2026-12-20：① 根因改造 `sandbox/asrt_session.py` 长驻会话复用：同策略前台命令共用一个 srt 进程，探针实测首条 162.5s、后续 1.0–1.4s；真实任务准对照 `SRT spawns` 23→1、shell 累计 1657.7→388.3s、墙钟 1784→501s（-71.9%），质量门槛通过；开关 `ETHOS_ASRT_SESSION_REUSE=0` 可回退；② `VERIFY_TIMEOUT_SECONDS` 120→300；③ 批量提示文案同步改为"减少往返"并保留 `ETHOS_SHELL_BATCH_HINT` 开关；详见 §9.3） | 本文 §9.3、`investigations/windows-srt-per-command-overhead.md` |
| 13 | 工具选择与执行 | 命令 `timeoutMs` 预算包含 ASRT 启动时间，短超时把秒级命令在启动阶段杀掉（exit 124） | 12-19 trace：`git clone --depth 1` 在 60.9s/61.0s 被 60s 超时杀掉；`echo probe-ok; env | grep` 121.1s timeout；`ls /; timeout 90 find` 121.2s timeout；`echo hello` 137.3s、`env | grep` 148.6s 说明启动成本已超 90/120s 预算 | 所有 foreground `run_shell` / `sandbox_run_command` / `git` 调用 | 低：只放宽等待，不放宽命令本身；非 ASRT 后端语义不变 | 高：避免无效重试与假失败（12-19 trace 中启动期被误杀的命令合计约 6–10 分钟，且诱发重试） | **P1** | **已完成·验收通过**（2026-12-20：`local.py` 新增 `ASRT_STARTUP_GRACE_S=180`，仅 asrt 后端把启动宽限叠加在命令预算外；单测 50 passed+隔离测试 25 passed；真实 ASRT 验证 timeout=5s 的 `echo` 实际 68.9s 后 exit=0） | 本文 §9.2 |

## 5. 证据等级

| 等级 | 含义 | 例 |
|---|---|---|
| **确定** | 结构化字段直接给出，或源码可静态确认 | `trace_steps.name='sandbox_edit_file'` 计数为 0 |
| **推定** | 由截断参数的前缀 + 上下文规律推断，已抽样人工核对 | heredoc 条数（依赖前缀可见性，只能当**下限**） |
| **待实测** | 只能由新任务验证 | 当前模型是否仍倾向 heredoc |

## 6. 指标口径（避免统计数据打架）

| 口径 | 定义 | 已知陷阱 |
|---|---|---|
| 全库 run 数 | `traces` 表行数 = 94 | — |
| 有 LLM 调用的 run | `trace_steps.type='llm_call'` 去重 = **53** | — |
| 有 token 的 run | `llm_call.metadata.tokens` 为整数 = **52** | **差 1 个：`96374add`**。该 run 仅 1 次 llm_call，两个候选模型都失败（`402 Insufficient Balance` / `403 insufficient_quota`），无完成即无 usage，故无 `tokens`。**统计 token 用 52，统计调用数/成功率用 53。** |
| 长任务 | `llm_call` 步数 ≥ 30 | 9 个 |
| 越线 | 单轮 `tokens` > `0.3 × context_window`（1M 窗口 → 30 万） | 3 个，全部 0 次压缩 |
| "shell 写内容" | 前缀含 `python - <<` 且可见片段含 `io.open`/`write_text`/`open(...,'w')`，或 `cat >`/`printf >`/`sed -i`/`tee` 指向具体文件 | **必须排除** `2>&1`、`>/dev/null`；`cp/mv/rm/mkdir` 属搬运，不算内容写入 |

## 7. 评测集（现状：4 个样本，缺 2 类）

| 类别 | 现有样本 | 状态 |
|---|---|---|
| 文件检索 | 2026-12-13 A/B 任务（Shell 超时链路梳理） | ✅ 有配对数据 |
| 多文件开发 | `50c165b4` | ✅ 有 trace |
| 长任务执行 | `e90252d2`（云上花房） | ✅ 有 trace |
| 环境操作 | `85070560` | ✅ 有 trace |
| **代码修改** | 无 | ❌ 缺（验证 #1 必需） |
| **调试排障** | 无独立样本（花房含排障片段） | ❌ 缺 |

## 8. 当前优先级

| 优先级 | 方向 | 决策 |
|---|---|---|
| 已排除 | 工具规模（工具过载） | M0-B：71 工具（`tools_tokens` 17955 > 花房的 16621）下 3/3 仍选 `edit_file` → **假说否定，关闭**，不要据此改工具暴露策略 |
| 已排除 | 单文件多处修改 | M0-C1：71 工具 + 三处修改，4/4 有效样本选 `edit_file`（批量 `edits`，`replacements: 3`）→ 关闭 |
| 已排除 | 跨文件修改 | M0-C2：两文件各两处，4 个有效样本全选 `edit_file`（**注意条件漂移：72 工具**）→ 关闭 |
| 已排除 | 构建验证 | M0-C3（2026-12-18）：两文件各两处 + 真实 `unittest`，3/3 有效样本选 `edit_file`（2 次/样本，`shell_edit=0`），工具 72 个、sha `0c28aa82…` → 关闭 |
| 已验收 | `plan_update` 证据核验（#11） | 已完成·验收通过（2026-12-19 关闭）：`run_shell` 退出码已纳入计划证据核验，证据未知/非零不再算成功；详见 §9.1 |
| P1 | shell 写文件 / 工具选择 | M0-A/B/C1/C2/C3 共 15/15 全为 A，暂不改 Prompt 与执行引擎；剩余变量只剩"历史运行时是否存在 `edit_file`"与技能注入/前序上下文 |
| P1 | Shell 启动成本与重复只读调用 | C3 实测 ASRT 单次 shell 冷启动 60–160s；12-19 花房 trace（#12）63 次 `run_shell` 137m50s / 墙钟 153m37s，浏览器/构建/截图 33 次 101.9m；2026-12-20 已实现 ASRT 长驻会话复用（`asrt_session.py`，实测后续命令 1.0–1.4s，见 §9.3），批量提示收益另待 A/B |
| 已验收 | 命令超时预算剥离 ASRT 启动成本（#13） | 2026-12-20 完成：真实 ASRT 下 5s 预算的 `echo` 68.9s 后 exit=0；见 §9.2 |
| 已改造·待验收 | 上下文周期压缩（#3） | 2026-12-24：run 内压缩加 0.3 软触发线（`INLINE_COMPACT_SOFT_RATIO`）+ 20 轮冷却，0.8 硬线不变；单测与回归通过，收益与质量门槛待真实任务对照（见 §9.4） |
| P1 | 全量文件重写 | 先确认 `edit_file` 实际使用与能力 |
| P1 | trace 可诊断性（截断） | 与 M0 同源：本次靠运行时插桩才拿到工具清单，trace 自己给不出；C3 发现 `output_digest` 截断也会让下游解析/证据字段失真 |
| P2 | 重复浏览器快照 | 后续研究 |
| P2 | 构建与验证粒度 | 后续研究 |
| 暂缓 | 多工具并发调度 | 风险较高，暂不动 |

**顺序约束：先解决工具选择是否正确，再优化上下文管理。不要为了降低指标，让 Agent 失去完成任务所需的能力。**

---

## 9. 已登记问题的分层证据

### 9.1 #11 `plan_update` 证据核验不识别 `run_shell`

**现象（C3，2026-12-18）**：模型用 `run_shell` 执行 `python -m unittest demo_a demo_b -v` 成功（结果 `{"exitCode": 0, "stdout": "", "stderr": "... OK"}`），随后 `plan_update` 用 `{"expect_exit_code": 0}` 标记测试步骤完成，被拒：
`证据核验未通过：没有找到退出码为 0 的成功命令（本轮命令退出码：无）`。模型改调 `sandbox_run_command` 执行同一测试后，同一证据才通过。3 个样本中测试被重复执行 2–3 次（样本 1：`run_shell` seq26/30 → `plan_update` seq32 被拒 → `sandbox_run_command` seq34 → `plan_update` seq36 通过；样本 3 同型 seq29/31/33/35；样本 2 在 plan 前直接调用了 `sandbox_run_command`，测试仍跑了 2 次）。

**分层结论**：
- **第一层（Shell 结果传递）：正常。** `run_shell` 与 `sandbox_run_command` 共用 `sandbox/tools.py:_op_run_shell`，真实结果都带 camelCase `exitCode`（C3 3/3 样本、`tests/test_run_plan.py:116` 同口径）。不应改 Shell 执行器。
- **第二层（计划工具消费证据）：缺陷。** `run_plan.py:118` 只定义 `_RUN_COMMAND = "sandbox_run_command"`：
  - `resolve_evidence` 的 `expect_exit_code` 分支（L225-236）只筛 `name == "sandbox_run_command"`，`run_shell` 被完全忽略；诊断信息遍历同一过滤集合，所以显示「本轮命令退出码：无」而不是实际存在的 0。
  - `_is_successful`（L106）只对 `sandbox_run_command` 检查非零退出；`run_shell` 返回 `exitCode: 1` 仍被判为成功（可能导致失败命令作为完成证据）。

**最小独立验证（不跑模型，直接调用 `resolve_evidence` / `_is_successful`，输入取自 C3 真实结果）**：
- `run_shell` + `{"exitCode":0}` + `{"expect_exit_code":0}` → `(None, ['没有找到退出码为 0 的成功命令（本轮命令退出码：无）'])`
- `sandbox_run_command` + `{"exitCode":0}` → 通过，`tool_call_ids=[...]`
- `run_shell` + `{"exitCode":1}` → `_is_successful=True`；`sandbox_run_command` + `{"exitCode":1}` → `False`

**改造（2026-12-18 已实施，最小改动，`run_plan.py`）**：
- 引入 `_COMMAND_TOOLS = frozenset({"sandbox_run_command", "run_shell"})` 与 `_is_command_fact()`，`_is_successful()`、`resolve_evidence()` 的命令候选筛选与诊断信息统一使用同一集合；
- `_exit_code()` 只接受整数（排除 `bool`），缺失/非数字/无法解析返回 `None`；`_is_successful()` 对命令类要求 `_exit_code(data) == 0`，**退出码未知不等于成功**；
- 诊断信息保留 `本轮命令退出码：[...]` 并追加 `本轮命令：<tool>(<command>) exitCode=<n|未知>`，可区分两种命令工具与失败原因；
- 回归测试（`tests/test_run_plan.py`）：覆盖 `run_shell`/`sandbox_run_command` 的 exitCode 0 / 1、两工具混用、无命令记录伪造退出码证据、exitCode 缺失/`null`/字符串/`true`/非法 JSON/后台 job 结果，共 48 passed（与 `test_plan_tool.py` 合计 54 passed）。

**验收结果**：
- C3 真实结果离线回放：原来被拒的 `run_shell + {"exitCode":0}` 现在通过（样本 1 解析到 `run_shell#seq26`/`seq30`，无需 `sandbox_run_command`）；`run_shell + {"exitCode":1}` 由 `_is_successful=True` 变为 `False`，`expect_exit_code` 与 `tool` 证据均被拒；`sandbox_run_command` 原有行为不回退；失败诊断显示 `run_shell(...) exitCode=1`。
- 小型 Agent 验证（C3 任务各 1 次）：
  - 第 1 轮（tag `c3fix`）：1 次 `run_shell` unittest exit=0，文件 4/4 匹配，trace=ok；该轮模型未调用 `plan_update`；
  - 第 2 轮（tag `c3fix2`）：1 次 `run_shell` unittest exit=0 → `plan_update {"expect_exit_code": 0}` 直接通过（revision 3→4，done 5/5），后端无 `plan_update_partial/rejected`；同一测试不再重复执行。
- 证据：`d:/agent/m0-edit-choice/out/evidence-c3fix-1.json`、`evidence-c3fix2-1.json`。

**验收结论（2026-12-19）：已完成·验收通过，关闭 #11。**

| 验收层级 | 结果 | 说明 |
|---|---|---|
| 单元测试 | 48 passed | `tests/test_run_plan.py`，覆盖退出码 0/1、混用、缺失/无法解析、后台 job 结果 |
| 计划工具相关测试 | 54 passed | 连同 `tests/test_plan_tool.py` |
| C3 离线回放 | 通过 | 历史 `run_shell` 成功证据正确识别；非零退出被拒 |
| Agent 端到端验证 | 通过 | 一次测试执行后 `plan_update` 直接推进（revision 3→4） |
| 回归检查 | 通过 | `sandbox_run_command` 原有行为未回退 |

改动范围：`backend-py/src/edith_backend/internal/agentrun/run_plan.py` + `backend-py/tests/test_run_plan.py`；未修改 Shell 执行器、Prompt 和实验运行器。

**后续观察项（不扩大本次修复范围）**：后台命令的证据链尚未端到端验证——前台命令有明确 `exitCode`，可作为完成证据；后台启动成功（`runInBackground` 返回 job 信息）不等于任务成功；后台等待/最终 job 状态与退出码的证据链需要单独验证；超时、取消或缺少最终结果不能当作 `exitCode 0`。

### 9.2 #13 命令超时预算包含 ASRT 启动成本（2026-12-20）

**现象（12-19 花房 trace `080b8981`）**：`run_shell` 63 次累计 137m50s，占墙钟 153m37s 的 89.7%；其中 7 条 timeout 合计 1963s，包括：
- `git clone --depth 1 ...` 在 60.9s / 61.0s 被 60s 超时杀掉（`git` 工具默认 60s）；
- `echo probe-ok; env | grep ...` 121.1s timeout、`ls /; timeout 90 find ...` 121.2s timeout、`cd "$PWD"; pwd; cat .env ...` 94.3s timeout；
- 同期 `echo hello` 137.3s、`env | grep ...` 148.6s，说明当前 ASRT 启动成本已达 115–150s，超过 90/120s 的命令预算。

**根因**：`local.py` 的 `asyncio.wait_for(proc.communicate(), timeout=timeout)` 把 srt 启动初始化也计入命令预算；工具层虽有 90s 下限与 180s 默认值（写死按 68s 估算），但调用方传 90–120s 时仍会在命令真正开始前被 kill。

**改动（2026-12-20）**：
- `sandbox/local.py`：新增 `ASRT_STARTUP_GRACE_S = 180.0` 与 `_effective_timeout()`；仅当 `exec_plan.backend == "asrt"` 时前台等待 = 命令预算 + 启动宽限；超时错误信息说明已包含宽限；host 后端语义不变（现有毫秒级超时测试不受影响）。`git` 等复用 `commands.run` 的路径一并受益。
- `sandbox/tools.py`：修正超时注释与 `timeoutMs` 描述（明确超时只约束命令本身、启动宽限由运行时叠加，并提示合并多条小检查）。
- `tests/test_local_sandbox.py`：新增 `_effective_timeout` 纯函数测试、ASRT 假计划下“启动+命令超过 timeout 但未超过 timeout+宽限”应正常完成、真正超出后报 124 且错误含“宽限”。

**验收**：
- 单测：`test_local_sandbox.py` + `test_run_shell_tool.py` 50 passed, 1 skipped；`test_isolation.py` + `test_isolation_audit.py` 25 passed。
- 真实 ASRT 验证（2026-12-20）：`backend=asrt`，`commands.run("echo timeout-grace-ok", timeout=5)` 实际耗时 **68.9s**、`exit=0`、输出 `timeout-grace-ok`；修复前该调用会在 5s 时被误杀为 exit 124。临时验证文件已清理。
- 待验收（#12）：`run_shell` 主描述已加入合并小检查/批量验证提示（不强迫、不跳过验证）；是否减少 shell 次数与总耗时需 A/B 对照（不能只看单次 run）。

### 9.3 #12 ASRT 长驻会话复用（2026-12-20，根因改造）

**根因**：Windows 上 ASRT 的 session 初始化（wfp verify + ACL + 代理）由每个 `srt` 进程支付一次，实测 115–150s（12-19 trace `echo hello` 137.3s；12-20 本机探针 130.1s / 131.0s / 131.9s）。ETHOS 每次前台 `commands.run` 都新起一个 `srt` 进程，于是 63 次 shell = 63 次初始化 = 137m50s。上游 `srt` 没有长驻/复用 CLI 模式，但初始化只发生在 `srt` 启动时、`cleanupAfterCommand()` 只在它退出时调用——只要让一条 `srt` 进程里的 shell 活过多条命令，启动成本就从「每命令一次」变成「每策略一次」。

**可行性实验（2026-12-20，真实 ASRT 0.0.83 / 本机）**：
- `bash -s` 从 stdin 读命令**不可行**：srt-win 的 `exec` 是两跳登录启动（`CreateProcessWithLogonW` 到 `srt-sandbox` 账户），子进程拿不到调用方 stdin（立即 EOF，bash rc=0 退出、无输出）——首次探针耗时 131.9s 后空退出。
- 改为**沙箱根下文件队列**（`.isolation-cmd/session-<uuid>/`，模型文件工具不可见）：一条 `srt` 进程跑常驻 bash watcher，轮询 `cmd` 标记 → `bash payload` 独立子进程 → 写 `out/err/rc` → `done`；取消写 `cancel`，停止写 `stop`。探针结果：会话就绪 130.5s；后续命令往返 **1.3–2.7s**；`whoami` 仍为 `srt-sandbox`；写 `allowWrite` 内成功、写 `C:\Windows\Temp` 被拒（Permission denied）；命令内 `cd` 不影响下一条；取消返回 rc=143 且会话仍可用；关闭后 `srt` rc=0。
- 实现过程中修复的两个真问题：① watcher 领取 `cmd` 时不能删 `cancel`（宿主可能已因极短预算写入取消，删了会丢超时信号）；② 轮询不能每轮 fork `sleep`（Windows 每次 fork 几十毫秒、空闲时变成每秒几十次进程创建），改用 `read -t -u 3` 零子进程等待。

**改动**：
- 新增 `sandbox/asrt_session.py`：`AsrtShellSession`（文件队列协议、超时/外部取消只杀当前子命令、就绪等待、关闭/清理）+ 进程级注册表（键 = owner/事件循环/沙箱根/策略指纹/策略版本/settings/shell；`LocalSandbox.kill()` 与 `atexit` 回收，空闲 15 分钟回收）。沙箱内 watcher 另带 30 分钟空闲自退出兜底（实测 `ab_run` 强杀后端会绕过 `atexit` 留下孤儿 srt 会话；watcher 自退出后 srt 才能走 `cleanupAfterCommand()`）。
- `sandbox/local.py`：`LocalCommands.run` 在 `asrt_session.can_reuse` 成立时走会话（前台、Win32、`backend=asrt`、无逐命令 `envs`、有 settings/shell），其余仍走一次性 `srt`（后台任务后续见 9.6；git 服务端注入环境、策略变化等语义不变）；会话启动失败回退一次性路径；`LocalSandbox.kill()` 额外关闭本会话全部 ASRT 会话。
- `isolation/manager.py`：`ExecPlan.settings_path` 暴露 settings 路径供会话复用。
- `isolation/capabilities.py`：`VERIFY_TIMEOUT_SECONDS` 120 → 300。依据：12-19 实测启动已到 115–150s，12-20 本机 `verify_asrt()` 因 130s 启动在 120s 超时被误判不可用（fail-closed 会让整个会话拒绝执行 shell）；300s 给实测上界 2 倍余量，真卡死（600s）仍会判失败。
- 开关：`ETHOS_ASRT_SESSION_REUSE=0/false/off/no` 关闭复用（全部回退一次性 srt）；默认开启。
- 测试：`tests/test_asrt_session.py` 4 条——门控纯函数；宿主 bash 上的会话协议（多条命令/退出码/`cd` 不跨命令/超时取消后会话存活/外部取消后会话存活/关闭清理）；宿主失联时 watcher 空闲自退出；注册表按策略指纹复用、不同策略不复用、`close_owner` 回收。

**端到端验收（2026-12-20，真实 ASRT，经 `LocalCommands.run`）**：
- 首条命令（含会话初始化）162.5s，`whoami`=`srt-sandbox`、cwd=`/home/user/work`；
- 第 2–5 条：1.41s / 1.23s / 1.01s / 1.04s；`exit 3` 保留为 rc=3；写 `C:\Windows\Temp` 仍被拒；命令内 `cd /c/Windows` 不泄漏到下一条；
- 超时：会话内 `sleep 20` 以 `timeout=1.0s` 在 **2.02s** 内返回 124，下一条 `echo after-timeout` 1.35s 成功且仍为 `srt-sandbox`（会话保留）；
- `LocalSandbox.kill()` 9.25s 关闭会话且无残留注册项；`test_asrt_session.py + test_local_sandbox.py` 41 passed, 1 skipped。

**真实任务准对照验证（2026-12-20，冻结任务 `ab_run.py`：梳理 Shell 超时参数处理链路）**：
- 条件：模型 `deepseek.v4.flash`，A 组快照（378 文件，摘要 `22bc6a4aafd7ea39…`，摘除 `sandbox_grep`），仅改代码版本（旧组 = 12-13 末次 A，改动前；新组 = 2026-12-20 会话复用默认开），同任务同模型；单组各一次，n=1，属「准对照」而非同时随机对照组。
- 结果（旧 A → 新 A）：`SRT 子进程启动` **23 → 1**；`run_shell` 次数 23 → 42；`shell 累计耗时` **1657.7s → 388.3s**（其中首条 251.6s = 能力验证 verify_asrt 约 130s + 会话启动约 120s，后续 41 条合计约 137s）；run 墙钟 **1784s → 501s（-71.9%）**；Token 1,188,653 → 1,779,404（+50%）；`llm_call` 28 → 37 轮。
- 质量门槛：两组 trace 均 `ok/completed`；最终回答在核心常量（`180_000` / `90_000` / `1_800_000`）、工具入口链路、`exit_code=124` 超时返回、新旧入口不一致点及关键行号上一致；新组额外尝试运行验证并如实标注缺依赖、结论为静态推导（未靠跳过验证换时间）。
- 解读与边界：单次运行行为有波动——新组每次 shell 变便宜后模型更愿意用 shell 探路（23→42 条、轮次/ token 上升），所以这组数据**只支持**「同一任务下 SRT 启动次数与 shell 累计耗时塌缩、墙钟下降 72%」，**不支持**「token 下降/命令数不变」的结论。首次命令仍付「verify_asrt 约 130s + 会话启动约 130s = 251.6s」（后续可评估把能力验证结果缓存或并入会话初始化）。产物：`d:/agent/ab-shell-timeout/reuse-on/`（`ab-A.json`、`compare-report.md`、`trace-old.json`、`trace-new.json`、`final-old.md`、`final-new.md`）。
- 附带修正：会话复用后 `run_shell` 的批量提示文案已同步改为「减少往返与输出截断成本」，不再声称"每条命令 1–2 分钟启动开销"（该前提只对回退的一次性路径成立）；`ETHOS_SHELL_BATCH_HINT` 开关保留。

**已知边界（如实记录）**：① 会话仍持有 srt-win session 与持久 ACL 直到关闭/空闲回收（与 ASRT 自身 ACL 跨会话保留的现状同量级，未新增权限）；② 会话内命令共享同一策略的网络/文件边界，策略指纹变化即不复用；③ 后台 `runInBackground=true` 在 9.6 已改为复用长驻会话（回退一次性 srt 仅用于非 asrt / 开不出会话 / 逐命令 `envs` 场景）；④ 逐命令 `envs` 不走会话（保持一次性语义）；⑤ 会话空闲轮询仍在沙箱内跑常驻 bash（约 0.2s/轮 `read -t`，零进程创建）；⑥ 后端首次 shell 仍要等 `verify_asrt` 约 130s；⑦ 复用后模型可能更愿意起多条 shell（单次 run 的 Token/调用数波动，窗口内需一起看质量门槛）。

### 9.4 #3 上下文周期压缩：run 内软触发线（2026-12-24）

**证据（确定，来自 `edith-v2.db`）**：
- 12-23 花房 run `6dd1d790`：`llm_call` 224 次，估算上下文从第 1 轮 26,367 token 线性涨到最后一轮 300,725 token，input 合计 **37,985,050 token**；`trace_steps` 中 `summary/inline_compact` 步骤 **0 条**。
- 同日下午 run `b0d867c1`：125 次 `llm_call`，29,637→296,583 token，input 合计 19,853,795 token，同样 0 次压缩。
- 原因：run 内压缩只挂在 `TOOL_CONTEXT_BUDGET_RATIO=0.8`（1M 窗口 → 预算约 80 万 token）的硬线上；对花房这种 20~30 万 token 的长任务永远够不到。而代码自己的注释与历史摘要触发线都写着「0.3 = 该压了」。`llm_call` 耗时只占墙钟 17.7%（637s/3592s），所以这项改动的主要收益是 **input token 成本**，对墙钟的预期收益有限。

**改动**（`backend-py/src/edith_backend/internal/agentrun/execution.py`）：
- 新增 `INLINE_COMPACT_SOFT_RATIO = 0.3`（与 `HISTORY_THRESHOLD_RATIO` 同口径，单测锁住二者相等）与 `INLINE_COMPACT_COOLDOWN_ROUNDS = 20`。
- 新增纯函数 `_inline_compact_trigger(estimated, budget, soft_budget, compacts_done, max_compacts, round_index, last_compact_round, cooldown_rounds)`：硬线 `>0.8×window` 行为与旧实现完全一致（不看冷却；次数用尽或压不动 → `context_budget_exhausted` 收尾）；软线 `>0.3×window` 且在冷却之外、次数未用尽 → 返回 `"soft"`。
- 循环内压缩调用点改用该函数；无论压缩成败都推进冷却起点（失败不每轮重试）；`_compact_in_memory` 新增 `trigger` 参数，写进摘要步骤 `metadata["trigger"]`（`soft`/`budget`），日志改为 `inline_compact trigger=... tokens_before/after`；`_run_meta` 增加 `inline_compacts`（仅 >0 时出现）。
- 顺带修复：预算在首轮 LLM 调用前就 break 时收尾层读未赋值的 `finish_reason` → `UnboundLocalError`（循环前补初值；软线让压缩路径更早被走到，这条潜在崩溃必须先修）。

**质量门槛（不牺牲准确性的设计）**：压缩仍是既有「整段替换成摘要」：指令留 `messages[0]`、摘要独立 system 条且保留 `plan_block`（计划状态不压掉）、最近窗口按 turn 对齐逐字节保留、孤立 tool 结果自检拒绝；失败/空摘要原样返回不改历史。次数上限仍为 `MAX_INLINE_COMPACTS = 3`。

**测试（可复现）**：`tests/test_inline_compact.py` 新增 6 条——软线口径与历史阈值一致、软线在 300k~800k 之间触发且严格大于、硬线优先且次数用尽返回 None、冷却轮数生效、`trigger` 参数透传、以及两条 `chat()` 循环级用例（首轮即越软线 → 以 `trigger="soft"` 触发压缩并正常 `completed`；越硬线且压缩失败 → `context_budget_exhausted`）。结果：`test_inline_compact.py` 14 passed；压缩/计划/用量/trace 相关回归 117 + 60 passed（host 后端，约 8s）。

**未验证边界（如实记录）**：① 真实任务 A/B 未跑——收益（input 降幅）与质量（是否因提前压缩丢失任务细节导致重复劳动）均待下次花房 run 实测，trace 里按 `summary/inline_compact.metadata.trigger` 与 `completion.metadata.inline_compacts` 统计；② 对 12-23 这类「收尾时才越 30 万」的 run，软线触发在最后 1 轮，本身几乎不省 token，收益体现在更长 run；③ 每次软压缩会使前缀缓存失效一次，若实测 `cached` 命中率明显下降，再评估抬高软线比例（如 0.4）或加大冷却。

### 9.5 跨任务性能守门（2026-12-24）

「不管什么任务都要有较好性能」不能靠单样本补丁，先要有一个对**所有任务同一口径**的健康度视图。
新增 `backend-py/scripts/perf_report.py`（只读记分卡）与 `tests/test_perf_report.py`：

- 统一口径（每条 run）：墙钟、`llm_call` 次数/耗时/占比、shell 工具次数/耗时/中位/首条/最长、`llm_call.metadata.tokens` 总和与峰值、`summary/inline_compact` 压缩次数与 `trigger` 分布、`sandbox_audit` 后端分布与 timeout。
- 四类告警：`asrt_session_reuse_ineffective`（shell≥5 且中位≥30s）、`first_shell_cold_start`（首条 shell≥60s）、`slow_shell_commands_dominate`（≥10 条慢命令且占 shell ≥80%、占墙钟 ≥50%）、`over_soft_context_without_compact`（单轮 >30 万 token 且 0 压缩）。
- 默认开关守卫（同文件测试）：ASRT 会话复用默认开、`ASRT_STARTUP_GRACE_S>0`、`VERIFY_TIMEOUT_SECONDS≥300`、`INLINE_COMPACT_SOFT_RATIO==HISTORY_THRESHOLD_RATIO`、run_shell 批量提示默认开、全局按名杀浏览器拦截名单非空——任何一项被改回关闭都会在单测阶段失败。
- 现有基线（2026-12-24，最近 12 条 run）：shell 18837s / llm 4114s；`#12` 生效后的 `6dd1d790` shell 中位 0.7s；剩余**通用固定成本** = 每会话首条 shell 冷启动 72–165s（ASRT 每会话一次；首次后端进程还要 `verify_asrt`）与后台任务仍走一次性 srt（`#12` 遗留）；**长任务大头**仍是模型侧构建/验证长命令（`#5`，需质量门槛）。这两块是下一轮通用优化的目标。

### 9.6 #12 遗留：后台任务接入 ASRT 长驻会话（2026-12-24）

**目标**：`runInBackground=true` 不再每条后台命令各起一次 `srt` 冷启动（约 65–150s/条），而是复用前台同一条长驻 ASRT 会话；同时不破坏后台进程台账的归属、存活、终止与清理语义。

**协议（`sandbox/asrt_session.py` watcher 扩展）**：
- 宿主在会话目录建 `bg/<id>/`（`payload` / `cwd` / `log`）后原子创建 `launch`；watcher 以子 shell 启动命令（输出直写日志文件），写 `pid`（msys）、`winpid`（Windows PID，经 `/proc/$!/winpid`）、`started`；子 shell 退出时把退出码写 `rc`。
- 终止：宿主写 `kill`，watcher 在**外循环与前台命令等待内循环**里都用 `taskkill //PID <winpid> //T //F`（非 win32 回退 `kill -KILL`）结束后台进程树并写 `killed`；因此前台命令执行期间也能停后台服务。
- 会话生命周期：后台任务运行期间宿主监控 task 每 2s 写 `$Q/hb`，watcher 收到才刷新空闲计时（30 分钟 IDLE 兜底仍保留：宿主崩溃后失联 → 自退出并 `bg_cleanup` 清理后台进程）；`_prune` 在有活跃后台任务（`rc`/`killed` 都未写）时不按 15 分钟空闲回收；同步关闭会话前先写 `kill` 等 `killed`，避免直接杀 srt 留下孤儿。

**台账/Job 语义（`sandbox/processes.py` + `jobs.py` + `sandbox/local.py`）**：
- `BackgroundProcess` 新增 `manager`（`""` legacy / `"asrt-session"`）与 `exit_path`（`rc` 文件）。会话托管条目的 pid 在 srt-sandbox 账户下，宿主**不再**对其做 `_inspect`/`terminate_verified`（同号可能是无关宿主进程）；存活/退出码看 `rc`/`killed`，终止走 `session_background_terminate()` 文件协议（fail-closed，超时不让杀）。legacy 宿主进程路径完全不变。
- 新增 `register_session` / `reap_session`（异步监控 task，退出码 `rc`→`jobs.finish`，台账摘除；被 kill/release 摘除后监控立即停，不覆盖 `STOPPED`）、`registry.forget/contains`、`jobs.finish_pid`（`list()` 比监控先看到 `rc` 时落真实退出码）。
- `recover`/`retry`/`describe`：会话托管记录只看退出文件；有 `rc`/`killed` 判 gone 删记录，无则保留 `suspected`/`unknown`、不杀（fail-closed；不会拿沙箱内 pid 去探测宿主进程）。
- `LocalCommands.run` 后台分支：`can_reuse(background=True)` 成立时走 `run_session_background`，登记/建 Job/启动监控；会话都起不来（`AsrtSessionUnavailable`）回退既有一次性 `srt` 路径；会话已就绪后启动失败（`AsrtSessionDied`）**不自动回退**（可能已有副作用，避免后台命令重复执行）。`can_reuse` 对前台/后台门控一致（仍排除逐命令 `envs`、非 asrt、非 win32）。

**验证（可复现）**：
- 单测（`ETHOS_SANDBOX_BACKEND=host`，宿主 bash 伪会话）：`tests/test_asrt_session.py` 由 4 条扩到 8 条——门控（后台允许复用）；会话内后台启动的日志/退出码（5）/会话仍可复用；watcher 终止长驻进程树（`killed`、会话存活）与幂等；LocalCommands 端到端（短任务退出码 7 + 日志、两条长驻后台 + 前台命令共用 1 条会话、`kill` 只停目标并记 `STOPPED`、`LocalSandbox.kill` 清理）；台账/Job（`finish` 3、`kill` 记 `STOPPED` 后监控不覆盖、条目摘除）。结果：`test_asrt_session.py` 8 passed（15.6s）；后台/Job/台账/路径相关回归 169 passed（57s）；`test_local_sandbox + test_sandbox_acceptance` 等 77 passed, 1 skipped。
- 真实 ASRT 冒烟（本机 `srt`，临时 `ETHOS_DATA_DIR`，`LocalSandbox`）：首条后台命令付出会话初始化的 114.1s（含本机 srt 启动/校验）并返回 `pid=31720`、Job `failed exit=7`、日志含 `real-srt-bg`；随后前台 `echo` 仅 **0.3s**；后台 `sleep 60` 启动 0.2s，`sandbox_kill_process` 后 Job `stopped`（共 0.4s）；`LocalSandbox.kill()` 总耗时 115.3s（无残留会话/后台项）。说明真实 srt-sandbox 账户下 watcher 的 `taskkill /T /F` 与 `/proc/$!/winpid` 可用。
- 边界：① 会话内后台任务与前台命令共享同一条 watcher，前台长命令执行期间提交新后台/终止仍可被 watcher 的 `bg_tick` 轮询处理（0.08s 间隔），但提交调用本身仍需排队等会话锁（与前台命令串行语义一致）；② 宿主被强杀时后台进程最多随 watcher 的 30 分钟 IDLE 清理，仍可能有较长残留窗口；次日启动 `recover` 对无 `rc` 的会话托管记录只报 `suspected`/`unknown`、不盲杀；③ 真实任务 A/B 尚未跑（收益主要是后台启动从 ~65–150s 降到 <1s（会话已热时），对已有长任务墙钟影响取决于后台任务数量）。

### 9.7 首条 shell 冷启动：行为验证并入 ASRT 长驻会话（2026-12-25）

**证据（本机实测，临时 `ETHOS_DATA_DIR` + 真实 `srt`）**：新进程首条命令耗时拆分为 **`resolve()+verify_asrt` 66.3s + 首个 ASRT 会话初始化 56.5s = 122.8s**（同一进程第二个 owner 新策略会话仅 2.6s，说明慢的是「独立探针 srt + 本进程首次策略授权」，不是每会话都要 120s）。`verify_asrt` 本质是另起一个 srt 跑 `echo ethos-sandbox-probe`；而长驻会话启动 watcher 本身就是在真实策略/真实沙箱根内执行 bash 并写 `ready`，是比探针更强的行为验证——两者串行等于首条命令白付两次 srt 冷启动。

**改动**：
- `isolation/manager.py`：`resolve(*, verify: bool = True)` 支持延后 ASRT 行为验证：`verify=False` 仍执行 `probe_asrt` 与敏感目录 ACL 加固/对账，但不跑 `verify_asrt`，候选进入 `_pending`；`verified_backend()` 只在真正验证/确认后返回 kind；`confirm_asrt_session()` 在真实会话跑通后把 `_pending` 转正（不覆盖已缓存失败，失败后仍需显式 `reset()`）。`plan(..., defer_asrt_verify=False)` 将参数透传给 `resolve(verify=not defer_asrt_verify)`；默认路径行为不变。
- `isolation/__init__.py`：导出 `confirm_asrt_session` / `verified_backend`。
- `sandbox/local.py`：`_can_defer_asrt_verify` 仅在「复用开关开 + Win32 + 有 bash + 无逐命令 `envs`」（即本次一定尝试 ASRT 长驻会话）时把 `defer_asrt_verify=True` 传给 `plan`；前台/后台会话跑通（命令返回或后台 `launch_background` 成功）后调用 `confirm_asrt_session()`；若会话启动失败且 `verified_backend() is None`（从未验证过），按 `INIT_FAILED` fail-closed 并记录 refusal，**不**回退到未验证的一次性 srt；只有后端此前已验证过时，会话层失败才允许回退一次性路径（语义不变）。非会话路径（逐命令 `envs`、非 Win32、开关关闭）仍先跑独立 `verify_asrt`。
- 测试：`tests/test_isolation.py` 新增 2 条（延后验证不调用 `verify_asrt`、pending 复用、会话确认后转正且后续 `resolve()` 不重复验证；pending 后真正验证失败仍缓存失败且 `confirm_asrt_session()` 不能翻案）；`tests/test_asrt_session.py` 新增 1 条 fail-closed（延后验证 + 会话不可用 → 抛 `SandboxUnavailable(INIT_FAILED)`，且 `_spawn` 从未被调用），并在端到端用例断言 `plan` 收到 `defer_asrt_verify=True`。

**验证**：
- 单测/回归（`ETHOS_SANDBOX_BACKEND=host`）：`test_isolation.py`（含新增 2 条）+ `test_asrt_session.py` 28 passed（16.6s）；`test_isolation + test_isolation_audit + test_asrt_session + test_local_sandbox + test_run_shell_tool + test_background_processes + test_shell_jobs + test_shell_job_tool + test_perf_report` 共 124 passed, 1 skipped（50.2s）。
- 真实 ASRT 冒烟（临时 `ETHOS_DATA_DIR`，真实 `srt`）：新进程首条前台命令 **60.7s**（改动前同机 122.8s，-50.6%），命令成功且 `verified_backend()=="asrt"`；第二条前台 0.3s；后台 `exit 4` 任务 0.2s 启动并正确回传退出码；会话关闭总耗时 61.7s。
- 边界：① 延后验证仅在「本次会走长驻会话」的路径生效，逐命令 `envs` 等一次性路径仍先 `verify_asrt`（一次 ~66s）；② 会话启动失败且后端未验证过时不再自动回退一次性 srt（fail-closed；原语义是 verify 先失败，本来也不会执行）；③ 真实任务 A/B 未跑；同机余下固定成本是会话首次初始化（本机 56–61s，冷 ACL 机器可能更高），可在后续评估把长驻会话初始化与首个 LLM 调用重叠预热。

### 9.8 长驻会话预热：与首个 LLM 调用重叠（2026-12-25）

**动机**：9.7 之后首条 shell 剩余的固定成本是 ASRT 会话首次初始化（本机 56–61s，冷 ACL 机器可能更高），它发生在模型发出第一条 shell 工具调用时才阻塞等待。若在 run 一开始就异步起会话，这段初始化可与摘要调用/首个 LLM 调用重叠；首条 shell 若发生在会话就绪之后，等待从 ~60s 降到 <1s；即使第一条 shell 更早，也只等待重叠后的剩余时间。

**改动**：
- `sandbox/asrt_session.py`：新增 `prewarm_enabled()`——复用开关开、Win32、`ETHOS_ASRT_PREWARM` 未关闭、`ETHOS_SANDBOX_BACKEND` 为 auto/asrt。
- `sandbox/local.py`：抽出 `_command_env()` 供 `run()` 与预热共用（PATH/UTF-8 一致）；新增 `LocalCommands.prewarm()`：`isolation.plan(..., purpose="prewarm", defer_asrt_verify=True, record_audit=False)` 生成与真实命令同策略的会话键，跑一条 `:` 启动 watcher（不写命令审计/trace，清理 plan 阶段临时脚本），成功 `confirm_asrt_session()` 并 `bump_tool_trace("shell_session_prewarms")`；失败一律 best-effort 返回 False。
- `isolation/manager.py`：`plan(..., record_audit=True)` 支持预热不落 `record_start`；`resolve(verify=False)`/`confirm_asrt_session` 与 9.7 衔接（预热成功即完成行为验证）。
- `sandbox/service.py`：`Service.prewarm(user_id, session_id, context)` 在门控通过时 `LocalSandbox.open` 后调用 `commands.prewarm()`（不写 `user_sandboxes`，细节交给首条真实工具调用）。
- `sandbox/tools.py`：`SandboxToolSet.prewarm` 转发到 service。
- `internal/tools.py`：`ToolRegistry.prewarm` 遍历支持预热钩子的工具集，best-effort、吞异常；`sandbox_run_command` 被实验开关摘掉时跳过预热。
- `agentrun/execution.py`：`chat()` 在创建 client 后、`summary_compress`/首个 LLM 调用之前 `_spawn_session_prewarm(...)` 以后台 task 调度（`_PREWARM_TASKS` 持引用防 GC），参数透传 `user_id/session_id/workspace_id/workspace_context`；异常只记 debug，不影响 run。
- 开关：`ETHOS_ASRT_PREWARM=0/false/off/no` 关闭预热（默认开）。

**验证**：
- 单测：`test_asrt_session.py` 新增 2 条（真实宿主 bash 会话下 `commands.prewarm()` 先起好会话、首条 `run()` 直接复用同一 session；`_spawn_session_prewarm` 透传参数且吞掉钩子异常）；`test_tool_registry_forwarding.py` 新增 1 条（转发 prewarm 参数；`sandbox_run_command` 被禁用时跳过）。`test_asrt_session + test_tool_registry_forwarding + test_isolation + test_inline_compact` 54 passed（18.3s）；agentrun/沙箱/性能守门相关回归 220 passed, 1 skipped（28.0s）。
- 真实 ASRT 冒烟（临时 `ETHOS_DATA_DIR`，真实 `srt`）：`commands.prewarm()` 57.2s 返回 True 且 `verified_backend()=="asrt"`；随后首条前台命令仅 **0.3s**（未预热时首条 60.7s）。
- 边界：① 预热是**尽力而为**：run 若全程不用 shell 会白起一个 srt 会话（空闲 15 分钟/TTL 回收），可用开关按需关闭；② run 提前结束时预热 task 不主动取消（让会话留在池里供下次 run 复用），进程退出由既有 atexit/回收兜底；③ 真实任务 A/B 未跑（预期节省 = min(会话初始化耗时, 首个 LLM/摘要等待时间)）。
