"""agentrun 服务：EDITH 唯一的 Agent 执行入口。

对应 Go 版 internal/agentrun/service.go。
Run 主流程：规范化 → 校验 → 会话准入 → 配置聚合 → 记录用量 → 启动流式执行。
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Protocol

from ..agentstream.outcome import derive_outcome
from ..agentstream.types import APIError, Event, SessionUsage
from ..browser import release_browser_control
from ..memory.extraction import ExtractionJob, ExtractionScheduler
from ..memory.recall import MODE_AUTO
from ..models.catalog import DEFAULT_MODEL_ID, Catalog, ModelDefinition
from ..permissions.chain import resolve_effective_level
from ..session.approval_store import ApprovalStore
from ..session.constraint_store import ConstraintStore, constraints_enabled
from ..session.plan_store import RunPlanStore
from ..session.store import SessionStore, WorkspaceSessionConflict
from ..skills.catalog import Catalog as SkillsCatalog
from ..trace import (
    CANCELED,
    DEGRADE_MCP,
    DEGRADE_MODEL,
    ERROR,
    MCP,
    OK,
    PREPARE,
    RESUME,
    Tracer,
    new_tracer,
)
from ..trace import format_traceback as _format_traceback
from ..trace.store import Store as TraceStore
from ..usage.recorder import Recorder, RunAlreadyExists
from ..sandbox.attachments import registry as attachment_registry
from ..usage.types import Run, Summary
from ..userconfig.providers import Providers
from ..userconfig.settings import Settings
from ..workspace.context import WorkspaceContext, WorkspaceUnavailableError
from .approval import ApprovalDesk
from .configuration import ConfiguredRun, RunConfigurations
from .execution import (
    ToolCircuitBreakerError,
    chat,
    elapsed_ms,
)
from .progress import ProgressRecorder
from .run_log import RunEventLog
from .run_plan import RunPlanRegistry, render_plan_block, to_snapshot
from .session_lanes import SessionLanes
from .types import Error, Request, Status, Stream
from .user_stops import UserStops
from .workspace_lanes import WorkspaceLanes

# 新增
# from ..userconfig.mcp_runtime import MCPRuntime

logger = logging.getLogger(__name__)

class WorkspaceLevelSource(Protocol):
    """项目级档位的取数端（由 `workspace.WorkspaceStore` 实现）。

    只声明这一个方法而不是直接依赖 `WorkspaceStore`：agentrun 不该因为「要知道
    项目的档位」而拖进整个工作区模块（删文件、绑定本地目录、级联清理都在那里）。
    """

    async def get_permission_level(self, user_id: str, workspace_id: str) -> str: ...


class WorkspaceRecordSource(Protocol):
    """工作区记录的取数端（由 `workspace.WorkspaceStore` 实现）。

    只声明 `get`：目前唯一的用途是读 `metadata.gitRemoteUrl` 写进系统提示，
    让模型知道「这个项目对应哪个远端仓库」。工作区的其它职责仍留在实现侧。
    """

    async def get(self, user_id: str, workspace_id: str) -> dict | None: ...


class WorkspaceContextSource(Protocol):
    """工作区上下文快照的取数端（由 `workspace.WorkspaceVolumeService` 实现）。

    只声明这一件事。**磁盘探测与状态解析留在实现侧**：agentrun 不读库、不 stat
    磁盘，否则执行服务会被拖成半个工作区模块。

    依赖的只有 `WorkspaceContext` 这个不可变数据契约（状态 + 根路径），不是具体
    存储实现——这是刻意接受的依赖：执行层必须知道"这次执行的根能不能用"，
    否则目录不可用时只会表现为一堆难懂的写盘错误。
    """

    async def capture(self, user_id: str, workspace_id: str) -> WorkspaceContext: ...


@dataclass
class Dependencies:
    """AgentRun 聚合一次执行所需的长期能力。"""

    models: Catalog
    settings: Settings
    providers: Providers
    store: SessionStore
    usage: Recorder
    #: 技能目录（可选）：没有它时 Agent 看不到用户安装的 skill。
    skills: SkillsCatalog | None = None
    images: object | None = None
    files: object | None = None
    mcp: object | None = None
    memories: object | None = None
    constraints: ConstraintStore | None = None
    # 活跃计划注册表：plan_update 工具与 run 收尾共用同一份（单一权威源）
    plans: RunPlanRegistry | None = None
    # 计划快照表：续跑时从这里取「上次排到哪一步」（注册表在 run 结束时已清空）
    plan_store: RunPlanStore | None = None
    # 审批记录的落库端；为 None 时审批档退化为「不等待、直接拒绝」
    approval_store: ApprovalStore | None = None
    #: 项目级档位来源；为 None 时只按用户级解析（单测与老装配路径）
    workspaces: WorkspaceLevelSource | None = None
    #: 工作区上下文快照来源；为 None 时不做绑定状态判定（单测与老装配路径）
    workspace_contexts: WorkspaceContextSource | None = None
    #: 工作区记录来源；为 None 时不把绑定仓库写进系统提示
    workspace_records: WorkspaceRecordSource | None = None
    tool_definitions: list[dict] = field(default_factory=list)
    tool_executor: object | None = None
    traces: TraceStore | None = None
    #: 记忆抽取的后台调度器（阶段 2）；为 None 时不抽取（单测 / 关掉总开关）
    memory_extractions: ExtractionScheduler | None = None
    #: 记忆召回源（阶段 3）；为 None 时退回旧的 `load_injectable`
    #: （工作区指令 + 旧表 kind='auto'），行为与阶段 2 一致。
    memory_recall: object | None = None


@dataclass
class ActiveRun:
    """一个仍在执行的活跃任务。"""

    user_id: str
    session_id: str
    task: asyncio.Task
    # 这个 run 的事件日志。保留在这里不只是为了「它的输出」——run 结束后
    # 还要放一段时间供断流重连补发（见 _archive_log）。
    events: RunEventLog


class Service:
    def __init__(self, deps: Dependencies) -> None:
        self.configurations = RunConfigurations(
            deps.models,
            deps.settings,
            deps.providers,
            deps.skills,
            deps.images,
            deps.files,
            deps.mcp,
            deps.memories,
            deps.constraints,
            deps.workspace_records,
            deps.memory_recall,
        )
        self.store = deps.store
        self.constraints = deps.constraints
        self.plans = deps.plans
        self.plan_store = deps.plan_store
        # 审批等待台：一个 Service 一份，按 approval_id 分键（跨 run 共享）。
        # 没有落库端就没有等待台 —— 此时审批档直接拒绝，而不是装作能等人。
        self.approvals = (
            ApprovalDesk(deps.approval_store) if deps.approval_store is not None else None
        )
        self.usage = deps.usage
        self.tool_definitions = deps.tool_definitions
        self.tool_executor = deps.tool_executor
        self.lanes = SessionLanes()
        # 工作区互斥租约：同一 workspace 同一时刻只允许一个 session 使用（正确性要求）
        self.workspace_lanes = WorkspaceLanes()
        self.user_stops = UserStops()
        self.active: dict[str, ActiveRun] = {}
        # run 结束后事件日志的暂存区：request_id → (用户, 日志, 归档时刻)。
        # 用途只有一个——用户刷新页面/断流时，run 可能刚好在这几秒内结束；
        # 若不暂存，重连会拿到 404，只能退回「拉历史」，中间过程依然看不到。
        self._archived_logs: dict[str, tuple[str, RunEventLog, float]] = {}
        # 新增
        self.mcp = deps.mcp
        self.models = deps.models
        self.settings = deps.settings
        self.workspaces = deps.workspaces
        self.workspace_contexts = deps.workspace_contexts
        self.providers = deps.providers
        self.memories = deps.memories
        # trace 落盘器；为 None 时打点全部空转（可作总开关）
        self.traces = deps.traces
        # 记忆抽取调度器；为 None 时整段跳过（与 traces 同一种可选依赖的处理）
        self.memory_extractions = deps.memory_extractions

    async def run(self, request: Request) -> tuple[Stream | None, Error | None]:
        """按「会话准入 → 配置聚合 → 记录用量 → 启动流式执行」启动一次任务。"""
        request = _normalize_request(request)
        if err := _validate_request(request):
            return None, err

        # 一次 run 一条 trace：从准入开始，任何早退分支都收成失败态，不留悬空的 running
        tracer = new_tracer(
            self.traces,
            request_id=request.request_id,
            user_id=request.user_id,
            session_id=request.session_id,
            workspace_id=request.workspace_id,
            user_input=request.message,
        )
        await tracer.begin()

        async def _abort(error: Error) -> tuple[None, Error]:
            await tracer.finish(
                status=ERROR,
                end_reason=error.type,
                error_type=error.type,
                error_message=error.message,
            )
            return None, error

        if not self.lanes.acquire(
            request.user_id, request.session_id, request.request_id
        ):
            return await _abort(
                Error(
                    "session_busy", "an agent run is already active for this session"
                )
            )
        # 工作区互斥租约：同一工作区同一时刻只允许一个会话使用（防止两个沙箱互相覆盖镜像）
        if request.workspace_id and not self.workspace_lanes.acquire(
            request.user_id, request.workspace_id, request.session_id
        ):
            self.lanes.release(request.user_id, request.session_id, request.request_id)
            holder = self.workspace_lanes.holder(request.user_id, request.workspace_id)
            return await _abort(
                Error(
                    "workspace_busy",
                    "this workspace is being used by another session"
                    + (f" ({holder})" if holder else ""),
                )
            )
        logger.info(
            "agentrun start request_id=%s user=%s session=%s model=%s",
            request.request_id,
            request.user_id,
            request.session_id,
            request.model_id,
        )

        # 抽取本轮用户消息里的约束——**必须在 load_configuration 之前**。
        # 约束要在本轮 system prompt 里就生效；放在消息落库之后（= 配置已加载完）
        # 会让「用户刚说完必须用 Python」这一轮反而注入不到，模型先违反一次才被纠正。
        # 溯源 id 落库后再回填（此时消息还没写库）。
        # 抽取失败不能拖垮主流程（它只是增强），但必须留下痕迹。
        pending_constraint_ids: list[int] = []
        if self.constraints is not None and constraints_enabled():
            try:
                pending_constraint_ids = await self.constraints.capture_message(
                    request.user_id,
                    session_id=request.session_id,
                    workspace_id=request.workspace_id or None,
                    message=request.message,
                )
                if pending_constraint_ids:
                    logger.info(
                        "constraints_captured user=%s session=%s count=%d ids=%s",
                        request.user_id,
                        request.session_id,
                        len(pending_constraint_ids),
                        pending_constraint_ids,
                    )
            except Exception:
                logger.exception(
                    "constraints_capture_failed user=%s session=%s",
                    request.user_id,
                    request.session_id,
                )

        # 准备阶段（曾经是黑盒）：模型/密钥/人格/Skill/记忆/图片都在这里加载
        async with tracer.step(PREPARE, "load_configuration") as s:
            configured = await self.configurations.load(request, tracer)
            if isinstance(configured, Error):
                s.status = ERROR
                s.error_type = configured.type
                s.error_message = configured.message
            else:
                s.metadata["model"] = configured.definition.id
                tracer.trace.model_id = configured.definition.id
        if isinstance(configured, Error):
            self.lanes.release(request.user_id, request.session_id, request.request_id)
            self.workspace_lanes.release(
                request.user_id, request.workspace_id, request.session_id
            )
            return await _abort(configured)

        run = Run(
            request_id=request.request_id,
            user_id=request.user_id,
            session_id=request.session_id,
            model_id=request.model_id,
        )
        try:
            await self.usage.start(run)
        except RunAlreadyExists:
            self.lanes.release(request.user_id, request.session_id, request.request_id)
            self.workspace_lanes.release(
                request.user_id, request.workspace_id, request.session_id
            )
            # 这次 run 不会执行，但它已经拿到了附件授权：在这里回收，
            # 不要指望 _run 的 finally —— 那个 task 根本没被创建。
            attachment_registry.close(request.request_id)
            return await _abort(Error("request_conflict", "agent run already exists"))

        # 持久化用户消息，供会话历史回放（带工作区归属，NULL = 普通对话）
        message_id = 0
        try:
            message_id = await self.store.add_user_message(
                request.user_id,
                request.session_id,
                request.message,
                request.image_ids,
                request.workspace_id or None,
            )
        except WorkspaceSessionConflict as exc:
            # 工作区已被另一个会话占用（一个工作区一个会话）。这里必须显式返回业务
            # 错误而不是让异常冒到 500：前端要据此切到那个会话，而不是重试。
            self.lanes.release(request.user_id, request.session_id, request.request_id)
            self.workspace_lanes.release(
                request.user_id, request.workspace_id, request.session_id
            )
            return await _abort(
                Error(
                    "workspace_session_conflict",
                    "this workspace already has an active session"
                    + (f": {exc.existing_session_id}" if exc.existing_session_id else ""),
                )
            )

        # 抽取本轮用户消息里的约束（历史之外的一层，永不参与压缩）。
        # 回填溯源 id：约束行的 source_message_id 让「这条约束是谁说的」可回查。
        if pending_constraint_ids and message_id:
            try:
                await self.constraints.link_source(
                    request.user_id, pending_constraint_ids, message_id
                )
            except Exception:
                logger.exception(
                    "constraints_link_source_failed user=%s session=%s",
                    request.user_id,
                    request.session_id,
                )

        events = RunEventLog(request_id=request.request_id)
        task = asyncio.create_task(self._run(configured, run, events, tracer))
        self.active[request.request_id] = ActiveRun(
            user_id=request.user_id,
            session_id=request.session_id,
            task=task,
            events=events,
        )
        return Stream(log=events), None

    def status(
        self, user_id: str, request_id: str
    ) -> tuple[Status | None, Error | None]:
        """查询属于该用户的活跃任务。"""
        user_id = user_id.strip()
        request_id = request_id.strip()
        if not user_id or not request_id:
            return None, Error("invalid_request", "userId and requestId are required")
        run = self.active.get(request_id)
        if run is None or run.user_id != user_id:
            return None, Error("not_found", "agent run not found")
        return Status(request_id=request_id, status="running"), None

    def subscribe(
        self, user_id: str, request_id: str, after: int = 0
    ) -> tuple[Stream | None, Error | None]:
        """重新订阅一个 run 的事件流（断流重连的唯一入口）。

        与 `run()` 的区别：它不启动任何东西，只回放。这正是刷新页面后
        「立刻看到已经发生的执行过程」所需要的——已经发生的事实一直在日志里，
        旧连接断了不等于它就消失了。

        归属校验与 status/cancel 一致：别人的 run 一律 not_found，不泄露存在性。
        找不到（从未存在 / 已归档过期 / 进程重启过）时返回 not_found，调用方
        自行降级为「拉历史」——那是唯一诚实的退路。
        """
        user_id = user_id.strip()
        request_id = request_id.strip()
        if not user_id or not request_id:
            return None, Error("invalid_request", "userId and requestId are required")

        run = self.active.get(request_id)
        if run is not None:
            if run.user_id != user_id:
                return None, Error("not_found", "agent run not found")
            return Stream(log=run.events), None

        archived = self._take_archived(request_id)
        if archived is None or archived[0] != user_id:
            return None, Error("not_found", "agent run not found")
        return Stream(log=archived[1]), None

    # 归档保留时长：足够覆盖「刷新 + 重新加载页面」的几秒，又不至于长期占内存。
    ARCHIVED_LOG_TTL = 600.0
    MAX_ARCHIVED_LOGS = 32

    def _archive_log(self, user_id: str, request_id: str, events: RunEventLog) -> None:
        """run 收尾后把日志挪进暂存区，供短时间内重连补发。"""
        now = time.monotonic()
        self._archived_logs[request_id] = (user_id, events, now)
        # 惰性清理：只在写入时扫，不需要后台任务
        expired = [
            key
            for key, (_, _, at) in self._archived_logs.items()
            if now - at > self.ARCHIVED_LOG_TTL
        ]
        for key in expired:
            self._archived_logs.pop(key, None)
        while len(self._archived_logs) > self.MAX_ARCHIVED_LOGS:
            oldest = min(self._archived_logs.items(), key=lambda item: item[1][2])[0]
            self._archived_logs.pop(oldest, None)

    def _take_archived(
        self, request_id: str
    ) -> tuple[str, RunEventLog] | None:
        """取暂存日志（不删除：同一个 run 可能被多个标签页/多次刷新重连）。"""
        entry = self._archived_logs.get(request_id)
        if entry is None:
            return None
        user_id, events, at = entry
        if time.monotonic() - at > self.ARCHIVED_LOG_TTL:
            self._archived_logs.pop(request_id, None)
            return None
        return user_id, events

    def cancel(self, user_id: str, request_id: str) -> Error | None:
        """校验任务归属后取消任务，并标记用户主动停止。"""
        user_id = user_id.strip()
        request_id = request_id.strip()
        if not user_id or not request_id:
            return Error("invalid_request", "userId and requestId are required")
        run = self.active.get(request_id)
        if run is None or run.user_id != user_id:
            return Error("not_found", "agent run not found")
        # 取消入口只此一处（HTTP cancel → webadapter → 这里）。单独记一条，
        # 才分得清「用户点停止」与「超时/异常自己结束」——两者在下游都表现为
        # CancelledError，只看收尾日志无法回溯是谁发起的。
        logger.info(
            "agentrun cancel_requested request_id=%s user=%s", request_id, user_id
        )
        self.user_stops.mark(request_id)
        # 先唤醒审批等待者再取消 task：反过来会留下一个「没人唤醒的 await」，
        # 表现为取消之后要等满审批超时才真正结束。
        if self.approvals is not None:
            self.approvals.cancel_run(request_id)
        run.task.cancel()
        return None

    async def decide_approval(
        self, user_id: str, approval_id: str, *, approve: bool, scope: str = "once"
    ) -> str:
        """记录一次审批决策。返回 ok / not_found / previous（HTTP 层映射 404 / 409）。"""
        if self.approvals is None:
            return "not_found"
        return await self.approvals.decide(
            user_id, approval_id, approve=approve, scope=scope
        )

    async def pending_approvals(
        self, user_id: str, *, request_id: str = "", session_id: str = ""
    ) -> list[dict]:
        if self.approvals is None:
            return []
        return await self.approvals.pending(
            user_id, request_id=request_id, session_id=session_id
        )

    async def _capture_workspace_context(
        self, request: Request
    ) -> WorkspaceContext | None:
        """抓一次工作区快照；没有工作区、或没装配取数端时返回 None。

        **根不可用直接抛 `WorkspaceUnavailableError`**（fail-closed）：本次执行拒绝
        开始，由 `_run` 的既有异常收尾报 `workspace_unavailable`——绝不静默换一个目录
        继续跑，否则用户会看到"工作区里的文件凭空消失"。

        调用点约束（见 `docs/p0-2-preflight-verification.md` §1.3）：必须在 `_run` 的
        `try` 内、`set_task_status("in_progress")` 之前。放到 `try` 外面，就要多一处
        手写租约释放（现在有五处，已经很脆）；放到后面，失败会把会话留在 `in_progress`，
        侧边栏一直显示"这个会话还有没跑完的活"。
        """
        if self.workspace_contexts is None or not request.workspace_id:
            return None
        context = await self.workspace_contexts.capture(
            request.user_id, request.workspace_id
        )
        logger.info(
            "workspace context request_id=%s ws=%s state=%s root=%s",
            request.request_id,
            context.workspace_id,
            context.state.value,
            context.root,
        )
        if not context.executable:
            raise WorkspaceUnavailableError(context)
        return context

    # 标记事件开始，取消，结束，记录过程中的token消耗。在关闭事件前先关闭mcp连接
    async def _run(
        self,
        configured: ConfiguredRun,
        run: Run,
        events: RunEventLog,
        tracer: Tracer,
    ) -> None:
        """流式执行的完整生命周期：run.started → 解码事件 → 终止事件 → 收尾。"""
        request = configured.request
        assistant_id = f"assistant_{request.request_id}"
        mcp_tools = None
        start_time = time.monotonic()
        reason = "completed"
        tokens = None  # 供 finally 使用（异常路径可能未赋值）
        end_reason = None  # chat() 的终止原因（诊断用；恢复依据是 task_status）
        tool_calls_count = 0
        mcp_tools_count = 0
        used_model_id = configured.definition.id
        # trace 收尾依据：默认按失败，只有走到正常出口才改成 ok/canceled
        trace_status = ERROR
        trace_error: BaseException | None = None

        try:
            events.publish(
                Event(
                    type="run.started",
                    session_id=request.session_id,
                    request_id=request.request_id,
                    assistant_id=assistant_id,
                )
            )

            # 工作区快照：绑定状态在 run 内只读一次，运行中换绑不影响本次语义。
            # 异常态在这里就失败（fail-closed），不进入工具循环。
            workspace_context = await self._capture_workspace_context(request)

            # 任务状态：run 启动即标记 in_progress（后续只有"模型主动完成/用户取消"会改走，
            # 其余异常终止一律不改——因此崩溃后状态天然停留在 in_progress，可被恢复）
            await self.store.set_task_status(
                request.user_id, request.session_id, "in_progress"
            )

            if self.mcp is not None:
                async with tracer.step(MCP, "open_tools") as mcp_step:
                    mcp_tools = await self.mcp.open_tools(request.user_id)
                    mcp_tools_count = len(mcp_tools.tool_definitions())
                    mcp_step.metadata["tools"] = mcp_tools_count
                    # 连不上的服务必须让这一步变色：以前它们只留一行 warning，
                    # 追踪里依旧全绿，于是「MCP 鉴权 401 全挂」看起来和
                    # 「这个用户没配 MCP」一模一样。
                    failures = getattr(mcp_tools, "failures", None) or []
                    if failures:
                        mcp_step.metadata["failed"] = len(failures)
                        mcp_step.metadata["failed_servers"] = " | ".join(
                            f"{item.get('server', '?')}: {item.get('error', '')}"
                            for item in failures[:5]
                        )
                        tracer.degrade(
                            DEGRADE_MCP,
                            f"{mcp_tools_count}_tools",
                            "none" if mcp_tools_count == 0 else "partial",
                            reason=f"{len(failures)} 个服务连接失败",
                        )
                        if mcp_tools_count == 0:
                            mcp_step.status = ERROR
            fallback_models = await self._build_fallback_models(
                request.user_id, configured.definition.id, tracer
            )
            # 断点续跑：只看 task_status + checkpoint（与终止原因解耦，无 end_reason 特例判断）
            await self._inject_resume_context(configured, tracer)

            # 生效档位 = 项目设置覆盖用户设置，再被本次授权快照压住
            # （见 permissions/policy.py::resolve_chain）。
            #
            #   - workspace：项目级设置。有工作区且设了值就用它——同一个用户在
            #     两处设置，粒度细的那处更接近他此刻的意图；
            #   - user     ：项目没设（或这次对话没有工作区）时用它；
            #   - ceiling  ：定时任务创建时的授权快照，**只能压低**。只看当前设置
            #     会让「改一次全局」等于给所有历史定时任务重新授权；只看快照则让
            #     用户把档位调低之后，定时任务成了例外——而例外恰恰在没人盯着的
            #     时候跑。
            #
            # workspace_id 为空（普通对话、定时任务）时不读项目级：空值就是空值，
            # 不猜一个默认工作区出来。
            resolution = await resolve_effective_level(
                self.settings.load_permission_level,
                request.user_id,
                load_workspace=(
                    self.workspaces.get_permission_level
                    if self.workspaces is not None
                    else None
                ),
                workspace_id=request.workspace_id,
                ceiling=request.permission_level,
            )
            permission_level = resolution.level
            if resolution.binding or resolution.invalid:
                logger.info(
                    "permission_resolved request_id=%s effective=%s binding=%s invalid=%s sources=%s",
                    request.request_id,
                    permission_level,
                    resolution.binding or "-",
                    ",".join(resolution.invalid) or "-",
                    " | ".join(f"{k}={v or '-'}" for k, v in resolution.sources),
                )

            # 运行中的进度落库：让「刷新页面」看到的是已发生的执行过程，
            # 而不是只有用户那一句。终态写入会覆盖它（同一条行、同一个 request_id）。
            progress = ProgressRecorder(
                self.store,
                user_id=request.user_id,
                session_id=request.session_id,
                request_id=request.request_id,
                workspace_id=request.workspace_id or None,
            )
            (
                tokens,
                used_model_id,
                tool_calls_count,
                end_reason,
                duration,
                completion_evidence,
            ) = await chat(
                configured,
                self.store,
                events,
                assistant_id,
                tools=self.tool_definitions,
                tool_executor=self.tool_executor,
                mcp_tools=mcp_tools,
                fallback_models=fallback_models,
                started_at=start_time,
                tracer=tracer,
                plans=self.plans,
                progress=progress,
                approvals=self.approvals,
                permission_level=permission_level,
                interactive=request.interactive,
                workspace_context=workspace_context,
            )
            # 任务状态：仅"模型主动完成"写 completed 并清进度；
            # rounds_exhausted 等未完成终止保持 in_progress（供下次续跑）
            if end_reason == "completed":
                await self.store.set_task_status(
                    request.user_id, request.session_id, "completed"
                )
                await self.store.clear_checkpoints(request.user_id, request.session_id)
            summary = await self.usage.finish(run, tokens)
            event_type = "run.completed"
            if self.user_stops.take(request.request_id):
                event_type = "run.canceled"
            reason = event_type
            trace_status = CANCELED if event_type == "run.canceled" else OK
            fallback_mark = None
            if used_model_id != configured.definition.id:
                fallback_mark = f"{configured.definition.id}→{used_model_id}"
                tracer.degrade(
                    DEGRADE_MODEL,
                    configured.definition.id,
                    used_model_id,
                    end_reason or "",
                )
            # 最终计划快照：与 plan.updated 事件同源（同一个 RunPlan 对象），
            # 让前端在终态事件里也能对齐到最后一版，不必依赖事件是否丢包。
            final_plan = (
                to_snapshot(self.plans.current(request.user_id, request.session_id))
                if self.plans is not None
                else None
            )
            events.publish(
                Event(
                    type=event_type,
                    request_id=request.request_id,
                    session_id=request.session_id,
                    assistant_id=assistant_id,
                    usage=_summary_to_session_usage(summary),
                    fallback=fallback_mark,
                    end_reason=end_reason,  # 让 UI 区分"跑完了"vs"轮次耗尽未完成"
                    # 语义投影：UI 只判「完成/未完成」，不必枚举 end_reason。
                    # 与落库值同源（同一个 derive_outcome），刷新前后一致。
                    outcome=derive_outcome(end_reason),
                    # 与落库值同源（chat 返回），保证 UI 实时显示与刷新历史完全一致
                    duration_ms=duration,
                    # 「模型结束了」≠「已核实有产出」：UI 靠这个字段把两者分开显示
                    completion_evidence=completion_evidence,
                    plan=final_plan,
                )
            )
        except asyncio.CancelledError as exc:
            reason = "canceled"
            trace_status = CANCELED
            trace_error = exc
            logger.info(
                "agentrun canceled request_id=%s elapsed_ms=%d",
                request.request_id,
                elapsed_ms(start_time),
            )
            # 用户主动取消：标记 canceled 并清进度（尊重用户意图，下次不自动续跑）
            await self.store.set_task_status(
                request.user_id, request.session_id, "canceled"
            )
            await self.store.clear_checkpoints(request.user_id, request.session_id)
            await self.usage.fail(request.request_id)
            events.publish(
                Event(
                    type="run.canceled",
                    request_id=request.request_id,
                    session_id=request.session_id,
                    assistant_id=assistant_id,
                    duration_ms=elapsed_ms(start_time),
                )
            )
            raise
        except WorkspaceUnavailableError as exc:
            # 绑定工作区不可用：这是**产品语义**（fail-closed），不是内部故障。
            # 单独一支的目的是错误类型能到 UI——落进下面的 internal_error 时，
            # 用户只会看到"内部错误"，而真正该做的是去看那个绑定目录。
            reason = "error"
            trace_error = exc
            logger.warning(
                "agentrun workspace_unavailable request_id=%s ws=%s state=%s detail=%s",
                request.request_id,
                request.workspace_id,
                exc.context.state.value,
                exc.context.detail[:200],
            )
            await self.usage.fail(request.request_id)
            events.publish(
                Event(
                    type="run.error",
                    request_id=request.request_id,
                    session_id=request.session_id,
                    assistant_id=assistant_id,
                    duration_ms=elapsed_ms(start_time),
                    error=APIError(type="workspace_unavailable", message=str(exc)),
                )
            )
        except ToolCircuitBreakerError as exc:
            # 工具连续系统故障熔断：明确报错，而非空转到 completed
            reason = "error"
            trace_error = exc
            logger.error(
                "agentrun tool_circuit_breaker request_id=%s tool=%s failures=%d error=%s",
                request.request_id,
                exc.tool_name,
                exc.failures,
                exc.last_error[:200],
            )
            await self.usage.fail(request.request_id)
            events.publish(
                Event(
                    type="run.error",
                    request_id=request.request_id,
                    session_id=request.session_id,
                    assistant_id=assistant_id,
                    duration_ms=elapsed_ms(start_time),
                    error=APIError(type="tool_circuit_breaker", message=str(exc)),
                )
            )
        except Exception as exc:  # task 顶层须捕获任意异常转为 run.error
            reason = "error"
            trace_error = exc
            # 修复可观测性缺口：此前只发 run.error 事件、不留日志，异常堆栈永久丢失
            logger.exception("agentrun failed request_id=%s", request.request_id)
            await self.usage.fail(request.request_id)
            events.publish(
                Event(
                    type="run.error",
                    request_id=request.request_id,
                    session_id=request.session_id,
                    assistant_id=assistant_id,
                    duration_ms=elapsed_ms(start_time),
                    error=APIError(type="internal_error", message=str(exc)),
                )
            )
        finally:
            # 先交还浏览器控制权：run 结束（完成/取消/异常）后，别的任务不该再等
            # 20s 租约过期才能操作页面。失败由 runtime 吞掉，不影响终态。
            await release_browser_control(request.request_id)
            if mcp_tools is not None:
                await mcp_tools.close()
            # 计划生命周期跟着 run 走：无论正常收尾、取消还是异常，都要关掉，
            # 否则注册表里会留下一条「活跃计划」，下次同会话的 run 只能覆盖它。
            if self.plans is not None:
                self.plans.close(request.request_id)
            # 附件授权同理：它是一次 run 的能力，不是会话的。漏掉 close 等于把
            # 「用户这次选的文件」延长成「这个进程活着就能一直读」。
            attachment_registry.close(request.request_id)
            # 审批同理，但落库口径不同：run 都结束了还没人决策的那条待批，
            # 再也不可能被批准（没有等待者了）。留在库里就是一张幽灵卡片，
            # 刷新后还会提示用户来点一个点了也没用的按钮。
            if self.approvals is not None:
                try:
                    await self.approvals.close_run(request.request_id, "run_ended")
                except Exception:  # 收尾失败不影响 run 的结论
                    logger.warning(
                        "close pending approvals failed request_id=%s",
                        request.request_id,
                        exc_info=True,
                    )
            self.lanes.release(request.user_id, request.session_id, request.request_id)
            self.workspace_lanes.release(
                request.user_id, request.workspace_id, request.session_id
            )
            # 先归档日志、再摘掉活跃标记：反过来的话，中间那一瞬重连会 404。
            # 归档后日志仍可继续接收收尾事件（如 usage.updated），直到 close()。
            self._archive_log(request.user_id, request.request_id, events)
            self.active.pop(request.request_id, None)
            self.user_stops.take(request.request_id)

            # 哨兵必须在 finally 里：它是「流结束」的唯一信号，缺了它 SSE 连接会
            # 一直挂着（前端只能等网络层超时），所以无论上面发生什么都不许漏发。
            #
            # 阶段 2 起，记忆抽取不再在这里同步等待——它要调一次 Judge 模型，
            # 会把「回复完了」与「流真的关了」拉开几十秒。抽取改为在下面
            # `tracer.finish` 之后提交后台任务。
            #
            # 代价必须承认：Judge 的 token 成本无法再实时推给前端
            # （`RunEventLog.publish` 在 close() 之后静默丢弃），用量在下次
            # 拉取历史/刷新时体现。用「结束即结束」换「用量实时」，见
            # docs/design/memory-stage2-spec.md §2。
            events.close()

            duration_ms = elapsed_ms(start_time)
            # trace 收尾：终态 + 耗时分解（墙钟 / 自耗时 / 未打点）+ 异常堆栈 + 降级
            await tracer.finish(
                status=trace_status,
                end_reason=end_reason,
                duration_ms=duration_ms,
                total_tokens=tokens.total_tokens if tokens else None,
                tools_called=tool_calls_count,
                model_id=used_model_id,
                error=trace_error,
                traceback_text=(
                    _format_traceback(trace_error)
                    if trace_error is not None and trace_status == ERROR
                    else None
                ),
            )
            logger.info(
                "agentrun end request_id=%s duration_ms=%.2f tokens=%d mcp_tools=%d tools_called=%d reason=%s end_reason=%s",
                request.request_id,
                duration_ms,
                tokens.total_tokens if tokens else 0,
                mcp_tools_count,  # 连接的工具数（已有）
                tool_calls_count,  # 本次实际调用的次数（新增）
                reason,
                end_reason,  # 终止诊断（与恢复依据 task_status 解耦）
            )

            # 记忆抽取：交给后台任务。run 到这里才算真正结束（阶段 2）。
            self._submit_memory_extraction(configured, run, reason)

    def _submit_memory_extraction(
        self, configured: ConfiguredRun, run: Run, reason: str
    ) -> None:
        """把记忆抽取交给后台调度器。

        只对 `run.completed` 抽取：取消/失败的 run 里 Agent 的输出是半截的，
        上下文被截断更容易让 Judge 判错作用域。而抽取的意义是「长期正确」，
        少抽一次可以从下一轮重申里补，抽错一次却会一直生效。

        任何异常都吞掉——抽取失败绝不能把一个已经成功的 run 变成失败（I1）。
        """
        if self.memory_extractions is None or reason != "run.completed":
            return
        # 只有 auto 才自动抽取。manual 是「我自己记」，off 是「别替我做任何事」，
        # 两者的共同点是：不要在用户看不到的地方再花一次模型调用。
        if getattr(configured, "memory_mode", MODE_AUTO) != MODE_AUTO:
            return
        request = configured.request
        try:
            self.memory_extractions.submit(
                ExtractionJob(
                    request_id=request.request_id,
                    user_id=request.user_id,
                    session_id=request.session_id,
                    workspace_id=request.workspace_id,
                    run=run,
                    model=configured.definition.api_model,
                    base_url=configured.definition.base_url,
                    api_key=configured.api_key,
                )
            )
        except Exception:
            logger.warning(
                "memory_extraction_submit_failed request_id=%s",
                request.request_id,
                exc_info=True,
            )

    async def _inject_resume_context(
        self, configured: ConfiguredRun, tracer: Tracer
    ) -> None:
        """断点续跑：只看 task_status + checkpoint，与终止原因（end_reason）无关。

        上次任务处于 in_progress 且有进度记录时，注入续接提示，让模型接着做而非重扫。
        """
        request = configured.request
        try:
            status = await self.store.get_task_status(request.user_id, request.session_id)
            if status != "in_progress":
                return
            ckpt = await self.store.load_latest_checkpoint(
                request.user_id, request.session_id
            )
            if not ckpt:
                return
            # 只在真的发生续跑时打点（否则每次 run 都会多一条无意义的 resume 步骤）
            async with tracer.step(RESUME, "inject_context") as s:
                s.metadata["step"] = ckpt["step"]
                s.metadata["last_tool"] = ckpt["tool"]
                note = (
                    "\n\n【续接提示】上一次任务在未完成的状态下中断（已执行 "
                    f"{ckpt['step']} 步工具调用，最后一步：{ckpt['tool']}）。"
                    "请基于已有上下文继续完成剩余部分，不要从头重复已完成的工作。"
                )
                # 已读文件摘要（read_checkpoint）：按 path 聚合，避免重复扫描已读文件
                reads = await self.store.load_read_progress(
                    request.user_id, request.session_id
                )
                if reads:
                    seen: dict[str, dict] = {}
                    for r in reads:
                        path = r.get("path", "")
                        if not path:
                            continue
                        prev = seen.get(path)
                        if prev is None or (r.get("endLine") or 0) > (
                            prev.get("endLine") or 0
                        ):
                            seen[path] = r
                    items = list(seen.values())[-20:]  # 最多列 20 个文件
                    s.metadata["read_files"] = len(items)
                    lines = [
                        f"- {r.get('path')}（已读 {r.get('startLine')}-"
                        f"{r.get('endLine')}/{r.get('totalLines')} 行）"
                        for r in items
                    ]
                    note += "\n已读文件（不必重读，除非需要确认）：\n" + "\n".join(lines)
                # 上次的计划：续跑最容易犯的错就是「重新规划 + 重复已完成的工作」。
                # 计划是状态不是历史，此刻历史里可能只剩一条被压缩过的摘要，
                # 所以要从快照表原文重放。放在 system **末尾**——开头改一个字
                # 就会让整段前缀缓存归零（实测 4 字 → 命中率 0）。
                plan_block = await self._render_resume_plan(
                    request.user_id, request.session_id
                )
                if plan_block:
                    note += "\n\n" + plan_block
                    s.metadata["plan_restored"] = True
                configured.system_instruction += note
        except Exception as exc:  # noqa: BLE001 - 恢复上下文失败不阻塞主流程
            logger.warning("inject resume context failed: %s", exc)

    async def _render_resume_plan(self, user_id: str, session_id: str) -> str:
        """上次中断时的计划（没有就返回空串）。

        为什么不用注册表：`RunPlanRegistry` 在 run 收尾时会被 close，续跑发生时
        它一定是空的。计划能跨 run 存在的唯一理由是有人把它落了库——所以这里
        读的是快照表，与前端刷新后看到的是同一份数据。
        """
        if self.plan_store is None:
            return ""
        try:
            snapshot = await self.plan_store.latest(user_id, session_id)
        except Exception as exc:  # noqa: BLE001 - 读不到计划不该挡住续跑
            logger.warning("load plan snapshot failed: %s", exc)
            return ""
        items = (snapshot or {}).get("items") or []
        if not items:
            return ""
        return render_plan_block(
            items,
            header="【上次的计划】",
            note=(
                "（这是上次中断时的状态。请从「进行中 / 待处理」的项继续，"
                "不要重复已完成的部分；每推进一步用 plan_update 更新，"
                "标 done 时补上能核对的证据）"
            ),
        )


    async def _build_fallback_models(
        self, user_id: str, current_model_id: str, tracer: Tracer | None = None
    ) -> list[tuple[ModelDefinition, str]]:
        """构建模型回退候选：用户默认模型 → 平台默认模型。

        过滤掉当前模型、目录中不存在的模型、以及未配置 API Key 的供应商。

        为什么要把「跳过原因」打进 trace：
            一次 402 事故里，回退链的候选被逐个静默 `continue` 掉了，现场只剩
            一行「trying next」的日志——看起来是在不停重试，实际候选是空的。
            「没有候选」和「有候选但都失败」是完全不同的两种故障，前者要改配置，
            后者要改模型，混淆在一起就只能靠猜。所以这里不仅返回候选，还要把
            被跳过的每个模型和原因写下来。
        """
        candidates: list[str] = []
        user_default = await self.settings.load_default_model_id(user_id)
        for model_id in (user_default, DEFAULT_MODEL_ID):
            if model_id and model_id != current_model_id and model_id not in candidates:
                candidates.append(model_id)
        result: list[tuple[ModelDefinition, str]] = []
        skipped: list[str] = []
        for model_id in candidates:
            definition = await self.models.find_for(user_id, model_id)
            if definition is None:
                skipped.append(f"{model_id}: 目录中不存在")
                continue
            try:
                api_key = await self.providers.load_api_key(
                    user_id, definition.provider_id
                )
            except LookupError:
                skipped.append(f"{model_id}: 未配置 API Key")
                continue
            result.append((definition, api_key))
        if tracer is not None:
            async with tracer.step(PREPARE, "model.fallback") as step:
                step.metadata["candidates"] = len(result)
                step.metadata["declared"] = len(candidates)
                if skipped:
                    step.metadata["skipped"] = " | ".join(skipped)
        if not result and candidates:
            # 有声明但一个都不可用：这不是「降级」，是「没有兜底」。必须在
            # 主模型失败之前就留下这句话，否则只能等用户看到 402 才发现。
            logger.warning(
                "model_fallback_unavailable user=%s current=%s skipped=%s",
                user_id,
                current_model_id,
                " | ".join(skipped),
            )
        return result


def _summary_to_session_usage(summary: Summary) -> SessionUsage:
    return SessionUsage(
        total_tokens=summary.total_tokens,
        cached_prompt_tokens=summary.cached_prompt_tokens,
        uncached_prompt_tokens=summary.uncached_prompt_tokens,
        completion_tokens=summary.completion_tokens,
        cache_hit_rate=summary.cache_hit_rate,
        total_runs=summary.total_runs,
        cache_reported_runs=summary.cache_reported_runs,
        estimated_runs=summary.estimated_runs,
    )


def _normalize_request(request: Request) -> Request:
    request.request_id = request.request_id.strip()
    request.user_id = request.user_id.strip()
    request.session_id = request.session_id.strip()
    request.message = request.message.strip()
    request.model_id = request.model_id.strip()
    request.reasoning_option_id = request.reasoning_option_id.strip()
    request.image_ids = [i.strip() for i in request.image_ids]
    request.upload_paths = [p.strip() for p in request.upload_paths]
    # 附件路径：去空白、去空项、去重（同一文件选两次只授权一份）。
    # 不做大小写归一：那是 attachments 模块的事，两处都做会分裂成两套规则。
    seen: set[str] = set()
    unique_attachments: list[str] = []
    for path in request.attachment_paths:
        text = path.strip()
        if text and text not in seen:
            seen.add(text)
            unique_attachments.append(text)
    request.attachment_paths = unique_attachments
    # 工作区文件同理去重；真正的越权/存在性校验在 sandbox 层（要读文件系统）。
    seen_workspace: set[str] = set()
    unique_workspace: list[str] = []
    for path in request.workspace_paths:
        text = path.strip()
        if text and text not in seen_workspace:
            seen_workspace.add(text)
            unique_workspace.append(text)
    request.workspace_paths = unique_workspace
    return request


def _validate_request(request: Request) -> Error | None:
    if not request.request_id or not request.user_id or not request.session_id:
        return Error("invalid_request", "requestId, userId, and sessionId are required")
    if (
        not request.message
        and not request.image_ids
        and not request.upload_paths
        and not request.attachment_paths
        and not request.workspace_paths
    ):
        return Error(
            "invalid_request",
            "message, imageIds, uploadPaths, attachmentPaths, or workspacePaths is required",
        )
    return None
