# Shell Job 改造 · PR 拆分与验收

> 目标：在**不改动现有前台/后台语义**的前提下，把 `sandbox_start_process` 的"起了个进程"升级成"可查询、可等待、可读日志、可被感知完成"的 Job。
> 依据：`internal/sandbox/{local,processes,process_store}.py`、`internal/agentrun/execution.py`、`internal/permissions/catalog.py`。
> 原则：先补底层事实（状态/退出码），再加工具壳；每一步都能独立回滚。

## 现状核查结论（改造的前提）

| 事实 | 证据 | 影响 |
|---|---|---|
| 后台进程退出后**退出码被丢弃** | `processes.reap()` 的 `on_exit` 是无参回调；`local.py` 传的 lambda 写死 `exit_code=0` | 必须改签名，否则 Job 永远"成功" |
| `list()` 会**主动摘除**已退出条目并落盘 | `BackgroundRegistry.list()` 中 `_still_same` 失败即 `pop` + `_persist_locked()` | 状态证据不可逆丢失，Job 不能建在台账上 |
| 日志路径**不进** `list()` 返回 | `LocalCommands.list()` 只回 `pid/cmd/cwd` | 模型拿到 pid 后无法定位日志 |
| 后台无总超时 | `run(background=True)` 不传 `timeout` | 挂死任务无人回收 |
| run 结束**不回收**后台进程 | `main.py:360-364` 注释 + `release_all()` 只在后端退出时调用 | Job 生命周期跨 run，`wait` 不能用单次 run 的 Event |
| 日志写入方式不能改成 PIPE | `local.py:1278-1285` 记录了 `DEVNULL` 导致 srt 秒退的实测 | 限流只能作用于"读取"，不能作用于"写入" |

---

## PR1 · Job 记录 + 退出码回传（不动工具，不动模型可见面）

**目标**：让"后台进程结束了、退出码是多少、什么时候结束的"成为可查询的事实。

### 改动

1. **新增 `internal/sandbox/jobs.py`**

```python
class JobStatus(StrEnum):
    RUNNING = "running"
    EXITED = "exited"
    FAILED = "failed"
    STOPPED = "stopped"
    TIMED_OUT = "timed_out"
    UNKNOWN = "unknown"      # 重启后无法确认

@dataclass
class Job:
    job_id: str              # job_<8hex>
    pid: int
    cmd: str
    cwd: str
    owner: tuple[str, str]   # (user_id, session_id)
    status: JobStatus
    exit_code: int | None
    started_at: float
    finished_at: float | None
    log_path: str
    create_time: float | None
    executable: str
```

2. **`processes.reap()` 签名改为 `on_exit: Callable[[int | None], None]`**，在 `_wait_quietly` 里 `await proc.wait()` 之后取 `getattr(proc, "returncode", None)` 传入。

3. **`local.py` 的 background 分支**：`register()` 之后创建 Job（`jobs.create(...)`），`reap` 的回调改为
   `lambda code: jobs.finish(job_id, code)` + 原有 `isolation.finish(exit_code=code or 0, outcome="exited")`
   —— 注意原有审计写死 0 的行为要一起修，这是本次唯一会改变既有审计数据的地方。

4. **`BackgroundRegistry.list()`**：摘除条目时调用 `jobs.mark_gone(pid, verdict)`，把 `gone` / `reused` 落到 Job 上（`exit_code=None, status=UNKNOWN` 或 `EXITED`），**不删 Job**。

5. **`jobs.sweep()`**：每会话保留最近 50 条或 24 小时，超出按 `started_at` 淘汰；在后端退出时与 `release_all()` 一起调用。

6. **持久化**：新增 `process_store` 同一套锁/审计模式的 `job_store`（`data_root/sandbox/jobs.json`），或直接在 `process_store` 里加一个 `jobs` 段——**建议前者**，避免把"活进程索引"和"历史记录"混在一个文件的合并写逻辑里。

### 关键取舍（写进代码注释）

