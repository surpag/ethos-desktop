# Windows 上 ASRT 每条命令的启动开销调查

> 调查日期：2026-12-11
> 触发场景：`云上花房` 任务的第二次 Agent Run（`request_id 609ea03c`）
> 结论层次见文末「证据等级说明」——本文严格区分 **已验证 / 合理推断 / 待验证**。

## 1. 问题背景

`云上花房` 那次 run 一共跑了 **70.82 分钟**，但其中：

| 项 | 数值 |
|---|---|
| `llm_call` 97 次 | 308.0 s（7.2%） |
| `tool_call` 100 次 | 3 925 s（92.4%） |
| └ `run_shell` 47 次 | **3 922.8 s** |
| └ `sandbox_edit_file` 22 次 | **0.9 s** |

47 条 shell 命令平均 **83.5 秒**，而它们的内容是 `grep`、`sed -n`、`cat`、`node tools/xxx.mjs` 这类几秒钟就该结束的东西。

同一时间窗口内，文件工具的表现形成鲜明对照：

| 工具 | 次数 | 总耗时 | 单次均值 |
|---|---|---|---|
| `sandbox_edit_file` | 22 | 0.9 s | **42 ms** |
| `sandbox_read_file` | 17 | ~0 s | — |
| `run_shell` | 47 | 3 922.8 s | **83 500 ms** |

**同一个 run 里，走文件工具是毫秒级，走 shell 是分钟级。** 这个量级差异指向执行链路本身，不是命令内容。

### 1.1 命令耗时的分布特征

```
合计=3922.8s  均值=83.5s  中位=79.8s  p10=74.5s  p90=93.5s  max=129.5s
```

**p10 就有 74.5 秒**，说明这不是"少数命令很慢"，而是每条命令都有一个固定下限。这类分布是固定开销的典型形状，与"命令本身耗时长"有本质区别。

## 2. 实验环境

| 项 | 值 |
|---|---|
| OS | Windows（`sys.platform == win32`） |
| ASRT 版本 | `0.0.83` |
| `srt` CLI | `D:\nodejs\srt.CMD`（批处理包装，实际执行 `srt-win.exe`） |
| `srt-win.exe` | `D:\nvm\v22.20.0\node_modules\@anthropic-ai\sandbox-runtime\vendor\srt-win\x64\srt-win.exe` |
| Node | `v22.20.0` |
| Shell | `C:\Program Files\Git\bin\bash.exe`（Git for Windows） |
| 策略文件 | `%APPDATA%\ETHOS\isolation\policies\55c8c21c8eade8af.json` |

策略中 `allowWrite` 指向的三个路径及其规模：

| 路径 | 文件数 | 目录数 | 体积 |
|---|---|---|---|
| 沙箱根 `%APPDATA%\ETHOS\sandbox\local-user\e2ba012c-…` | **91 609** | 13 897 | 3 852.7 MB |
| 工作区 `D:\agent\testhh` | 53 | 5 | 3.8 MB |
| `.isolation-tmp` | 0 | 0 | 0 |

### 2.1 测量方法说明

早期有一版测量因为调用形态不对而全部失败，记录在此以免重蹈覆辙：

- 用 `cmd /d /s /c <整条命令行>` 传参时，引号被 cmd 原样保留，`srt` 收到的 settings 路径带引号，报 `does not exist`；
- `bash` 经 cmd 直调时 `rc=1`，是 bash 根本没跑起来，而不是执行失败。

最终采用的形态与生产一致：`bash` 直接 `CreateProcess`；`srt` 落成 `.bat` 再执行（`srt.CMD` 本身就是批处理，所以这条链等价）。

### 2.2 口径声明

**本文所有耗时均来自上表这一台机器、这一份策略配置。** 换硬件、换 Windows 版本、换策略内容都可能得到不同数字。

下文出现的"约 115 秒"应读作**「在当前 Windows 环境与测试配置下，连续测试观察到约 115 秒的稳定启动开销」**，而不是「所有机器、所有配置下都是 115 秒」。

