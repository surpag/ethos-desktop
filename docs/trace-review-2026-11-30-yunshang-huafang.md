# 云上花房任务 trace 复盘报告

- request_id：`e90252d2-9312-4ade-bc17-b8bcd3d82483`
- 模型：`deepseek.v4.flash` ｜ 状态：`ok / completed` ｜ 降级：否
- 时间：2026-11-29 22:53:19 → 2026-11-30 00:02:25（墙钟 69m05s，自耗时 68m50s）
- 数据来源：`docs/traces/e90252d2-9312-4ade-bc17-b8bcd3d82483.json`（662 步，含 `input_digest`）
- 对照源码：`backend-py/src/edith_backend/internal/agentrun/execution.py`、`internal/permissions/catalog.py`、`internal/sandbox/tools.py`、`internal/trace/tracer.py`

---

## 1. 结论摘要

**任务本身是成功的**：`end_reason=completed`，完成证据等级 `mutated`（`tools_ok=325 / mutating_ok=200 / external_ok=82`），即真的产生了文件写入与外部动作，不是"零工具却声称做完"。

**不存在"死循环"，但存在三类结构性的重复劳动**：

| 判定项 | 结论 | 关键证据 |
|---|---|---|
| 完全相同的工具调用（同名 + 同参数） | 有，但占比不高 | 17 组、27 次冗余调用，占 325 次的 8.3% |
| 连续原地重复（相邻两次同参） | 几乎没有 | 仅 `browser_open_url(_fetch.html)` 连续 2 次 |
| 失败后原地死磕 / 重试风暴 | 没有 | 全程 3 次报错，均在下 1–2 轮自愈；熔断阈值 3 从未触发 |
| 语义级重复（同一目标反复验证） | **严重** | 同一 URL 打开 38 次、`build.py` 跑 31 次、47 条命令内嵌 `sleep` |
| 上下文压缩 | **从未触发** | 全程只有 1 次空 `compress`（`history=1`），末轮已 357,897 tokens |

一句话评价：**执行正确、诊断能力达标，但"改一点 → 重建 → 刷新 → 看"的验证粒度过细，加上上下文整段重发，把一次代码生成任务拖成了 323 轮、7,866 万 tokens、69 分钟。**

---

## 2. 任务画像

### 2.1 规模

| 指标 | 数值 |
|---|---|
| LLM 轮次 | 323 轮（`MAX_TOOL_ROUNDS=1000`，未触上限） |
| 工具调用 | 325 次（平均 1.006 次/轮） |
| 消息数 | 3 → 650 |
| 总 tokens | 78,662,303（平均 243,537/轮） |
| 上下文峰值 | 357,897 tokens（末轮） |
| LLM 耗时 | 2,505s（41.8min） |
| 工具耗时 | 1,613s（26.9min） |
| 墙钟 / 自耗时 | 69m05s / 68m50s |

### 2.2 工具分布

| 工具 | 次数 | 累计耗时 |
|---|---|---|
| `sandbox_run_command` | 143 | 1,518.3s |
| `browser_open_url` | 65 | 46.8s |
| `sandbox_write_file` | 51 | 31.6s |
| `browser_get_page_snapshot` | 25 | 0.8s |
| `browser_click` | 16 | 0.8s |
| `sandbox_read_file` | 7 | 0.7s |
| `browser_get_url` | 5 | 0.1s |
| 其余（`git` / `start_process` / `kill_process` / `plan_update` / `list_*` / `fill`） | 13 | ≈13.5s |

> `run_command` 占工具时间的 **94%**，是唯一的耗时主因。

### 2.3 上下文增长

| 阶段 | 轮次区间 | tokens 起点 → 终点 | 均值 |
|---|---|---|---|
| Q1 | 1–80 | 27,345 → 201,902 | 106,764 |
| Q2 | 81–161 | 202,006 → 268,880 | 235,967 |
| Q3 | 162–242 | 272,356 → 314,900 | 292,960 |
| Q4 | 243–323 | 315,474 → 356,617 | 334,190 |

四段几乎线性抬升，**没有任何回落**——这正是"压缩从未触发"的直接体现。前缀缓存命中很好（如 `tokens=324,254 / cached=323,968`），所以增量成本被压住，但每轮仍要处理 30 万级 token 的输入，延迟无法避免。