- **退出码只在同进程内可靠**：`reap` 的 task 活着才能拿到 `returncode`；后端重启后被 `recover()` 判为 `gone` 的 Job，退出码一律 `None` + `status=UNKNOWN`，**不得猜成 0**。
- **被我们自己 kill 的 Job**：`exit_code` 不可信（Windows 上 `taskkill /F` 常回 1），`status` 以 `STOPPED` 为准，`exit_code` 只作参考。
- **台账仍是唯一活进程真相**，Job 只是它的历史投影；两者不一致时以台账为准（`_still_same`）。

### 测试（`tests/test_shell_jobs.py`）

- `test_background_exit_code_captured`：`bash -lc "exit 7"` → 等 1s → Job `status=EXITED, exit_code=7`。
- `test_foreground_exit_code_unchanged`：`sandbox_run_command` 行为不变（`exitCode=7`）。
- `test_list_preserves_job_after_exit`：进程退出后 `list_processes` 看不到，但 `jobs.get()` 仍能查到终态。
- `test_kill_marks_stopped`：`kill` 后 Job `status=STOPPED`，且**不因 exit_code=1 判成 FAILED**。
- `test_restart_marks_unknown`：手工写一条 `running` 的 job 落盘 → `recover()` 后 `status=UNKNOWN`。
- `test_job_sweep_caps_history`：写入 60 条 → 淘汰后剩 50 条。

### 验收口径

同一 trace 重放：后台任务结束后，能在不执行任何 shell 的情况下读到 `exit_code`。

---

## PR2 · `shell_job` 工具（status / wait / stop）

**目标**：给模型一个查询当前状态的手段，替代 `sleep 3; cat _diag.txt`。

### 改动

1. **`internal/sandbox/tools.py`**
   - `tool_definitions()` 增 `shell_job`，参数：`action`（枚举 `status|wait|stop|list`）、`job_id`、`wait_ms`（默认 0，上限 30000）。
   - 新增 `_op_shell_job(self, args)`：不依赖 sandbox 实例（只读 Job 记录 + 日志），因此**不要**加进 `_WORKSPACE_SCOPED_TOOLS`。
   - `list_processes` / `kill_process` 保持不变（PR5 再统一）。

2. **`internal/permissions/catalog.py`**：新增
   - `"shell_job": _F({Capability.READ})` —— 它只读状态；`stop` 是终止进程，**不能算 READ**。
   - 正确做法：按 `action` 细分（参照 `_REFINERS` 机制），`status/wait/list` → `{READ}`，`stop` → `{WRITE, EXEC}`。
   - 漏了这一步，工具会被 `capability_unknown` 直接拒绝——这是 ETHOS 权限层的硬约束。

3. **wait 的实现必须用轮询，不能用 `asyncio.Event`**：
   Job 可能由**上一个 run** 创建（`main.py` 明确 run 结束不回收），跨 run 没有共享的 Event。服务端内部 `while elapsed < wait_ms: if job.finished: break; await asyncio.sleep(0.2)`，超时返回当前状态。这段等待**不占模型轮次**，是本次改造的核心收益。

4. **返回值**：`{job_id, status, exit_code, duration_ms, cmd, cwd, log_path, log_tail, total_bytes}`，`log_tail` 默认 8KB（PR3 补增量）。

### 测试（`tests/test_shell_job_tool.py`）

- `test_status_running_then_exited`：`sleep 2` 任务，立即 `status` → `running`；1.5s 后 → `exited/0`。
- `test_wait_returns_early`：`wait_ms=10000` 的任务 300ms 结束 → 实际返回 < 1s。
- `test_wait_timeout_returns_running`：`sleep 5`，`wait_ms=500` → `running`，且不抛异常。
- `test_wait_cross_run`：run A 起任务 → run B 的 `shell_job(wait)` 能等到（验证不依赖 Event）。
- `test_stop_requires_write_capability`：只读档下 `action=stop` → `permission_denied`；`status` 仍放行。
- `test_unknown_job_id`：返回 `command_error`（`retryable=True`）+ 提示用 `list`，**不要**返 `tool_failure`。

### 验收口径

同一 trace 重放：`sleep ...; cat` 模式调用次数下降，且不出现"等满 timeout 才返回"。

---

## PR3 · 日志读取：尾部 / 增量 / 上限