定性层面的观察（开销随命令数叠加、与命令内容无关、无冷热差异、与 `allowWrite` 目录规模无关）**同样只在这一台机器上验证过**；换环境是否成立，尚未验证，不应作为通用结论引用。

## 3. A–E 对照实验

| 实验 | 内容 | 耗时 | 说明 |
|---|---|---|---|
| A1 | 裸 `bash <script:true>` | **194 ms** | 不经 srt、不经 cmd |
| A2 | 裸 `bash <script:grep 40 行>` | **294 ms** | 真实命令规模 |
| B | `srt --settings <真实策略> -c '"bash" "diag-true.sh"'` | **129 173 ms** | 首次 |
| D | 同上，脚本换成 grep | **115 435 ms** | 命令内容不影响量级 |
| E1 | 连续第 1 次 | **114 441 ms** | — |
| E2 | 连续第 2 次 | **115 143 ms** | — |
| E3 | 连续第 3 次 | **114 504 ms** | — |

### 3.1 结论一：命令本身不是成本（已验证）

`true` 与 `grep 40 行` 都走 srt，耗时分别是 115 秒与 129 秒——**命令内容几乎不影响总耗时**。同一批命令不经 srt 只要 194–294 毫秒。

### 3.2 结论二：没有冷热启动差异（已验证）

连续三次相差不到 700 ms（114.4 / 115.1 / 114.5 秒）。**不是"首次初始化后可以复用"，而是每次都完整重做。**

### 3.3 结论三：与 `allowWrite` 的目录规模无关（已验证）

单一变量对照——只把 `allowWrite` 换成一个空目录，其余字段逐字复制：

```
real.allowWrite  = [沙箱根(91,609 文件), D:\agent\testhh, .isolation-tmp]
small.allowWrite = [空目录]
real  = 116 139 ms
small = 117 862 ms
差    = -1 723 ms   （噪声范围内）
```

**缩小或放权 DACL 对性能没有影响。** 这一条同时说明：为了性能去放宽文件权限，是无效且有害的。

## 4. 耗时拆解

### 4.1 `wfp verify` 稳定占约 32 秒（已验证）

| 命令 | 耗时 |
|---|---|
| `srt-win wfp status` | **50 ms** |
| `srt-win wfp verify --target 127.0.0.1:1` | **32 928 ms** |
| 同上，第二次 | **32 282 ms** |

`srt -d` 日志显示这 32 秒花在 20 条 egress probe 上（`plain` / `anonymous` / `deny-only user SID` / `low integrity` / `untrusted integrity` × socket 在 token 前后 × loopback / LAN）。

它为什么存在，日志第一行就说清了：

```
[Sandbox Windows] wfp status cannot-read (non-elevated):
  FwpmFilterCreateEnumHandle0: 0x00000005 (BFE filter enumeration is admin-only);
  elevation required for filter enum — run `srt-win wfp verify` for a behavioral check
```

**非提权进程读不到 BFE 过滤器状态，只能退化成跑真实网络探测来"行为验证"。**

### 4.2 ACL 这一段没有实际写入（已验证）

```
[Sandbox Windows] acl grant --persistent exit=0: 3 root(s):
  0 DACL write(s), 3 path(s) unchanged, 0 written without a walk of the tree
```

`0 DACL write(s)` / `3 path(s) unchanged` —— 这段几乎不耗时，与 3.3 的对照实验互相印证。

### 4.3 剩余约 83 秒尚未定位（待验证）

115 秒减去已定位的 32 秒，还有约 83 秒。`-d` 日志只给阶段顺序、不给时间戳。候选来源：

| 候选项 | 依据 |
|---|---|
| `acl grant` 的 `11 path(s) (10 fresh, 4 already held)` —— broker 重建 | 日志出现，且每次 `10 fresh` |
| `CreateProcessWithLogonW` 以 `srt-sandbox` 账户创建子进程 | `srt-win wfp verify --help` 明写用它 |
| mux proxy 启动两个监听器（`127.0.0.1:60080` / `60081`） | `-d` 日志末尾 |

这三者哪个是主因，**目前没有直接证据**。要定位需要 ETW / Process Monitor 抓一次启动过程。

