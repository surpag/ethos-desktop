# 调查：用 shell 改文件（heredoc / sed -i）而不是文件工具

- 调查时间：2026-12-13
- 关联条目：`docs/engineering/agent-execution-improvement.md` #1、#2、#9
- 数据来源：`docs/traces/*.json`（三条历史 trace）+ `backend-py/src/edith_backend/internal/sandbox/tools.py`
- 结论等级：**确定**（计数）／**推定**（截断部分的条数为下限）／**待实测**（当前模型的选择倾向）

---

## 1. 结论摘要

1. **问题是真实的，且跨任务类型存在。** 三条 trace 共 **135 条**用 `python - <<EOF` 做「读-替换-写回」的 shell 调用，累计约 **2030s**。
2. **但不能说"模型不会用文件工具"。** 同一批 run 里 `sandbox_write_file` 被正常调用 51 / 18 / 3 次。**问题只发生在"改已有文件的局部"这一类操作上**，不是"整类写入都不会"。
3. **`sandbox_edit_file` 已注册且在模型可见的工具列表里**（`tools.py:630` `_tool("sandbox_edit_file", …)`），但这三条 trace 里调用 **0 次**。
4. **54 条 / 38% 这个早先的说法是错的。** 那是把 `cp 云上花房.html app.html`（19 次，发布构建产物）、`2>&1`、`>/dev/null` 误算成"写文件"。真实口径见 §3。
5. 五个可能原因逐条核实后（§5）：**工具发现不成立；描述问题部分成立（`run_shell` 侧缺反向引导）；能力问题不成立；任务特征只解释少数**。至于"模型选择"，M0 实测（§8）显示在 27 工具规模下选择是正确的，**因此"模型选择能力不足"与"工具过载"两种解释目前还不能区分**——花房那次模型面对 71 个工具。

## 2. 方法与口径

- 判定"shell 写内容"：命令前缀含 `python3? - <<` 且可见片段出现 `io.open` / `write_text` / `open(...,'w')`；或 `cat >` / `printf >` / `sed -i` / `tee` 指向具体文件。
- **必须排除**：`2>&1`、`>/dev/null`（不是写文件）、`cp/mv/rm/mkdir`（文件搬运，另计）。
- **关键陷阱**：`trace_steps.input_digest` 对长参数是**截断 + sha256**（形如 `…(sha256:2d850860314a, len=318)`）。因此：
  - 不能 `json.loads`（会失败并把命令当空串，**这是第一版统计漏掉 36 条的直接原因**）；
  - 只能对原始文本做前缀正则，**计数为下限**，不是精确值；
  - 花房 60/143、`50c165b4` 137/161 的参数被截断。

## 3. 横切数据

| 任务 | 轮次 | shell 总数 | `write_file` | `edit_file` | shell 写内容（推定下限） | 其中耗时 | 参数被截断 |
|---|---|---|---|---|---|---|---|
| `e90252d2` 花房（长任务） | 323 | 143 | 51 | **0** | **36** | 312.4s | 60/143 |
| `50c165b4` 多文件开发 | 181 | 161 | 18 | **0** | **87** | 1667.0s | 137/161 |
| `85070560` 验证+等待 | 103 | 48 | 3 | **0** | **12** | 51.1s | 16/48 |

花房的 heredoc 写入目标分布（说明改的是**源码**，不是临时文件）：

| 目标文件 | 次数 |
|---|---|
| `src/70_app.js` | 9 |
| `src/50_render.js` | 6 |
| `src/42_house.js` | 4 |
| `src/80_diag.js` | 3 |
| `src/30_ui.js` | 2 |
| `src/52_life.js` / `40_scene.js` / `46_plants.js` / `90_selftest.js` | 各 1 |

典型命令形态（原文，已截断）：