**目标**：让模型按需读日志，而不是把整段构建输出塞进上下文。

### 改动

1. **写入侧不改**（保持文件直写）。理由写在注释里：`DEVNULL` 会让 srt 秒退（`local.py:1278-1285`），`PIPE` 则要求父进程持续读，否则子进程写满缓冲阻塞；文件直写是唯一"既不阻塞、又不丢日志"的形态。

2. **读取侧**：`internal/sandbox/job_logs.py`
   - `read_tail(path, max_bytes=8192)`：按字节从尾部倒读，避免整文件加载。
   - `read_since(path, offset)`：返回 `(chunk, next_offset, total_bytes)`，供 `action=logs` 的增量读。
   - 单次返回量硬上限 8KB；`truncated=true` 时给出 `next_offset`，模型可续读。

3. **磁盘侧兜底**：`jobs.sweep()` 里检查单会话日志目录总大小，超阈值（建议 256MB）记 `log_over_budget` 审计并**停止新任务写入新日志**（而不是删正在写的文件——Windows 上删除被占用句柄会失败）。

4. **`shell_job(action="logs", job_id, offset=None)`** 暴露上述接口。

### 测试（`tests/test_job_logs.py`）

- `test_tail_reads_last_8k`：写 1MB → 返回 8192 字节且是尾部。
- `test_incremental_offset`：连续读两次，第二次只拿到增量，`total_bytes` 单调递增。
- `test_utf8_boundary`：在中文多字节字符中间截断时不产生乱码（按字节切后 `errors="replace"` 或回退到字符边界）。

### 验收口径

同一 trace 重放：单次日志读取字符数 ≤ 8192，且长构建不再整段进上下文。

---

## PR4 · 完成事件注入（下一轮消费，不唤醒）

**目标**：后台任务结束时，Agent 在下一轮"顺便知道"，不需要轮询。

### 改动

1. **`jobs.drain_completed(owner)`**：返回上次 drain 之后进入终态的 Job 列表并清空队列（进程内队列，落盘不参与）。跨重启的历史事件**不重放**，避免模型看到几天前的完成通知。

2. **`execution.py` 循环入口注入**（在 `for _round in range(MAX_TOOL_ROUNDS)` 开头、`budget` 计算之前）：

```1319:1321:backend-py/src/edith_backend/internal/agentrun/execution.py
    for _round in range(MAX_TOOL_ROUNDS):
        # C1 历史不可变审计：裁剪已在结果诞生时完成，这里只读、不改写历史。
        oversized = _audit_oversized_tool_results(messages)
```

   在 `oversized` 之后插入：取 `drain_completed`，非空则 `messages.append({"role": "system", "content": render_job_events(...)})`。

3. **格式**：一条 system 消息，列出 `job_id / status / exit_code / 耗时 / log_path`，并明确"日志用 `shell_job(action='logs')` 读取，不要重复执行原命令"。**不塞日志正文**，否则一次完成通知就把上下文推高几 KB。

4. **收敛约束**：
   - 同一 Job 只注入一次（drain 语义）。
   - 若本轮已经因为预算 break，则不注入（消息不会再被发送）。
   - 注入的消息是 `system` 而非 `user`，避免污染"当前用户消息 = messages[-1]"的初始约定（该约定只作用于 `build_messages` 的首次构造，后续轮次已追加 assistant/tool 消息，因此安全）。

5. **不要做"主动唤醒"**：本轮 run 已经 `completed` 时，完成事件留在队列里，下次用户发言时随首轮注入。唤醒需要新的 run 调度能力，超出本次范围。

### 测试（`tests/test_job_completion_injection.py`）

- `test_completion_injected_next_round`：mock `drain_completed` 返回一条 → 下一轮 `messages` 末尾出现 system 消息，且只在同一轮出现一次。
- `test_drained_once`：连续两轮调用，第二轮不再注入。
- `test_event_not_injected_on_budget_break`：预算耗尽 break 时不追加。
- `test_no_log_body_in_event`：注入内容字符数 < 500（防止日志正文混入）。

### 验收口径

