# Shell Job 改造上线后的两条 trace 复盘

- 数据源：`%APPDATA%\ETHOS\edith-v2.db`（`traces` + `trace_steps`）
- 导出样本：`docs/traces/50c165b4-….json`、`docs/traces/85070560-….json`
- 分析时间：2026-12-03，两条均为 `status=ok / end_reason=completed`
- 背景：12-02 完成 PR1–PR5（Job 记录、`shell_job`、日志读取、完成事件注入、`run_shell` 统一入口）

---

## 1. 一句话结论

**统一入口（PR5）被模型采纳了；Job 能力（PR1–PR4）一次都没被用到。**

两条 trace 共 209 次 shell 调用，`run_shell` 占 100%，`sandbox_run_command` 归零；但 `shell_job` 调用 **0 次**，`sleep` 仍在用（trace2 有 10 条，累计约 150s）。同时上下文压缩依然没有触发，单条 run 仍烧掉 4,171 万 tokens。

---

## 2. 两条 trace 的画像

| 指标 | `50c165b4`（重活） | `85070560`（验证+等待） |
|---|---|---|
| 时间 | 19:37:40 → 21:03:36（85m56s） | 21:46:49 → 22:01:27（14m38s） |
| LLM 轮次 / 工具调用 | 181 / 185 | 103 / 116 |
| tokens 合计 | **41,714,823**（均值 230,469，峰值 379,356） | 6,911,898（均值 67,106，峰值 109,492） |
| LLM / 工具耗时 | 2,271s / 2,868s | 419s / 444s |
| 工具构成 | `run_shell` 161、`write_file` 18、`plan_update` 4、`list_files` 1、`send` 1 | `run_shell` 48、`snapshot` 26、`open_url` 14、`click` 13、`read_file` 7、`write_file` 3、`plan_update` 2、`get_url` 2、`list_files` 1 |
| 工具失败 | 0 | 0 |
| 同参重复 | 0 | **24 次（9 组）** |
| sleep 命令 | 0 | **10 条** |
| 后台执行 | 0 | 1 次（`python3 -m http.server 8765`） |
| `shell_job` | 0 | **0** |

---

## 3. PR5 生效的证据

- `sandbox_run_command` 在两条里都是 **0 次**，`sandbox_start_process` 也是 0 次；模型一律走 `run_shell`。
- 后台执行用的是新参数：`{"command": "python3 -m http.server 8765 --bind 127.0.0.1", "runInBackground": true}`。
- 说明"一个工具覆盖前台/后台"的形态被接受，旧名字没有形成分流。

---

## 4. PR1–PR4 完全落空的证据

### 4.1 起了后台服务，却从不查它

trace2 用 `run_shell(runInBackground=true)` 起了 `http.server 8765`，然后：

```
sleep 11; echo ok      ×3
sleep 13; echo ok      ×2
sleep 10 / 12 / 9      ×3
sleep 28 / 32; echo ok ×2      ← 最长 35.5s
```

共 10 条 sleep、约 150s，占该 run `run_shell` 总耗时（411s）的 36%。**没有任何一次 `shell_job(status/logs/wait)`**——Job 已经能回答"起来没有、退出码多少、日志说了什么"，但模型仍在用"睡一会儿再看"。

### 4.2 完成事件注入没有落点

`job_events_notified` 只会在 Job 进入终态后被 drain 到；而这里没有任何 Job 被查询/等待，后台服务一直跑到 run 结束被回收。PR4 的注入点一次都没被触发。

### 4.3 结论

**工具存在 ≠ 工具会被使用。** 当前只有工具描述里的一句话引导，模型没有采纳。这不是实现问题，是"采纳率"问题。

---

## 5. 仍未解决的老问题

### 5.1 上下文压缩依旧不触发

| run | 起点 | 峰值 | 分段均值 |
|---|---|---|---|
| `50c165b4` | 13,999 | **379,356** | 61,579 → 213,693 → 291,806 → 351,488 |
| `85070560` | 25,402 | 109,492 | 37,844 → 54,687 → 75,241 → 95,760 |