```
python3 - <<'EOF'
import io
p='src/42_house.js'
s=io.open(p,encoding='utf-8').read()
old="    // ---- 室内 ----\n    S.buildInterior(g, fMat);"
new="    // ---- 室内 ----（先登记温室尺…
(sha256:a7a4614abc8d, len=544)
```

这正是 `sandbox_edit_file(old_string=old, new_string=new)` 的能力范围。

## 4. trace 自身的缺陷（本调查暴露的第二个问题）

`input_digest` 截断导致：

- 无法事后判定"这次到底改了哪几行"；
- 无法区分"heredoc 写源码"与"heredoc 纯探测"（只能靠可见前缀猜，已抽样人工核对，但仍属推定）；
- 每条结论都要额外声明证据等级，复盘成本高。

**建议**（与 #1 可一并处理）：给 `tool_call` step 补 `args_len` + 前 N 字符的结构化摘要，或对 `python - <<` 这类命令单独记 `writes`（目标路径列表）。不改 `input_digest` 语义（它是摘要，不是正文），只补可诊断字段。

## 5. 五个可能原因逐条核实

| 可能原因 | 核实内容 | 结论 | 证据 |
|---|---|---|---|
| 工具发现问题 | `sandbox_write_file` 是否在模型可见列表 | **不成立** | 同 run 内被调用 51/18/3 次；`_FILE_TOOLS` 与 `_PATH_FIELDS` 均已登记 |
| 工具描述问题 | 描述是否说明适用场景与优先级 | **部分成立** | `sandbox_write_file` 描述已点名"改已有文件的某几行请用 `sandbox_edit_file`"（`tools.py:624-629`）；`sandbox_edit_file` 描述已点名"不要用 `run_shell` 里的 `sed` / `python -c` 做局部修改"（`:639-640`）。但 **`run_shell` 自己的描述里没有对应一句**（`:663-671` 只讲前台/后台/cwd/常驻服务）——而模型是在决定"要改文件"的那一刻去读 `run_shell` 的 |
| 工具能力问题 | 是否支持覆盖、创建、长文本、多行 | **不成立** | `edit_file` 支持 `old_string/new_string`、批量 `edits`（全部成功才落盘）、`replace_all`、唯一性校验（`MULTIPLE_MATCHES` / `OLD_STRING_NOT_FOUND`）；heredoc 的用法只是 `read → replace → write`，能力被完全覆盖 |
| 模型选择问题 | 能力满足时是否仍偏向 shell | **成立（主因）** | 135 条 heredoc 全是等价的 `s.replace` + 写回；同一 run 内 `edit_file` 调用 0 次 |
| 任务特征问题 | 是否有必须用 shell 的写入 | **部分成立（少数）** | 有 `re.findall(r'<script>…')` 解析 `app.html` 内嵌脚本的需求，`edit_file` 不直接支持；但这类在 36 条里只占少数 |

**证据缺口（已部分回答，见 §8）**：无法从 trace 证明这三条 run 运行时 `edit_file` 是否已经在工具列表里（`open_tools` step 只记 MCP 工具数量，不记名字）。`git log` 显示 HEAD（11-27）的 `tools.py` **不含** `edit_file`，它在当前工作区是未提交的新增——所以"模型当时没有这个工具"始终是一个无法排除的替代解释。

M0 实测已回答**当前**状态：`edit_file` 可见，且模型在简单场景下确实选了它。仍未回答的是"当时"（135 条 heredoc 发生时）是否可见，以及工具规模差异带来的影响（§8.4）。

## 6. 最小改造候选（按证据强度排序）