### 4.4 时间段总账（本机实测口径）

```
约 115 s（一次 srt 启动，本机实测）
├── 32 s   已定位：wfp verify（20 条 egress probe）
├──  ~0 s  已确认：acl grant（0 DACL write）
├──  ~0.2 s 命令执行本身（A1/A2 实测）
└── 83 s   未定位
```

## 5. 生命周期分析

### 5.1 ETHOS 每条命令都是一个全新的 srt 进程（已验证）

```761:769:backend-py/src/edith_backend/internal/sandbox/local.py
    async def _spawn(
        self,
        argv: list[str] | str,
        work_dir: Path,
        env: dict[str, str],
        *,
        log_path: Path | None = None,
    ) -> asyncio.subprocess.Process:
```

`ExecPlan.argv` 由 `manager.plan()` → `asrt.build_argv()` 逐次构造，`_spawn` 每次起新进程，**没有任何进程复用或会话保持**。

进程退出 = session 结束；下一条命令 = 新 session = 重新 `wfp verify` + `acl grant` + 起代理。

### 5.2 但后端能力探测**没有**重复支付（已验证）

```118:125:backend-py/src/edith_backend/internal/isolation/manager.py
def resolve() -> BackendCapability:
    """选定后端并缓存。不可用时抛 `SandboxUnavailable`（而不是返回 None）。"""
    global _resolved, _failure
    if _resolved is not None:
        return _resolved
```

`verify_asrt()`（真跑一次 echo 的行为验证）、`win_acl.ensure_deny()` 都只在首次 `resolve()` 时执行，之后走进程级缓存。

**所以 83.5 秒/条里没有 ETHOS 侧的重复验证，全部来自 srt 自身。**

### 5.3 srt 没有可复用的长驻模式（已验证）

| 能力 | 是否存在 |
|---|---|
| `daemon` / `serve` / 长驻模式 | **无**（`srt --help` 只有 `windows-install` / `windows-uninstall` / `proxy`） |
| `--control-fd` | 配置热更新通道，不是复用执行会话 |
| `broker` | 在 `srt-win.exe`（Rust）内，`dist/` 下 4 个 JS 文件中 `broker` 关键字出现 **0 次** |

日志 `recovery pruned 0 dead broker(s), revoked 0 orphan ACE(s)` 说明上一次的 broker 已经正常退出，**没有残留可复用**。

> 2026-12-20 注：这里说的是 srt 没有"把一条命令发给已有 session"的 CLI 模式；ETHOS 侧已在单条 `srt` 进程内用常驻 bash + 文件队列实现会话复用，见 §6.5。

### 5.4 上游设计意图与实际使用不匹配（合理推断）

上游源码 `windows-sandbox-utils.ts` 中 `verifyWindowsWfpEgress()` 的注释写的是：

> `initialize()` calls this once per session.

即设计意图是 **每 session 验证一次**。而 ETHOS 的 session 粒度等于**一条命令**：

```
上游设计：  1 session → 1 次 wfp verify → N 条命令
ETHOS 实况： 1 命令  → 1 次 wfp verify → 1 条命令
```

同一个固定成本被乘上了命令数量。

> 证据等级说明：上游注释与 ETHOS 每次新起进程都有直接证据；"ETHOS 因此每条命令都重新验证"由两者叠加推出，属于强推断——**我未在单次 run 中逐条统计过 `wfp verify` 的调用次数**，但 E1–E3 三次连续调用每次都落在 114–115 秒，与该推断一致。

### 5.5 两种口径不能混用

| 口径 | 数值 | 性质 |
|---|---|---|
| 本次 trace 实测：47 条 `run_shell` 累计 wall time | **3 922.8 s ≈ 65.4 分钟** | **实测** |
| 按本机约 115 s/次 摊算 47 条 | ~90 分钟 | **推算** |

两者相差约 25 分钟，原因至少有二：trace 里部分命令走的链路比我们的测量脚本短；单次启动成本本身在 74.5–93.5 秒之间波动（p10–p90），不是恒定的 115 秒。

