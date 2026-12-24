"""记忆抽取的编排与后台任务管理。

## 为什么是后台任务

抽取要调一次模型（Judge），耗时从几百毫秒到几十秒。它发生在 run 收尾之后，
此时用户已经看到结论、SSE 也已经关闭。把它留在 run 的 `finally` 里同步等待，
表现为「回复完了但状态还在转」——那正是这次要修的东西。

代价必须说清楚：**Judge 的 token 成本无法再实时推给前端**。
`RunEventLog.publish` 在 `close()` 之后静默丢弃，不会报错也不会补发。
用量会在下次拉取历史/刷新时体现。用「结束即结束」换「用量实时」，这笔交换是值的：
真正的实时推送应该走会话级通道，而不是把 run 的流拖长几十秒。

## 三条硬不变量

- **I1**：抽取的任何失败都不得改变 run 的结论。`submit` 包 try/except，
  `run()` 内部再包一层，任务层面还有 `_on_done` 兜底。
- **I2**：同一个 `request_id` 只抽一次。`memory_extractions` 主键 + `INSERT OR IGNORE`
  是唯一的闸门——重连、重放、两个订阅者同时触发都靠它挡。
- **I3**：进程退出前必须 drain。不做的话任务会拿着一个已关闭的数据库连接继续跑，
  报错还只是一行 `Cannot operate on a closed database`。
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass
from typing import Protocol

from openai import AsyncOpenAI

from ..trace import CANCELED, ERROR, MEMORY, OK, new_tracer
from .extractions import (
    STATUS_DONE,
    STATUS_FAILED,
    STATUS_INTERRUPTED,
    STATUS_SKIPPED,
    ExtractionLog,
)
from .judge import ACTION_CONTRADICTS, ACTION_DUPLICATE, judge
from .prescreen import prescreen
from .store import MemoryStore
from .types import (
    SCOPE_USER,
    SCOPE_WORKSPACE,
    SOURCE_AGENT_INFERRED,
    STATUS_ACTIVE,
    STATUS_CANDIDATE,
    EvidenceInput,
    MemoryInvalid,
)

logger = logging.getLogger(__name__)

# 抽取窗口：最近 20 条 user/assistant 消息。滑动窗口而不是增量水位——
# 增量会让「用户第一轮说的偏好」在滑出窗口之后永远抽不到。
WINDOW = 20

# 自动生效阈值。用户级更保守：它跨项目改变 Agent 行为，错一次的代价大得多。
DEFAULT_THRESHOLD_USER = 0.90
DEFAULT_THRESHOLD_WORKSPACE = 0.75

JUDGE_TIMEOUT = 20.0

# 注入截断用的优先级：用户级偏好比项目约定更该保留，自动抽取又低于用户手写的 100。
_PRIORITY_USER = 120
_PRIORITY_WORKSPACE = 90

_OUTCOME_ACCEPTED = "accepted"
_OUTCOME_PENDING = "pending"
_OUTCOME_REJECTED = "rejected"


def extraction_enabled() -> bool:
    """总开关。与 `constraints_enabled` 同风格：一处判断，避免语义漂移。"""
    return os.environ.get("EDITH_MEMORY_EXTRACTION_ENABLED", "1") not in (
        "0",
        "false",
        "False",
    )


def _default_client(job: "ExtractionJob") -> AsyncOpenAI:
    """Judge 用的模型客户端。复用本次 run 的供应商凭据，不额外要一份配置。"""
    return AsyncOpenAI(
        api_key=job.api_key,
        base_url=job.base_url,
        max_retries=2,
    )


def _threshold(env_name: str, default: float) -> float:
    try:
        return float(os.environ.get(env_name, ""))
    except ValueError:
        return default


def threshold_for(scope: str) -> float:
    if scope == SCOPE_USER:
        return _threshold("EDITH_MEMORY_THRESHOLD_USER", DEFAULT_THRESHOLD_USER)
    return _threshold("EDITH_MEMORY_THRESHOLD_WORKSPACE", DEFAULT_THRESHOLD_WORKSPACE)


class MessageSource(Protocol):
    """消息窗口的取数端（由 `SessionStore` 实现）。"""

    async def get_messages(self, user_id: str, session_id: str) -> list[dict]: ...


class AuxiliaryUsage(Protocol):
    """附属调用的记账端（由 `usage.Recorder` 实现）。"""

    async def add_auxiliary(self, run, tokens) -> object: ...


@dataclass(frozen=True)
class ExtractionJob:
    """一次抽取任务的全部输入。

    刻意只带字段、不带 `Service` 或 `ConfiguredRun`：后台任务活到 run 对象被回收
    之后，任何对执行上下文的引用都会变成一条隐性生命周期依赖。
    """

    request_id: str
    user_id: str
    session_id: str
    workspace_id: str = ""
    #: 供 `usage.add_auxiliary` 记账（`usage.types.Run`，只含 id，无敏感字段）
    run: object | None = None
    model: str = ""
    base_url: str | None = None
    #: 供应商密钥。**不得**写进 trace / 日志 / metrics。
    api_key: str = ""


class MemoryExtractor:
    """从一段对话里抽取记忆并落库。不含任务管理，可独立测试。"""

    def __init__(
        self,
        *,
        store: MemoryStore,
        log: ExtractionLog,
        messages: MessageSource,
        traces=None,
        usage: AuxiliaryUsage | None = None,
        judge_timeout: float = JUDGE_TIMEOUT,
        window: int = WINDOW,
        digest_limit: int = 50,
        client_factory=None,
    ) -> None:
        self._store = store
        self._log = log
        self._messages = messages
        self._traces = traces
        self._usage = usage
        self._judge_timeout = judge_timeout
        self._window = window
        self._digest_limit = digest_limit
        # 可注入的客户端工厂：测试不必真的发网络请求，也就不必去 monkeypatch openai。
        self._client_factory = client_factory or _default_client

    async def run(self, job: ExtractionJob) -> None:
        """执行一次抽取。异常一律吞掉并落到 `memory_extractions`（I1）。"""
        if not await self._log.claim(
            request_id=job.request_id,
            user_id=job.user_id,
            session_id=job.session_id,
            workspace_id=job.workspace_id,
        ):
            logger.info(
                "memory_extraction_skip request_id=%s reason=already_claimed",
                job.request_id,
            )
            return

        tracer = new_tracer(
            self._traces,
            request_id=f"{job.request_id}:mem",
            user_id=job.user_id,
            session_id=job.session_id,
            workspace_id=job.workspace_id or None,
        )
        await tracer.begin()
        started = time.monotonic()
        try:
            await self._extract(job, tracer)
        except asyncio.CancelledError:
            await self._fail(job, "cancelled before finishing", STATUS_INTERRUPTED)
            await tracer.finish(
                status=CANCELED,
                end_reason="canceled",
                duration_ms=int((time.monotonic() - started) * 1000),
            )
            raise
        except Exception as exc:
            logger.warning(
                "memory_extraction_failed request_id=%s error=%s",
                job.request_id,
                exc,
                exc_info=True,
            )
            await self._fail(job, str(exc), STATUS_FAILED)
            await tracer.finish(
                status=ERROR,
                end_reason="memory_extraction_failed",
                duration_ms=int((time.monotonic() - started) * 1000),
                error=exc,
            )
            return

        await tracer.finish(
            status=OK,
            end_reason="completed",
            duration_ms=int((time.monotonic() - started) * 1000),
        )

    async def _extract(self, job: ExtractionJob, tracer) -> None:
        window: list[dict] = []
        async with tracer.step(MEMORY, "memory.window") as step:
            history = await self._messages.get_messages(job.user_id, job.session_id)
            window = [
                message
                for message in history
                if message.get("role") in ("user", "assistant")
                and message.get("content")
            ][-self._window :]
            step.metadata["messages"] = len(window)
            step.metadata["workspace"] = job.workspace_id or "(none)"

        async with tracer.step(MEMORY, "memory.prescreen") as step:
            candidates = prescreen(window)
            step.metadata["candidates"] = len(candidates)
            step.metadata["dropped"] = max(0, len(window) - len(candidates))

        if not candidates:
            await self._log.mark(
                job.request_id,
                STATUS_SKIPPED,
                candidates=0,
                judged=0,
                metrics={"window": len(window)},
                finished=True,
            )
            return

        default_scope = SCOPE_WORKSPACE if job.workspace_id else SCOPE_USER
        digest = await self._store.active_digest(
            job.user_id, scope_id=job.workspace_id, limit=self._digest_limit
        )

        client = self._client_factory(job)
        async with tracer.step(MEMORY, "memory.judge") as step:
            outcome = await judge(
                client,
                model=job.model,
                candidates=candidates,
                digest=digest,
                default_scope=default_scope,
                scope_id=job.workspace_id,
                timeout=self._judge_timeout,
            )
            step.metadata["judged"] = len(outcome.verdicts)
            step.metadata["digest"] = len(digest)
            if outcome.tokens is not None:
                step.metadata["tokens"] = outcome.tokens.total_tokens
            else:
                # 没上报 = 这笔支出没有计入账本。必须显式可见（同旧链路的教训）。
                step.metadata["tokens_unreported"] = True

        await self._record_usage(job, outcome.tokens)

        if not outcome.ok:
            await self._log.mark(
                job.request_id,
                STATUS_FAILED,
                candidates=len(candidates),
                judged=0,
                error=outcome.error,
                metrics={"window": len(window)},
                finished=True,
            )
            return

        counts = {_OUTCOME_ACCEPTED: 0, _OUTCOME_PENDING: 0, _OUTCOME_REJECTED: 0}
        async with tracer.step(MEMORY, "memory.persist") as step:
            for verdict in outcome.verdicts:
                result = await self._persist(job, verdict)
                counts[result] += 1
                if result == _OUTCOME_REJECTED:
                    logger.debug(
                        "memory_rejected request_id=%s action=%s reason=%s",
                        job.request_id,
                        verdict.action,
                        verdict.reason[:80],
                    )
            step.metadata.update(counts)

        if (
            outcome.verdicts
            and not counts[_OUTCOME_ACCEPTED]
            and not counts[_OUTCOME_PENDING]
            and not counts[_OUTCOME_REJECTED]
        ):  # pragma: no cover - 防御性：循环里必然累加，留着是为了失败可见
            logger.warning(
                "memory_extraction_all_dropped request_id=%s judged=%d",
                job.request_id,
                len(outcome.verdicts),
            )

        await self._log.mark(
            job.request_id,
            STATUS_DONE,
            candidates=len(candidates),
            judged=len(outcome.verdicts),
            accepted=counts[_OUTCOME_ACCEPTED],
            pending_conf=counts[_OUTCOME_PENDING],
            rejected=counts[_OUTCOME_REJECTED],
            metrics={
                "window": len(window),
                "accepted": counts[_OUTCOME_ACCEPTED],
                "pending": counts[_OUTCOME_PENDING],
            },
            finished=True,
        )
        logger.info(
            "memory_extraction_done request_id=%s candidates=%d judged=%d accepted=%d pending=%d rejected=%d",
            job.request_id,
            len(candidates),
            len(outcome.verdicts),
            counts[_OUTCOME_ACCEPTED],
            counts[_OUTCOME_PENDING],
            counts[_OUTCOME_REJECTED],
        )

    async def _persist(self, job: ExtractionJob, verdict) -> str:
        """落一条结论。返回 accepted / pending / rejected。"""
        if verdict.action == ACTION_DUPLICATE:
            return _OUTCOME_REJECTED

        scope, scope_id = verdict.scope, ""
        if scope == SCOPE_WORKSPACE and job.workspace_id:
            scope_id = job.workspace_id
        elif scope == SCOPE_WORKSPACE:
            scope = SCOPE_USER  # 不能凭空造一个工作区

        # 已生效的同内容：直接丢。留一条 candidate 等用户确认一个「已经生效」的东西，
        # 只会让待确认列表变成噪音。
        existing = await self._store.find_active_id(
            job.user_id, scope=scope, scope_id=scope_id, content=verdict.content
        )
        if existing is not None:
            return _OUTCOME_REJECTED

        status = (
            STATUS_ACTIVE
            if verdict.confidence >= threshold_for(scope)
            else STATUS_CANDIDATE
        )
        try:
            memory_id = await self._store.add(
                job.user_id,
                scope=scope,
                scope_id=scope_id,
                content=verdict.content,
                category=verdict.category,
                source=SOURCE_AGENT_INFERRED,
                confidence=verdict.confidence,
                priority=_PRIORITY_USER if scope == SCOPE_USER else _PRIORITY_WORKSPACE,
                status=status,
                evidence=[
                    EvidenceInput(
                        quote=verdict.quote,
                        session_id=job.session_id,
                        request_id=job.request_id,
                        message_id=verdict.message_id,
                    )
                ],
                # 矛盾指针必须落库，不论这条是 active 还是 candidate：
                #   · active → 下面立刻 supersede，指针只是留痕；
                #   · candidate → 用户点「确认」时才取代，指针是那时唯一的线索。
                # 校验由 store 统一做（同 user、同作用域、目标仍 active），
                # 不合法就丢指针而不是丢这条记忆。
                contradicts_id=(
                    verdict.contradicts_id if verdict.action == ACTION_CONTRADICTS else None
                ),
            )
        except MemoryInvalid as exc:
            logger.warning(
                "memory_persist_invalid request_id=%s error=%s", job.request_id, exc
            )
            return _OUTCOME_REJECTED

        if memory_id is None:
            # 撞上唯一索引：同状态同内容已经存在
            return _OUTCOME_REJECTED

        if (
            status == STATUS_ACTIVE
            and verdict.action == ACTION_CONTRADICTS
            and verdict.contradicts_id
        ):
            # 先落新行再取代旧行：反过来的话，新行一旦插不进去，
            # 旧行已经失效，这条事实就凭空消失了。
            try:
                await self._store.supersede(
                    job.user_id, verdict.contradicts_id, memory_id
                )
            except Exception:
                logger.warning(
                    "memory_supersede_failed request_id=%s old=%s new=%s",
                    job.request_id,
                    verdict.contradicts_id,
                    memory_id,
                    exc_info=True,
                )

        return _OUTCOME_PENDING if status == STATUS_CANDIDATE else _OUTCOME_ACCEPTED

    async def _record_usage(self, job: ExtractionJob, tokens) -> None:
        """把 Judge 的用量补记到本次 run 上。失败只告警：
        记账出错不该让已经抽出来的记忆丢掉。"""
        if tokens is None or self._usage is None or job.run is None:
            return
        try:
            await self._usage.add_auxiliary(job.run, tokens)
        except Exception:
            logger.warning(
                "memory_extraction_usage_failed request_id=%s", job.request_id,
                exc_info=True,
            )

    async def _fail(self, job: ExtractionJob, error: str, status: str) -> None:
        try:
            await self._log.mark(
                job.request_id, status, error=error, finished=True
            )
        except Exception:
            logger.warning(
                "memory_extraction_mark_failed request_id=%s", job.request_id,
                exc_info=True,
            )


class ExtractionScheduler:
    """受管理的后台任务集合：登记、异常兜底、退出 drain。

    刻意不用裸 `asyncio.create_task`：没有登记就没有 drain，没有 drain 就会在
    进程退出时留下「连接已关还在写库」的任务；没有 done 回调，异常会变成
    一条永远没人看的 `Task exception was never retrieved`。
    """

    def __init__(self, extractor: MemoryExtractor) -> None:
        self._extractor = extractor
        self._tasks: dict[str, asyncio.Task] = {}

    @property
    def pending(self) -> int:
        return len(self._tasks)

    def submit(self, job: ExtractionJob) -> None:
        """登记并启动。同步方法，绝不 await；任何失败只告警（I1）。"""
        if job.request_id in self._tasks:
            return
        try:
            task = asyncio.create_task(
                self._extractor.run(job),
                name=f"memory-extraction-{job.request_id}",
            )
        except RuntimeError:  # 没有运行中的事件循环（同步上下文）
            logger.warning(
                "memory_extraction_submit_failed request_id=%s reason=no_loop",
                job.request_id,
            )
            return
        self._tasks[job.request_id] = task
        task.add_done_callback(
            lambda finished: self._on_done(job.request_id, finished)
        )

    def _on_done(self, request_id: str, task: asyncio.Task) -> None:
        self._tasks.pop(request_id, None)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            # 走到这里说明 `MemoryExtractor.run` 的兜底也没接住（比如 CancelledError
            # 之外的 BaseException）。仍然必须留痕，否则异常会静默消失。
            logger.error(
                "memory_extraction_task_crashed request_id=%s error=%s",
                request_id,
                error,
                exc_info=error,
            )

    async def drain(self, timeout: float = 10.0) -> None:
        """退出前调用：给在跑的任务最多 timeout 秒，然后取消。

        必须接在 `db.close()` **之前**，否则任务会用一个已关闭的连接继续写库。
        """
        if not self._tasks:
            return
        tasks = list(self._tasks.values())
        done, pending = await asyncio.wait(tasks, timeout=timeout)
        if done:
            logger.info("memory_extraction_drain completed=%d", len(done))
        if pending:
            logger.warning(
                "memory_extraction_drain_cancel count=%d timeout=%.1fs",
                len(pending),
                timeout,
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