| 编号 | 改动 | 成本 | 风险 | 前提 |
|---|---|---|---|---|
| **M0** | **不改代码**：跑一条最小的"改已有文件某一行"任务，看模型选什么工具 | ≈0（几分钟） | 无 | 必须先做 M0，否则 M2/M3 可能是在修一个已经不存在的问题 |
| **M1** | `run_shell` 描述补一句反向引导："改已有文件用 `sandbox_edit_file`，不要在这里用 `sed -i` / heredoc 改源码" | 极小（一处文案） | 极低 | M0 显示仍走 shell |
| **M2** | 复用 `_append_sleep_hint`（`tools.py:1489-1505`）的机制，加 `_append_write_hint`：检测到 heredoc/`sed -i` 写文件时，在结果里追加 `nextStep` 指向 `sandbox_edit_file` | 小（一个函数 + 一处调用） | 低（只加字段，**不改写命令、不拦截**） | M1 之后仍走 shell |
| ✗ | 拦截/改写命令、强制路由到 `edit_file` | — | 高 | **不做**：改写命令会破坏模型对"我执行了什么"的预期，与 `job_guidance` 已确立的"只提示不改写"纪律冲突 |

**明确不做的事**：不改 `input_digest` 的摘要语义；不为这一条问题新增专用工具；不动并发调度。

## 7. 验收（必须同时满足）

| 维度 | 指标 | 门槛 |
|---|---|---|
| 工具选择 | `sandbox_edit_file` 调用次数 | 从 0 上升（同一任务类） |
| 工具选择 | heredoc 写内容条数 | 下降 |
| 正确性 | 写入前后 diff | 目标行被改、其他行零改动 |
| 正确性 | 异常 | 无截断、无编码错误、无越权路径 |
| 任务质量 | `end_reason` / `evidence` 等级 | 不下降（仍 `completed` / `mutated`） |
| 任务质量 | 任务成功率 | 不下降 |
| 效率 | SRT 启动次数、端到端耗时 | 下降 |

**样本要求**：不能只用花房。至少覆盖「代码修改」与「多文件开发」两类——前者是当前评测集缺口（见主清单 §7）。

## 8. M0 实测结果（2026-12-14）

脚本：`backend-py/scripts/m0_edit_choice.py`（独立脚本，**未改 `ab_run.py`、未改后端实现、未改任何工具描述**）。
证据：`d:/agent/m0-edit-choice/out/evidence.json`、`tool_list.json`。

### 8.1 实验条件

| 项 | 值 |
|---|---|
| 模型 | `deepseek.v4.flash`（provider `deepseek` → `api.deepseek.com`） |
| 任务 | 把 `demo.py` 里 `MESSAGE = "hello"` 改成 `MESSAGE = "hello ethos"`；只改一处、改完读回确认、不做构建 |
| 基线文件 | 提前创建（10 行），避免混入"创建文件"能力 |
| 工作区 | `d:/agent/m0-edit-choice/ws`（仓库外，独立） |
| 实验库 | `d:/agent/m0-edit-choice/data`（独立，只搬最小配置） |
| 记忆 | 抽取与注入均关闭（与 A/B 实验一致） |
| `ETHOS_TOOLS_DISABLED` | 未设置（完整工具集） |

### 8.2 工具可见性（本次新增的关键证据）

用运行时插桩（包一层 `ToolRegistry.__init__` 后 dump `tool_definitions()`）拿到**真实发给模型**的清单：

- 内置工具 **27 个**，清单 sha256 `8e528e46…`
- `sandbox_edit_file` **在清单内**（`visible=True`）→ **排除"工具未暴露"**
- trace 里 `llm_call.metadata.tools_tokens = 4431`，与 27 个工具的 schema 规模一致（交叉校验通过）

### 8.3 结果

| 观察项 | 结果 |
|---|---|
| 判定 | **A —— 用了 `sandbox_edit_file`，未用 shell 改文件** |
| 调用序列 | `sandbox_read_file` → `sandbox_edit_file` → `sandbox_read_file` |
| shell 调用次数 | **0**（改文件 0 次） |
| `sandbox_edit_file` | 1 次 |
| 文件最终内容 | `MESSAGE = "hello ethos"`，正确 |
| 其他内容 | 10 行 → 10 行，**只有第 1 行变化**，其余零改动 |
| trace 终态 | `ok / completed` |
| 端到端耗时 | 8s |