**所以不能把 90 分钟说成"实测的纯启动时间"。** 对外引用请用实测口径 65.4 分钟；推算值只用于回答"合并命令能省多少"这类问题：

| 命令数 | 推算总耗时（按 115 s/次，仅作量级参考） |
|---|---|
| 20 条 | ~38 分钟 |
| 10 条 | ~19 分钟 |

这也解释了 `sandbox_edit_file` 上线后效果为什么显著：它**根本不进这条链路**，22 次调用共 0.9 秒。

## 6. 后续方向

按收益与风险排序，**目前不建议做的事**也一并列出。

### 6.1 向上游反馈「会话生命周期」问题（优先）

不是要求"缓存 WFP 验证结果"，而是请求**复用已经初始化的隔离会话**。两者安全含义完全不同：前者是跳过安全检查，后者是把该做的检查做一次并复用到 N 条命令。

详见附录 A 的 Issue 草稿。

### 6.2 减少 shell 命令数量（可立即执行，不改隔离层）

63 分钟这个量级下，把 47 条合并到 15 条就是省约 45 分钟。本次 trace 里约有 15 条是 `grep` / `sed -n` 读代码——这些本该走 `sandbox_read_file`（0.1 秒级）。

这是纯提示层 + 工具设计的工作，与隔离层无关。

#### 6.2.1 工具层补齐：`sandbox_grep`（2026-12-12）

**原始数据（口径先说清）**

| 项 | 数值 | 性质 |
|---|---|---|
| 本次 trace 里 `grep`（12 条 `-n` + 2 条 `-rn`） | 14 次 | 实测（`scripts/trace_metrics.py` 复算） |
| 本次 trace 里 `sed -n` | 1 次 | 实测（同上） |
| 这 15 条命令累计 wall time | **1 217.7 s ≈ 20.3 分钟** | 实测，占 47 条 shell 总耗时 3 922.8 s（≈65.4 分钟）的 **31%** |
| 另有 `cmd \\| grep …` 形式的管道过滤 | 8 条（`grep`）+ 1 条（`sed -n`） | 实测；**不在可替代范围内**，见下 |

**1 217.7 秒是这些命令在原始任务里的历史耗时，不是已经节省的时间。** 是否真能省下来取决于下一节的 A/B 结果，本文不预设结论。

**口径纠正（复算时发现）**：同一条 trace 里所有含 `grep` 的 shell 命令是 22 条，但其中 8 条是 `node xxx | grep -E …` 这种**过滤运行时输出**的用法——`sandbox_grep` 搜的是文件，替代不了它们。所以"可替代"的分母是 14 + 1，不是 22 + 1。混为一谈会把 A/B 的 B 组误判成"用了新工具但 grep 没减少"。

**缺口是什么**

`sandbox_read_file` 只能按行号读，回答不了「这个符号定义在第几行」。模型要的是定位，拿到行号后才好精确读那几行。缺了这一半，它只能起 shell —— 而每条 shell 在 Windows 上都是一次完整 session 初始化（§5.4）。这不是提示词问题，是能力缺口。

**新增工具**

`sandbox_grep(path, pattern, glob_pattern?, ignore_case?, literal?, max_matches?)`，只读能力（`Capability.READ`），返回 `{path, line, text}` 三元组，路径是工作区相对路径，可以直接喂给 `sandbox_read_file` / `sandbox_edit_file`。

安全设计（这几条是它能被放进工作区的前提）：

| 约束 | 为什么 |
|---|---|
| 默认跳过 `node_modules` / `.git` / `dist` 等目录 | 工作区里的 `node_modules` 常是指向宿主目录的联接，跟进去等于搜索整块磁盘 |
| reparse point 一律不进入、不读取 | `_sb.resolve()` 只校验**入口**路径，管不到遍历中途遇到的链接；文件链接指向 `%USERPROFILE%\.ssh\id_rsa` 就是数据外泄，不是性能问题 |
| 命中数上限 + 扫描文件数上限（均为硬上限，参数不能突破） | 无上限的一次搜索会直接撑爆上下文 |
| 正则非法 → `invalid_search` + `retryable`，提示 `literal=true` | 参数错误必须可自救，不能被当成工具故障 |
| 单文件读取失败只计入 `files_skipped` | 一个文件不可读不该让整次搜索失败 |