---

## 3. 循环与重复的精确判定

### 3.1 同参重复：27 次，且集中在"看"类工具上

用 `input_digest` 精确比对，17 组出现 2 次以上：

| 工具 | 相同参数 | 次数 |
|---|---|---|
| `sandbox_read_file` | `{"path": "_diag.txt"}` | 6 |
| `browser_get_url` | `{}` | 5 |
| `browser_get_page_snapshot` | `{}` | 3 |
| `sandbox_list_processes` | `{}` | 3 |
| `browser_open_url` | `http://127.0.0.1:8123/_fetch.html` | 2（**连续**） |
| `sandbox_run_command` | `sleep 3; cat _diag.txt` / `sleep 3; sed -n '8,11p' _diag.txt` / `sleep 6; sed ...` | 各 2 |

结论：重复集中在**读取诊断文件、重复取快照、重复开同一探针页**，属于"同一观察重复做"，不是"同一动作重复失败"。由于 `_diag.txt` 只有几行，重复读它的信息增益接近 0。

### 3.2 语义级重复才是大头

- **同一页面开了 46 次**：65 次 `browser_open_url` 中，46 次指向 `app.html`，其中 38 次是完全相同的 `http://localhost:8123/app.html?diag=1`（仅靠 `&v=2..9`、`reset=1`、`selftest=1` 变体绕开缓存）。
- **全量构建 31 次**：`build.py` 在 143 条命令里出现 31 次，每次都是"改几行 → 重建 → 拷贝 → 打开 → 看"。
- **47 条命令显式内嵌 `sleep`**，累计 `sleep` 时间约 **625.7s（10.4 分钟）**，其中大量是 `sleep 3; cat _diag.txt`、`sleep 6; sed -n ...` 这种"等一等再看文件"的轮询。
- **全文重写 51 次，共 352,174 字节**（平均 6.9KB，最大 32.4KB）。每次整篇覆盖都进入下一轮 prompt 并永久留在历史里——这是 Q1→Q4 上下文从 10 万涨到 33 万的主要来源。
- **计划工具几乎没用**：`plan_update` 只有 2 次（323 轮里）。计划注册表本可作为阶段自检的锚点，实际没被用起来。

### 3.3 没有陷入循环的证据（这部分机制是对的）

1. **3 次报错全部自愈**：
   - `step 53/55` `browser_open_url` → `navigation_failed`，第 61 步换成可用地址后恢复；
   - `step 498` `browser_click` → `element_missing` → 按 `_SELF_HEAL_HINTS` 重新取快照后继续。
2. **熔断没有误伤**：`execution.py:1814` 起的熔断只统计 `kind=tool_failure`（系统故障），本次失败属于 `command_error` / 自愈类，正确地在成功或业务错误时清零 `consecutive_failures`（`execution.py:1827`）。
3. **任务确实收敛了**：最后一轮 `finish_reason=stop`，`end_reason=completed`，完成证据为 `mutated`。

---

## 4. 源码视角：为什么会这样

### 4.1 单轮只发一个工具，"只读并发"没有生效

```1785:1789:backend-py/src/edith_backend/internal/agentrun/execution.py
        # 只读工具可并发；含写工具则整批串行（一票否决，对齐 Pi 调度策略）
        if len(ordered) > 1 and all(_tc_readonly(tc) for tc in ordered):
            executed = await asyncio.gather(*[_run_one(tc) for tc in ordered])
        else:
            executed = [await _run_one(tc) for tc in ordered]
```

并发的前提是**同一轮内模型给出多个只读调用**。本次 323 轮中 319 轮只有 1 个调用、3 轮 2 个、1 轮 0 个——并发分支几乎永远不会被触发。

`MAX_TOOL_ROUNDS` 是 1000 的"安全网"（`execution.py:64-66`），不是调度器，所以 323 轮在系统看来完全"正常"，没有任何提示。

### 4.2 run 级去重缓存只覆盖 READ，恰好漏掉了本次的两大重复源

```1700:1714:backend-py/src/edith_backend/internal/agentrun/execution.py
                readonly = _is_readonly_tool(name, arguments)
                # run 级去重：只读工具命中相同调用时复用缓存结果，跳过实际执行
                cache_key = ""
                if readonly:
                    cache_key = name + "\x00" + (tc["arguments"] or "")
```