`50c165b4` 的峰值已经超过启动压缩阈值（300k），但 run 内预算仍是 `0.8 × window − tools ≈ 780k`，所以整个 run 一次都没压缩。4,171 万 tokens 里，前 100 轮之后每轮都在重发 30 万级上下文。

### 5.2 浏览器同参重复（trace2）

| 调用 | 次数 |
|---|---|
| `browser_get_page_snapshot {"max_elements":200}` | 10 |
| `browser_get_page_snapshot {"max_elements":60}` | 6 |
| `browser_get_page_snapshot {}` | 3 |
| `browser_get_page_snapshot {"max_elements":40}` | 3 |

22 次快照里 19 次是重复参数。这里**不能**用只读缓存解决（会拿到过期 `observation_id`），但可以判断"页面没变"并回一句提示。

### 5.3 trace1 用 shell 改源码，每次 30–38s

慢命令 Top10 里有 6 条是：

```bash
cd /home/user/workspace/119bebb… && python - <<'PY'
import io
p='src/engine.js'; s=io.open(p,encoding='utf-8').read()
...
```

用 heredoc 里的 Python 改 JS 源码，单次 34–38s；而 `sandbox_write_file` 只有 18 次、总耗时 0.9s。同一件事，走文件工具是毫秒级，走 shell 是半分钟。

同时 trace 里出现 `/home/user/work/probe`、`workspace/119bebb…/home/user/work/probe` 这类路径，以及 `cmd //c "cd"`、`powershell -NoProfile -Command "Get-Location"`、`find /c -maxdepth 6`（60.6s 全盘搜索）——说明模型一度搞不清"文件工具看到的路径"和"shell 里看到的路径"是不是同一个地方。

### 5.4 单次命令偏长

`50c165b4` 的 161 次 `run_shell`：中位 16.8s、均值 17.8s、`>30s` 16 次。除上述 36s 改文件外，还有 npm pack、curl 下载 three.js、CDP 探针、`node build.mjs`——这些是真实工作，但**全部串行**，每次都要一轮 20–30 万 token 的模型请求来发起。

---

## 6. 建议（按收益排序）

1. **把 sleep 变成"被工具层看见的错误习惯"**
   `run_shell` 检测到命令形如 `sleep N; ...` 且该会话存在 RUNNING Job 时，在结果里加一行：
   "检测到固定等待。用 shell_job(action='wait', jobId=...) 由服务端等待，不占模型轮次。"
   只提示、不改写命令（改写会破坏用户意图）。

2. **后台启动时把下一步写进返回值**
   `_start_background` 的返回里加 `nextStep: "用 shell_job(action='wait', jobId=..., waitMs=10000) 等服务就绪，不要 sleep"`。模型对"工具返回值里的指令"采纳率明显高于系统提示。

3. **压缩阈值下调**
   实测 379k 仍未压缩。建议 run 内预算从 `0.8` 降到 `0.5`（或加"每 60 轮且 >0.35"的第二触发条件），并把压缩前后 token 一起记进 trace——目前只有 `msgs_before/after`，无法量化收益。

4. **补"等待就绪"原语**
   `sleep 11; echo ok` 的本质是"等服务监听端口"。给 `shell_job` 加 `wait_for_port` / `wait_for_http`（或 `run_shell` 的 `until` 参数），把 150s 的盲等变成一次有超时的探测。

5. **同参快照提示"页面未变化"**
   连续两次 `snapshot` 且 URL + DOM 指纹未变时，返回 `unchanged: true` 与上一次的元素列表，而不是再解析一遍。

6. **排查 shell 改文件 36s 的根因**
   先确认是不是 srt 包装的固定开销（用 `run_shell "echo hi"` 计时对比），再决定是优化启动，还是在工具描述里明确"改文件必须用 `sandbox_write_file`"。

---

## 7. 附录：统计口径

- 轮次/工具：`trace_steps.type ∈ {llm_call, tool_call}`
- tokens：`llm_call.metadata.tokens` 之和（供应商上报值）
- "同参重复"：`(name, json.dumps(input_digest, sort_keys=True))` 相等
- "sleep 命令"：`run_shell` 的 `command + args` 中匹配 `sleep`
- 工具耗时：`trace_steps.duration_ms` 之和