**已知副作用（有意为之）**：判断依据是 `FILE_ATTRIBUTE_REPARSE_POINT`，因此 OneDrive 云端占位文件、Server 去重文件也会被跳过。当前选择是"漏一个特殊文件"优于"越界读到工作区外"，若将来搜索范围扩展到同步目录，需要重新评估这条判据。

**测试状态（`backend-py/tests/test_grep.py`）**

| 检查项 | 证据 | 结论 |
|---|---|---|
| 目录联接不进入 | Windows 上真实创建 junction 并搜索 | 已验证 |
| 文件符号链接不读取 | `filenames` 分支级用例（标记为链接的文件必须从未被打开） | **部分验证**：真实文件链接用例在本机跳过 |
| 命中上限截断 | `truncated=True` + `hint` 断言 | 已验证 |
| 扫描文件数上限截断 | 压小上限后断言 `truncated=True` | 已验证 |
| 遍历/读取竞态 | 文件在 walk 之后、read 之前被删 | 已验证 |
| 不可读文件 | 注入 `PermissionError`，断言逐文件跳过 | 已验证 |
| 跨工作区越界 | `_scope_violation` 与 read/write 共用同一套授权 | 已验证 |

`25 passed, 1 skipped`，lint 无告警。**跳过的那条不是通过**：文件符号链接需要创建权限，本机当前权限配置下建不出来（管理员权限或开发者模式可能改变这一结果），所以"真实链接不被跟随"仍待有权限的环境或 CI 补跑。目录联接与文件链接在 `_iter_search_files` 里走的是两个分支，不能用前者替代后者。

**待 A/B 验证的假设**

> 提供原生搜索后，Agent 会减少对 Shell 的依赖，而不只是多了一个可选工具。

要回答这个问题，必须同时看三件事：`run_shell` 次数、**SRT 子进程启动次数**（两者不可互相代替——工具调了但后端是本机直通时，启动次数并不下降）、以及任务验收结果不退化。还要防一种假成功：模型调了 `sandbox_grep`，随后又用 shell grep 复核同一内容——工具变多了，shell 一条没少。为此 `_spawn()` 已在 trace 里记 `shell_spawns`（创建成功后 +1，失败记 `shell_spawn_failures`），`commands.run` 记 `isolation_backend`，两个字段一起才能说明"次数下降"是真实的。

**指标怎么算**（`backend-py/scripts/trace_metrics.py`，只读库，不写）

```
python scripts/trace_metrics.py --list                        # 先看有哪些 run
python scripts/trace_metrics.py --session <A会话> --label A -o a.json
python scripts/trace_metrics.py --session <B会话> --label B -o b.json
python scripts/trace_metrics.py --compare a.json b.json -o ab.md
python scripts/trace_metrics.py --session <sid> --dump-shell   # 逐条核对命令归类
```

口径已用这条 trace 验证过：脚本算出 `run_shell=47`、累计 `3 922.8 s`、`grep` 读文件 14 条、`sed -n` 读文件 1 条，与本文 §5.5 / §6.2.1 的数字一致；`--dump-shell` 可逐条复核，归类逻辑本身有回归测试（`tests/test_trace_metrics.py`）。报告里的"提示"只写能从数据直接推出的事（例如 B 组调了新工具但读文件型 grep 没减少→疑似假成功），任务验收结果留空由人填。

### 6.3 评估替代后端

`docs/os-sandbox.md` 中 `appcontainer` 尚未实现。如果 srt 在 Windows 上短期内无法提供长驻会话，AppContainer 值得重新评估。**但在上游有明确答复前不建议动手**——更换隔离后端的风险远大于性能收益。

### 6.4 暂不做的事