而能力声明是：

```44:46:backend-py/src/edith_backend/internal/permissions/catalog.py
    "sandbox_run_command": _F(
        {Capability.EXEC, Capability.WRITE, Capability.EXTERNAL}
    ),
```

```69:69:backend-py/src/edith_backend/internal/permissions/catalog.py
    "browser_open_url": _F({Capability.EXTERNAL}),
```

`run_command` 与 `browser_open_url` 都**不是** READ，因此：

- 不进入 `read_cache`，同参重复无法被去重；
- 走 `_run_one` 串行路径，每次都要真实等一次构建/导航。

这不是缺陷而是**刻意的安全选择**（写/外部动作不能被缓存），但也意味着"重复验证"在架构上完全依赖模型自律。

顺带一个正确设计：`browser_get_page_snapshot` 被显式声明为 `{READ, METADATA}` 以避开只读缓存，原因写在注释里——第二次 `{}` 调用若命中缓存会拿到过期 `observation_id`，后续点击必然失败（`catalog.py:73-78`）。本次 `step 498` 的 `element_missing` 恰好说明这个取舍是对的：宁可多取快照，也不能返回过期 ref。

### 4.3 上下文：两个阈值之间有一大段"无人区"

```74:79:backend-py/src/edith_backend/internal/agentrun/execution.py
# 当前 run 的 token 预算（占模型上下文窗口比例）：超过则主动收尾，避免硬撞 context_length_exceeded
TOOL_CONTEXT_BUDGET_RATIO = 0.8
# 历史压缩触发线 ...
HISTORY_THRESHOLD_RATIO = 0.3
```

- 启动时压缩阈值 = `0.3 × context_window`。本次 trace 显示 `threshold=300000`，即窗口 1,000,000。
- run 内 `inline_compact` 预算 = `0.8 × 1,000,000 - tools_tokens ≈ 780,000`（`execution.py:1330-1335`）。
- 本次峰值 357,897 → **既没到启动阈值（其实早超了，但启动压缩一个 run 只做一次），也远没到 run 内预算**，于是 323 轮全程不压缩。

结果就是 `tokens 78,662,303`：一次"生成一个 HTML 小游戏"的任务消耗了普通任务两个数量级的 token。

### 4.4 工具结果定型与审计：这次是干净的

`materialize_tool_result` 在结果进入历史前就完成裁剪（`execution.py:1772-1777`），`_audit_oversized_tool_results` 只读审计（`execution.py:432-446`）。trace 里 `oversized=0`、无 `history_has_oversized_tool_results` 告警——说明"结果先定型、历史不可变"这条链路在本次执行中没有被绕过，前缀缓存因此一直有效（`cached` 与 `prompt` 只差几百 token）。

### 4.5 完成证据分级：有效防止了"假完成"

```241:245:backend-py/src/edith_backend/internal/agentrun/execution.py
EVIDENCE_NONE = "none"
EVIDENCE_READ_ONLY = "read_only"
EVIDENCE_METADATA = "metadata_only"
EVIDENCE_EXTERNAL = "external"
EVIDENCE_MUTATED = "mutated"
```

本次 `mutating_ok=200`（143 `run_command` + 51 `write_file` + 2 `git` + 2 `start_process` + 2 `kill_process`）、`external_ok=82`（65 `open_url` + 16 `click` + 1 `fill`），分类与能力声明完全对得上，`level=mutated` 判定正确。

### 4.6 trace 自身的可诊断性缺口

- 每个 `tracer.step` 自动计时（`tracer.py:222-223`），工具耗时、`result_chars`、`permission`、`kind`/`status` 都有 → **本次分析能做定量结论，靠的就是这些**。
- 但 `edith-trace show` 的文本输出**不打印 `input_digest`**：只看 `88.txt` 时，`result_chars=185` 重复 6 次只能"高度怀疑"是同一条命令；直到读 JSON 才发现确实是 `sleep 3; cat _diag.txt` 的原样重复。
- 没有"重复调用 / 无进展"计数器：`read_cache` 命中会打 `tool_cache_hit`，但写类重复没有任何统计，事后只能靠离线脚本发现。

---

## 5. 问题清单