同一 trace 重放：后台任务结束后，模型不再执行 `sleep`/重复命令确认完成。

---

## PR5 · `run_shell` 统一入口（形态整理，最后做）

**目标**：减少"该选前台还是后台"的决策成本。**纯增量，不删旧工具。**

### 改动

1. 新增 `run_shell`：`{command, args, envs, cwd, run_in_background, timeout_ms}`。
   - `cwd` 只允许工作区相对路径（复用 `workspace_path` 的越权校验；当前 `run_command` 没有 cwd 参数，新增时必须走同一套校验，**不能只拼字符串**）。
   - `run_in_background=false` → 直接复用 `_op_sandbox_run_command` 的实现（**不复制**，抽成 `_execute_foreground`）。
   - `run_in_background=true` → 复用 `_op_sandbox_start_process` + Job 创建，返回 `job_id`（同时保留 `pid/log_path` 兼容）。
2. `sandbox_run_command` / `sandbox_start_process` 保留为薄别名，工具描述里标注 "deprecated, use run_shell"。下线要等会话历史里不再出现旧名字（可用 trace 统计旧名调用量决定）。
3. **`git` 拦截逻辑抽成 `_reject_git_program(command)`**，两个入口共用；同时在结果里保留原有 `retryable=True` 语义。
4. `timeoutMs` 默认 3 分钟、下限 90 秒、上限 30 分钟（与 Cyrene 对齐）：**越界钳制到边界并在响应里回报 `timeoutClampedToMs`**（不拒绝——模型凭直觉传的小值抬到下限即可，直接报错只会多烧一轮）；**非正数与非整数**直接 `command_error`，不进入执行。新旧入口共用同一份解析逻辑。

### 测试（`tests/test_run_shell_tool.py`）

- `test_foreground_parity`：同一命令经 `run_shell` 与 `sandbox_run_command` 返回结构等价（`exitCode/stdout/stderr`）。
- `test_background_returns_job_id`：`run_in_background=true` → 有 `job_id`，且 `shell_job(status)` 可查。
- `test_cwd_escape_rejected`：`cwd="../../.."` → 越权错误，不执行。
- `test_git_blocked_both_entries`：两个入口都以 `command_error` 拒绝 `git`。
- `test_timeout_clamped`：`timeout_ms=99999999` → 被钳到上限。

---

## 依赖与排期建议

```
PR1 (Job+exit code)  ──►  PR2 (shell_job)  ──►  PR3 (logs)
                              │
                              └─► PR4 (完成事件注入)
PR5 (run_shell) 依赖 PR1/PR2 已稳定，独立可并行
```

- PR1 是**唯一**需要动 `processes.py` 的改动，风险集中在这里（含一处既有审计数据修正）。
- PR2 之后模型就有了替代 `sleep` 的手段，可以先放出去观察；PR4 才是"消除主动轮询"的收尾。
- PR5 放最后，因为它只改变"模型看到几个工具"，不改变执行能力。

## 不建议做的事

1. **不要为了让 `list_processes` 直接变成 job 列表**而改它的返回结构——它在会话删除、UI 面板、`release` 流程里都有消费方，改结构会连带影响三处。
2. **不要把 Job 状态存进 `process_store`**：那个文件的合并写逻辑是为"活进程"设计的，加入终态记录会让 `recover()` 把历史 Job 当孤儿重新报警。
3. **不要用 PIPE 替换日志文件**（原因见 PR3）。
4. **不要在 `shell_job` 里做同参去重或自动重放**：`stop` 是不可逆操作，`status` 又必须新鲜，两者的缓存语义完全相反。

## 总体验收（对齐效率基线）

| 指标 | 基线（云上花房 trace） | 目标 |
|---|---:|---:|
| 显式 `sleep` 命令 | 47 | ≤ 5 |
| `run_command` 调用 | 143 | 下降 40% |
| 单轮平均耗时 | 7.8s | 不劣化 |
| 后台任务"完成即可知" | 否 | 是（下一轮注入） |
| 后台退出码可查 | 否 | 是 |
| 日志单次进入上下文 | 最多 12000 字符 | ≤ 8192 字节且可增量 |