| 项 | 原因 |
|---|---|
| 升级 SRT | npm 最新即 `0.0.83`，仓库 `main` 也是 `0.0.83`，无修复版本可验证 |
| 提权读 BFE 状态 | 能省 32 秒，但需要 UAC 与常驻辅助进程，架构代价高于收益，且只解决 28% |
| 放宽 DACL / 缩小 `allowWrite` | **实测无效**（3.3），且破坏隔离边界 |
| Procmon 拆剩余 83 秒 | 不改变"每命令一个新 session"这个主结论；等上游反馈后再定 |

### 6.5 ETHOS 侧已落地：长驻会话复用（2026-12-20）

§5.3 的结论是「`srt` 没有长驻/复用 CLI 模式」，但它的另一面是：初始化只发生在
`srt` 进程启动时，`cleanupAfterCommand()` 只在进程退出时调用——**只要让一条
`srt` 进程里的 shell 活过多条命令，就不用等上游发新版本**。

- 实现：`backend-py/src/edith_backend/internal/sandbox/asrt_session.py`。一条
  `srt` 进程跑常驻 bash watcher；命令与结果走沙箱根下 `.isolation-cmd/session-<uuid>/`
  的**文件队列**（srt-win `exec` 是两跳登录启动，子进程 stdin 是 EOF，`bash -s` 不可行）。
  每条命令仍是独立的 `bash <payload>` 子进程（cwd 按命令设置、变量不跨命令），
  只是不再重建隔离会话。前台、`backend=asrt`、策略指纹一致、无逐命令 `envs` 才复用；
  其余仍走一次性路径。开关 `ETHOS_ASRT_SESSION_REUSE=0` 回退。
- 实测（真实 ASRT 0.0.83，2026-12-20）：会话就绪 130.5s；后续命令往返
  **1.0–2.7s**；`whoami`=`srt-sandbox`、写越界被拒、退出码保留、命令内 `cd`
  不泄漏、超时取消后会话保留。经 `LocalCommands.run` 的端到端验收见
  `docs/engineering/agent-execution-improvement.md` §9.3。
- 真实任务准对照（2026-12-20，`ab_run.py` 同一"Shell 超时链路"任务、`deepseek.v4.flash`、A 组快照，旧组 12-13 vs 新组）：
  `SRT 子进程启动` 23→1、`shell 累计耗时` 1657.7s→388.3s（首条 251.6s 含
  verify_asrt 130s + 会话启动 120s）、run 墙钟 1784s→501s（-71.9%）；两组
  trace 均 ok/completed、最终回答核心结论一致；该次新组 shell 次数 23→42、
  Token +50%，说明"去掉摩擦后模型更愿意用 shell"，故只引用 spawn/耗时/墙钟。
- 相关修正：`verify_asrt()` 的 `VERIFY_TIMEOUT_SECONDS` 从 120 提到 300——
  实测启动 115–150s 已经越过 120s，验证会被误判超时，后端 fail-closed 后整个
  会话拒绝执行 shell（2026-12-20 本机复现）。
- 未变：后台 `runInBackground=true`、逐命令 `envs`（git 服务端环境）仍一次性；
  上游 Issue 草稿（附录 A）仍值得提交：ETHOS 侧会话复用解决了自己的成本，
  但每个用户应用仍各自承担 100s+ 的初始化，根因在 srt 初始化耗时本身。

## 附录 A：上游 Issue 草稿

**标题**

```
Feature: Reuse Windows sandbox session across multiple command executions
```

**正文**

````markdown
## What we're seeing

On Windows (sandbox-runtime 0.0.83, `srt` CLI, Git Bash as the shell), we
consistently observe roughly **115 seconds of startup cost per CLI invocation**
on our test machine and configuration, regardless of what the command does.

The numbers below come from a single machine; we have **not** sampled other
hardware, Windows builds, or policy configurations, so the absolute figure may
differ elsewhere. We suspect the per-invocation cost pattern may also occur under
other configurations, but this has not yet been verified. Within this machine,
what we observed is: the cost is paid per invocation, does not shrink on repeat
runs, and does not depend on the command itself.

Measured on our machine, same settings file, back-to-back invocations:

| command            | wall time  |
| ------------------ | ---------- |
| bare `bash true`   | 0.19 s     |
| `srt … -c true`    | 129.2 s    |
| `srt … -c grep`    | 115.4 s    |
| 2nd consecutive    | 115.1 s    |
| 3rd consecutive    | 114.5 s    |

No cold/warm difference — each invocation repeats the full initialization.

Breaking it down with `-d` and by timing `srt-win` subcommands:

- `srt-win wfp verify --target 127.0.0.1:1` → **32.3 s**, stable across runs
- `srt-win wfp status` → **50 ms**
- `acl grant --persistent` → `0 DACL write(s), 3 path(s) unchanged` (essentially free)
- remaining ~83 s is unattributed from our side (`-d` gives stage order but no timings)

Also confirmed: shrinking `allowWrite` to an empty directory does not help
(116.1 s vs 117.9 s), so this is not ACL recursion over the tree.

## Why it matters

`windows-sandbox-utils.ts` says `initialize()` calls the WFP egress check
**once per session**. That's a reasonable design. But the CLI exposes no way to
keep a session alive, so a host that needs to run N commands must start N
processes and pay N × initialization.

Our agent runtime executes shell commands one at a time. In one real agent task,
47 shell invocations accumulated approximately **65 minutes** of `run_shell`
wall time. Our isolated measurements observed roughly 115 seconds of startup cost
per invocation under the tested configuration, suggesting that repeated session
initialization may account for a substantial part of that overhead.

For reference, the same commands run outside the sandbox in the hundreds of
milliseconds (we sampled 194 ms for `true` and 294 ms for a 40-line `grep`).

## What we're asking for

Not a way to skip the WFP check — we want the check to happen once and be
reused. Concretely:

1. Is there a supported way to keep one sandbox session alive and submit
   multiple commands to it (long-lived process, IPC, or a control channel)?
2. Does `--control-fd` already provide this, or is it limited to config updates?
3. If a session is reused, how should cleanup work at session end (child
   processes, ACL grants, WFP filters)?
4. How should reused sessions be scoped so that different users or workspaces
   never share the same security context?

We'd also be open to a lower-level, officially supported API for managing
session reuse, if a fully managed session is out of scope — provided that the
API defines clear security-isolation, lifecycle, and cleanup guarantees.

We'd rather build on a supported mechanism than spawn our own broker around
the CLI.

## Reproducing

Windows, non-elevated user. `-d` shows the sequence:

```
[Sandbox Windows] wfp status cannot-read (non-elevated): FwpmFilterCreateEnumHandle0:
  0x00000005 (BFE filter enumeration is admin-only)
[Sandbox Windows] acl grant --persistent exit=0: 0 DACL write(s), 3 path(s) unchanged
srt-win: acl grant — 11 path(s) (10 fresh, 4 already held)
[Sandbox Windows] wfp verify exit=0: … (20 egress probes follow)
[SandboxDebug] mux: HTTP backend listening on 127.0.0.1:60080
[SandboxDebug] Mux proxy (HTTP+SOCKS) listening on localhost:60081
```
````

## 附录 B：复现步骤

实验脚本均在 `%TEMP%` 下临时生成，未纳入仓库。复现要点：

1. **基线**：`C:\Program Files\Git\bin\bash.exe <script>` 直接调用（不经 cmd），记录 wall time。
2. **srt 形态**：把命令写成 `.bat`，内容为
   `"D:\nodejs\srt.CMD" --settings "<policy.json>" -c "\"<bash>\" \"<script>\""`，
   再执行该 `.bat`。经 `cmd /c` 传参会因引号保留而失败，见 2.1。
3. **策略规模对照**：复制真实策略，只替换 `filesystem.allowWrite` 为空目录，其余字段逐字保留。
4. **子阶段**：`srt-win wfp status` / `srt-win wfp verify --target 127.0.0.1:1` 单独计时。
5. **内部日志**：`srt -d --settings … -c …`，`-d` 输出在 stderr。

## 附录 C：上游反馈记录（提交后填写）

| 日期 | 事件 | 结论 |
|---|---|---|
| — | Issue 提交 | 链接待填 |
| — | 上游首次回复 | 待填 |