| 级别 | 问题 | 证据 | 影响 |
|---|---|---|---|
| **P0** | 长任务上下文不压缩 | 357,897 tokens 全程无 `inline_compact`；78.66M tokens | 成本与延迟线性放大，逼近窗口时才有反应 |
| **P0** | 验证粒度过细（1 次编辑 = 1 组重启+刷新+快照+点击） | 46 次打开 `app.html`、31 次 `build.py`、323 轮 / 325 工具 | 69 分钟里大部分轮次在"看结果"而不是"改代码" |
| **P1** | 命令内嵌固定 `sleep` 轮询 | 47 条命令含 `sleep`，累计 625.7s | 10 分钟纯等待，且每等一次都要一轮 LLM |
| **P1** | 全文重写大文件 | 51 次写、352KB、最大 32KB | 每次重写把上下文推高一截，Q4 均值 334k |
| **P2** | 写/外部工具重复调用无检测 | `run_command`/`open_url` 不进 `read_cache`，同参重复 27 次无告警 | 重复劳动只能事后发现 |
| **P2** | 单轮单工具，无批处理 | 319/323 轮仅 1 个调用 | `asyncio.gather` 并发分支形同虚设 |
| **P3** | 计划驱动弱 | `plan_update` 仅 2 次 | 缺少阶段自检，"进度停滞"无从观测 |
| **P3** | trace 展示缺参数摘要 | `show` 不输出 `input_digest` | 复盘必须回读 JSON |

---

## 6. 建议（按性价比排序）

1. **给长 run 加"强制压缩"档**（`execution.py:1330` 附近）
   当前 `0.8 × window` 是"不能再跑工具"的红线，不是"该压了"的线。建议：`round % N == 0 && estimated_tokens > 0.3 × window` 时也触发一次 `inline_compact`（上限沿用 `MAX_INLINE_COMPACTS=3`）。本次在 20 万 tokens 时压一次，后续 200 轮每轮可省一半输入。

2. **把"验证"做成复合动作，而不是三步走**
   现状 `write_file → run_command(build) → open_url → snapshot` 至少 4 轮。可在 sandbox 侧提供 `verify_page(url, expect)` 之类的组合工具（构建 + 导航 + 截图 + 断言一次返回），或在提示层明确"一次修改只允许重建/刷新一次"。

3. **禁止在命令里 `sleep` 等就绪**
   `sandbox_run_command` 已有 60s 超时（`sandbox/tools.py:39`），但没有"就绪检查"原语。建议在工具描述与后端提示里引导：先 `sandbox_start_process`，再用端口探测/健康检查；或在 `run_command` 前置提示"检测到 `sleep` 时建议改用 start_process + 探活"。

4. **加"重复调用"软告警**（`execution.py:1700` 之后）
   对非只读工具也维护 `(name, args_digest)` 的最近调用记录：同参第 2 次起，在工具结果里追加一行提示（"该命令刚以相同参数执行，结果见上"），或至少写进 checkpoint 供 UI 显示。这不阻止合法重试，只让模型看见自己在重复。

5. **给长任务加进度/轮次软上限**
   323 轮虽未撞 1000，但已远超"合理单 run"体量。建议 `round > 150` 时向模型注入"请汇报进度或收尾"的提醒，并强制 `plan_update` 一次，让停滞可见。

6. **补 trace 的可诊断字段**
   - `show` 默认输出 `input_digest`（或至少 `args_len` + 首 40 字符）；
   - 在 step metadata 里记 `dup_of_seq`（本次调用与哪一步参数相同），事后无需离线比对；
   - 目前缺"工具重试次数"字段（`retryable` 只是语义标记），建议在 `tool_call` step 上补 `attempt`。

---

## 7. 附：统计口径

- 步骤解析：trace JSON `steps[]`，`type=tool_call / llm_call`；`duration_ms` 由 `tracer.step` 自动采集。
- "完全相同调用" = `(name, json.dumps(input_digest, sort_keys=True))` 相等。
- "同一页面" = 去掉 `?v=\d+` 缓存参数后按 URL 聚合。
- "sleep 命令" = `input_digest` 中匹配 `\bsleep\b` 的 `sandbox_run_command`。
- 时间构成：LLM 2,505.1s + 工具 1,613.0s ≈ 4,118s，与 `self_time_ms=4,130,030` 基本吻合（差值为未打点开销）。
