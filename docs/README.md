# docs

这个目录**不放「当前实现说明」**。

当前实现的权威文档是各模块的 `README.md`：

- 组合根与装配顺序：`backend-py/src/edith_backend/README.md`
- 各业务模块：`backend-py/src/edith_backend/internal/<模块>/README.md`
- 怎么跑起来：`backend-py/README.md`、`web-v1/README.md`、`desktop/`
- 与上游的关系：`UPSTREAM.md`

放在这里的只有两类东西：

| 类别 | 位置 | 判据 |
| --- | --- | --- |
| **仍在生效的方案与裁决记录** | 本目录根下 | 它回答的是「为什么这样定」，代码本身回答不了；结论仍然适用 |
| **带数据的调查记录** | `investigations/` | 排障/性能调查：只记录测得的事实与证据等级，推断与待验证项分开标注 |
| **已废弃的设计稿** | `archive/` | 前提已经不成立，只能当历史读 |

| 文档 | 主题 |
| --- | --- |
| `permissions-p1.md` | 权限系统 P1：能力声明、档位裁决、敏感路径、副作用入口覆盖矩阵；§15 含 P2 的按条目判定 |
| `permissions-p2-approval.md` | 权限系统 P2-2/P2-3：审批挂起/恢复的终止路径枚举、为什么是原地等待、授权范围与风险；§14 含前端审批面板与档位开关 |
| `permissions-p4-project.md` | 项目级档位：**覆盖**用户级（不是上限）、为什么能放宽、与定时任务快照的关系、取不到数的三种情况与边界 |
| `workspace-local-root-p0-preplan.md` | 工作区 local_root 补绑定 pre-plan：只读核验 + junction/MSYS 实测、`resolve()` 判定缺陷（比较前只解析了一侧）、宿主路径泄漏、P0 范围与验收表。§11.8 是实施记录：**路径契约阶段已完成，沙箱层接入（命令/Git）尚未开始** |
| `design/browser-architecture.md` | 内置浏览器与 Browser Agent：阶段 0 技术设计（对方案的 7 处修正）+ 阶段 3~8 实施记录（工具注册、快照/ref、预算分页、控制权、下载策略、Trace/E2E）。§13 起是逐阶段验证数据 |
| `design/browser-model-tasks.md` | 阶段 8 的五组真实模型任务：发送话术、期望轨迹、A/B/C 判定与记录表。**尚未运行**（无模型凭据），阶段结论按 PARTIAL |
| `investigations/windows-srt-per-command-overhead.md` | Windows 上 ASRT 每条命令约 115 秒的固定初始化：A–E 对照数据、`wfp verify` 32 秒、ACL 零写入、`allowWrite` 规模无关、ETHOS 每命令一个新 session。含上游 Issue 草稿与三级证据标注 |
| `engineering/agent-execution-improvement.md` | Agent 执行能力长期问题清单：两个目标（准确性/执行速度）、六个方向、四道判断、指标口径（含 53 vs 52 的差异来源）、评测集缺口。**新增/推进优化前先查这里，避免重复分析** |
| `engineering/investigations/shell-write-overhead.md` | 用 `python - <<EOF` 改源码而不走 `sandbox_edit_file` 的调查：三条 trace 横切数据、五个可能原因逐条核实、`input_digest` 截断导致的证据缺口、最小改造候选（先实测 M0，再改描述/加提示） |

`archive/` 存的是 2026-11-12 之前的设计稿。它们大多描述的是「云端多租户 Agent
平台」这条路线，而桌面版走的是相反方向：单用户、本机执行、无远端沙箱、无对象
存储。每一篇顶部都写了**它为什么失效**以及**现在该看哪**，读之前先读那一段。

保留它们的理由只有一个：知道「当时为什么那样设计」能避免把踩过的坑再踩一遍
——比如双副本同步的熔断设计、Skill 三层裁决的取舍，都是在这个项目里真实付过
代价的结论。但它们**不能**用来理解当前代码。

## 归档索引

| 文档 | 主题 | 为什么归档 |
| --- | --- | --- |
| `cloud-multitenant-migration.md` | 多租户改造方案 | 方向已放弃（改为单用户桌面） |
| `e2b-volume-beta-request.md` | E2B Volumes 申请 | 集成已删除，E2B 依赖已移除 |
| `permissions-p3-scopes.md` | 会话级/工作区级档位上限 | 已回退：档位控制点收回到用户级设置，两级作用域的列/路由/前端入口全部删除 |
| `local-sandbox-sync-design.md` | 本地 ↔ 沙箱双向同步 | 同步已删除（改目录联接） |
| `sandbox-sync-optimization.md` | 同步按需化 / 降频 | 同上，无同步可优化 |
| `sandbox-runtime-abstraction.md` | 多沙箱后端抽象 | 只剩本机实现，不留抽象 |
| `skill-scope-design.md` | Skill 三层作用域与裁决 | 已单层化 |
| `skills系统设计.md` | Skill 系统总设计 | 同上 |
| `p1-workspace-volume-design.md` | 工作区远端持久卷 | 改为本机目录 + 联接 |
| `multi-app-deployment.md` | 单机多应用部署 | 桌面版不对外服务 |
| `mobile-adaptation-plan.md` | 移动端适配 | 前提不成立 |
| `系统结构原理图.md` | 架构图（Clerk/E2B/COS） | 依赖已全部移除 |
| `project-walkthrough.md` | 全景导读 | 按旧架构组织 |
| `git-workspace-design.md` | Git 工作区设计 | 凭据结论保留，同步部分失效 |
| `improvement-backlog-v2.md` | 优化 backlog V2 | 条目针对云端形态 |
| `known-issues-and-improvements.md` | 已知问题 V1 | 同上 |
| `project-retrospective.md` | 阶段复盘 | 复盘的是另一条路线 |
| `session-summary.md` | 摘要压缩设计稿 | 已实现，口径不同 |
| `p0-project-memory-design.md` | 项目级记忆设计稿 | 已落地 |
| `p0-phase-a-design.md` | 指令文档化设计稿 | 已落地 |
| `degradation-plan.md` | 降级与容错 | 远端组件已删 |
| `context-engineering.md` | 上下文工程规划 | 现状基线已过期 |
| `observability.md` | 可观测性设计稿 | 部分已落地，方案不同 |
| `trace-eval-design.md` | 追踪与评测设计稿 | 已落地，字段不同 |
| `tool-error-handling.md` | 工具错误语义与熔断 | 起因（E2B 签名漂移）已不存在 |
| `tool-call-pipeline.md` | 工具调用全链路 | 行号与模块名已过期 |
| `memory-comparison.md` | 与 wuu 的记忆对比 | 对比结论仍可用，ETHOS 现状过期 |
| `定时任务如何设计.md` | 定时任务设计 | 主结论成立，IM 分支已删 |