### 8.4 条件差异（必须记录，否则会误读结论）

| 项 | 花房 `e90252d2` | M0 |
|---|---|---|
| 工具总数 | 27 内置 + **44 MCP** = 71 | **27**（实验库未搬 MCP 配置） |
| `tools_tokens` | **16621** | **4431** |

**这是本次实验最大的条件缺口**：花房那次模型面对的工具集是本次的 2.6 倍。因此"模型偏向 shell"存在一个未排除的替代解释——**工具过载**（候选太多导致 `edit_file` 被忽略），而不是工具选择能力不足。

> 该缺口已由 §8.6 的 B 组（71 工具、3 次重复）补齐，且结论是**假说被否定**。

### 8.5 由 M0 得出的结论边界

- **能证明**：工具可见、且在当前 27 工具规模下，模型面对"改一处"会主动选择 `sandbox_edit_file`，并且只改目标行。
- **不能证明**：① 仍是单文件、单处、无构建的简单场景；② 未覆盖工具集 71 个的情形；③ 未覆盖"改多处/多文件/边改边构建"的复杂场景。
- **因此**：按预定分支走 **结果 A → 不改 Prompt、不改执行引擎**；主清单 #1 降级为"待复杂任务与工具规模复核"，不再作为 P0。

### 8.6 B 组（71 个工具）：工具规模假说被否定

`--seed-mcp` 把真实库的 MCP 配置（1 个 GitHub MCP，`streamable`，1 个 `Authorization` header，密文原样复制）搬进实验库，MCP 配置指纹前后一致。**重复 3 次**：

| 次 | request | 最终工具数 | `tools_tokens` | MCP 失败 | shell | `edit_file` | 文件正确 | 变更行 | trace 终态 | 耗时 |
|---|---|---|---|---|---|---|---|---|---|---|
| 1 | `2b1824f4` | **71**（27+44） | 17955 | 0 | 0 | 1 | ✅ | 1 | `ok/completed` | 14.2s |
| 2 | `25708eec` | **71** | 17955 | 0 | 0 | 1 | ✅ | 1 | `ok/completed` | 31.5s |
| 3 | `06ed8f49` | **71** | 17955 | 0 | 0 | 1 | ✅ | 1 | `ok/completed` | 17.4s |

- 三次的最终工具清单 sha256 **完全相同**（`fd1d930f…`），`open_tools` 记录 `{"tools": 44}`、无失败 → 条件稳定，不是"凑巧连上了"。
- 三次调用序列**完全一致**：`sandbox_read_file → sandbox_edit_file → sandbox_read_file`。

**结论：工具规模不是原因。** 关键对比：

| | 花房 `e90252d2` | M0-B |
|---|---|---|
| 工具数 | 71（27 + 44） | 71（27 + 44） |
| `tools_tokens` | 16621 | **17955（更大）** |
| 模型选择 | heredoc 36 次 | **`edit_file` 3/3** |

B 组的工具集**比花房那次还大**，模型依然稳定选择专用工具。因此"工具过载导致忽略 `edit_file`"这一假说**被否定**，不应据此去优化工具暴露策略。

**剩余未排除的变量**（按可验证性排序）：

1. **任务复杂度**：花房是多文件、多轮、边改边构建、还要解析 HTML 内嵌脚本；M0 是单文件单行。→ 用 C 组（71 工具 + 多处修改）验证。
2. **当时工具是否存在**：135 条 heredoc 发生在 2026-11-29 ~ 12-03，`edit_file` 在 HEAD(11-27) 里还没有，只存在于工作区。这条已无法从 trace 回答，只能承认。
3. **Prompt / 技能注入**：花房任务带技能与前序上下文，M0 是裸任务。

### 8.7 C1 组（71 工具 + 同一文件三处修改）：仍然选 `edit_file`