提交后请在此记录三件事：是否接受「复用已初始化会话」这个方向、除 `--control-fd` 之外是否提供其他通道、以及本机这个量级的开销在其他环境下是否复现。

**这三条会直接决定第 6 节三条路线（等上游修 / 减少命令数 / 换后端）的取舍**，所以不要只记「已回复」。

## 附录 D：证据等级说明

| 等级 | 含义 | 本文中的例子 |
|---|---|---|
| **已验证** | 有实验数据或源码调用链直接支持 | 本机连续测试观察到约 115 秒的稳定启动开销、`wfp verify` 32 秒、ACL 零写入、`allowWrite` 规模无关、`resolve()` 有缓存、srt 无长驻模式 |
| **合理推断** | 与全部现象吻合，但缺一项直接观测 | 每条命令触发一次完整 session 初始化；上游「每 session 一次」的设计与 ETHOS「每命令一次」的实况错配 |
| **待验证** | 尚无线索可定论 | 剩余 83 秒的具体构成（broker 重建 / `CreateProcessWithLogonW` / 代理启动） |

写简历、做汇报或继续排障时，请按这三档表述，不要把推断说成已验证。

## 附录 E：已知问题——ASRT 下联接型工作区目录 Permission denied（2026-12-12）

**状态**：已定位，**未修复**。不改隔离策略，测试标为 `xfail`（`tests/test_sandbox_path_contract.py::test_junction_volume_is_shared_with_shell`）。

**现象**

无工作区上下文的沙箱里，把 `<data>/workspace-volumes/ws-shell` 联接到任意目录后：

```
$ ls /home/user/workspace/ws-shell
ls: cannot open directory '/home/user/workspace/ws-shell': Permission denied   (exit 2)
```

同一份字节由宿主进程直读（`Path.read_text()`）成功；同一用例在 `ETHOS_SANDBOX_BACKEND=host` 下 1.14 秒通过。

**诊断（实测）**

| 检查项 | 实测值 |
|---|---|
| `sandbox.root` | `…/sandbox/user-1/session-1` |
| `commands.run` 的 cwd | `…/sandbox/user-1/session-1/work` |
| `bound_workspace_root()` | `None`（没有工作区上下文） |
| 联接目标 | `…/external-shell-ws`（在 `workspace-volumes` **之外**） |
| 策略 `allowWrite` | 沙箱树 + `.isolation-tmp` |
| 策略 `allowRead` | 沙箱树 + `<data>/workspace-volumes` + `<data>/skills` |
| 目标目录是否被策略覆盖 | **False** |
| 宿主进程能否读 `seed.txt` | **能** |

**成因**（两条叠加，缺一不可）

1. `build_policy()` 的可写/可读根来自「cwd 落在哪儿」与 `bound_root`。没有工作区上下文时 `bound_workspace_root()` 返回 `None`，于是只放行沙箱树；`workspace-volumes` 虽在 `allowRead` 里，但那是**前缀**，管不到指向别处的联接。
2. ASRT 按联接**解析后的真实路径**判定，所以被联接的目标必须自己出现在 `allowRead` / `allowWrite` 里。

因此这不是 NTFS ACL 问题（宿主进程可读），也不是 ASRT 缺陷（策略没声明该路径，拒绝是正确行为）。

**为什么不直接修**

把整个 `workspace-volumes` 放进 `allowWrite` 会让同机其他工作区互相可写，等于拆掉 P0-1 的边界。正确方向是「执行时按命令涉及的工作区分别授权」——需要先能把命令里涉及的工作区解析出来，属于设计改动，不是配置调整。

**影响面**

真实 run 在用到 `workspace/{id}` 路径时都带工作区上下文，走的是 `bound_root` 分支，不受影响；受影响的只有「无工作区上下文 + shell 主动访问 workspace 挂载点」这一形态。

**复现**：`pytest backend-py/tests/test_sandbox_path_contract.py -k junction_volume_is_shared`（装了 ASRT 的机器上会 xfail，host 后端通过）。