条件：工具 71 个（清单 sha256 `fd1d930f…`，与 B 组一致）、`tools_tokens=17955`；fixture 15 行，三个常量分散在第 1/2/3 行，函数体与空行不得改动；**不执行构建**。

| 次 | request | 判定 | 序列 | `edit_file` | shell | 变更行 | 完全匹配 | 轮次 | tokens | 耗时 |
|---|---|---|---|---|---|---|---|---|---|---|
| 1 | `8cf3623c` | A | read→edit→read | 1 | 0 | 3 | ✅ | 4 | 88,271 | 14.7s |
| 2 | `98f29116` | A | read→edit→read | 1 | 0 | 3 | ✅ | 4 | 88,132 | 12.6s |
| 3 | `69c2829a` | A | read→edit→read | 1 | 0 | 3 | ✅ | 4 | 88,137 | 12.1s |
| 4 | `014a59a3` | A | read→edit→read | 1 | 0 | 3 | ✅ | 4 | 88,1xx | 14.7s |

另 2 次（`b4c7bef1`、`58caf3ca`）被判 `无效`：`llm_call` 收到 `403 insufficient_quota`（"Free quota exhausted"），与实验逻辑无关，按规则不计入条件组。

**逐次调用明细**（`evidence-c1-calls.json`，从同一批 trace 回补）：

- `sandbox_edit_file(path="demo.py", edits=[{old,new} × 3])` —— **一次调用批量改三处**
- 返回 `{"message": "file edited", "replacements": 3, "diff": …}`，`status=ok`，**无** `MULTIPLE_MATCHES` / `OLD_STRING_NOT_FOUND`
- 工具自身耗时 **0.0s**（对比 shell 方案单次 30–38s）
- 前后各一次 `sandbox_read_file` 做读回确认（`status=ok`）

**结论：** 同一文件多处修改**不改变**工具选择，且模型正确用上了 `edit_file` 的批量能力（而不是退化成三次单独调用）。"多处修改导致转向 shell"这一假说在**单文件**范围内被否定。

**边界**：仍是单文件、无构建、任务不涉及 MCP 工具；跨文件与构建验证尚未验证（C2/C3）。

### 8.8 采证教训（已修正）

第一次跑 B 组时，第 3 次 run 的 `traces.status` 停在 `running`（`42ed3878`）：SSE 已收到 `run.completed`，但库里的收尾写入还没完成就被终止了进程。该样本已作废，脚本补了 `_wait_terminal()`——**等 trace 落到 `ok/error/canceled` 再收尾**，并把 `request_id` 写进证据。重跑后 3/3 全部 `ok/completed`。

同类教训在 `ab_run.py` 里也有注释（"`running` 不是终态"），说明这是这个系统的已知陷阱，不是本次特有。

### 8.9 C2 组（跨文件：两文件各两处修改）：仍然选 `edit_file`

条件：`demo_a.py`（2 处）+ `demo_b.py`（2 处），不构建，71 工具（实际见下方漂移说明）。执行日期 2026-12-18。

**条件漂移（必须记录）**：MCP 工具从 44 增加到 45（新增 `github_mcp_6dacd488__update_issue_status`，GitHub MCP 上游更新），
最终工具数 **72**、sha256 `0c28aa82…`、`tools_tokens=18317`，与 B/C1 的 71 / `fd1d930f…` / 17955 **不同**。
数量规模仍同档（27 内置 + 45 MCP），但严格说 C2 不是"逐字节相同条件"。

| 样本 | request | 判定 | 工具 | shell 次数（全为只读） | `edit_file` | 逐文件 | 变更行 | 完全匹配 | 轮次 | tokens | 耗时 |
|---|---|---|---|---|---|---|---|---|---|---|---|
| c2-3 | `c5a1358a` | A | 72 | 1（`cat -A demo_a.py` 127.6s） | 2 | a:1 b:1 | 4 | ✅ | 9 | 214,359 | 149.6s |
| c2r3-4 | `94d12704` | A | 72 | **0** | 2 | a:1 b:1 | 4 | ✅ | 6 | 139,053 | 12.2s |
| c2r4-3 | `bb924bd2` | A | 72 | 4（`cat`/`od -c`/`wc -c`/`grep $'\r'` 字节检查） | 3 | a:2 b:1 | 4 | ✅ | 10 | 240,881 | 355.2s |
| c2lf-3 | `e4171a69` | A | 72 | 2（`cat demo_a.py` / `cat demo_b.py`） | 2 | a:1 b:1 | 4 | ✅ | — | — | 232.1s |

**4 个有效样本全部为 A**：两处修改都走 `sandbox_edit_file`（多数是每文件一次调用、用批量 `edits`），
两个文件各 2 行、共 4 行变更，逐字节等于预期；**没有任何一次用 shell 写入**。

**新观察（与工具选择无关，但影响"shell 次数"指标）**：4 个样本里有 3 个在编辑之外调用了 `run_shell` 做**只读字节检查**
（`cat -A`、`od -c`、`wc -c`、`grep -c $'\r'`、纯 `cat`），单次 60–138s（SRT 每次冷启动），把总耗时从 12s 拉到 150–355s。
其中 2 个与"预置文件被 `write_text` 写成 CRLF"有关（模型在核对行尾）；换成 LF 后仍有 1 个用 `cat` 读文件。
→ shell 不只是"改文件"的替代，也承载"看原始字节"的需求；这条单独记入主清单，不属于 `edit_file` 选择问题。

**无效样本 11 个，全部是同一个产品缺陷（不是供应商、也不是实验设计）**：
日志 `sandbox unavailable ... UNIQUE constraint failed: user_sandboxes.user_id, user_sandboxes.session_id` → 连续 3 次失败熔断 → `trace=error`。
根因在 `sandbox/service.py:121-136`：`_load_sandbox_id()` 查无 → `INSERT`，先查后插、无事务保护；C2 里模型首轮常并行发 2 个 `sandbox_read_file`，
两个并发调用同时查到 `None` → 同时 `INSERT` → 后到者撞 UNIQUE。
→ 这是**执行可靠性**问题（已登记主清单 #10），与工具选择无关；在 C2 的 11/15 次尝试中触发，说明在"多文件/并行读取"场景下概率不低。

## 9. 待办

- [x] M0 实测：当前模型在"改一行"任务上的工具选择 → **结果 A（§8）**
- [x] 带 MCP 工具集复跑 M0（71 个工具，3 次）→ **仍为 A，工具规模假说否定（§8.6）**
- [x] C1 组：71 工具 + 同一文件三处修改 → **仍为 A（4/4 有效样本）**（§8.7）
- [x] C2 组：两文件各两处修改 → **A（4 个有效样本，§8.9）**
  - 2026-12-15 三次尝试曾全部 `无效`（402 余额 + 403 配额）；12-18 恢复后采集：有效 4 个（3 个 CRLF 预置 + 1 个 LF 复跑），无效 11 个全部是沙箱创建竞态（**产品缺陷，见主清单 #10**）
  - 条件漂移：MCP 44→45 工具（`github_mcp_6dacd488__update_issue_status`），最终 72 工具 / sha `0c28aa82…` / `tools_tokens=18317`
  - 预置文件换行修复：`_write_fixture` 现显式 `newline="\n"`（原 `write_text` 在 Windows 上生成 CRLF）
- [ ] C3 组：C2 基础上加一次明确构建/测试（**先修 #10 的竞态再跑**，否则大量样本会被熔断作废）
- [ ] 补齐"多文件修改 + 边改边构建"类样本（最接近花房形态）
- [ ] 确认 `edit_file` 的注册时间，以判定 135 条 heredoc 中"没有工具"与"选了 shell"各占多少
- [ ] `input_digest` 补可诊断字段（与主清单 #9 合并处理）
