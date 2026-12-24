"""记忆抽取编排与后台任务的测试。

重点不在「能抽出记忆」，而在四个容易出错的地方：

1. **失败必须可见且无副作用**：Judge 挂掉时库里零新增，登记表记 failed；
2. **幂等**：同一个 request_id 提交两次只抽一次；
3. **不误伤已生效的记忆**：低置信度的矛盾不 supersede 旧行（用户还没确认）；
4. **后台任务有独立 trace**：不能混进 run 的耗时，也不能复用 run 的 tracer
   （`Tracer.finish` 只 flush 一次，之后再打点会静默消失）。
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import aiosqlite

from edith_backend.internal.agentrun.service import Service
from edith_backend.internal.memory import (
    EXTRACTION_DONE,
    EXTRACTION_FAILED,
    EXTRACTION_SKIPPED,
    STATUS_ACTIVE,
    STATUS_CANDIDATE,
    STATUS_SUPERSEDED,
    EvidenceInput,
    ExtractionJob,
    ExtractionLog,
    ExtractionScheduler,
    MemoryExtractor,
    MemoryStore,
    create_schema,
)
from edith_backend.internal.trace import Store as TraceStore
from edith_backend.internal.trace.schema import create_schema as create_trace_schema

USER = "u1"
SESSION = "s1"
WORKSPACE = "w1"

USER_MESSAGE = {
    "id": 11,
    "role": "user",
    "content": "我以后都用 pnpm 管理依赖，不要用 npm",
}


class _Messages:
    def __init__(self, messages: list[dict]) -> None:
        self._messages = messages

    async def get_messages(self, user_id: str, session_id: str) -> list[dict]:
        return list(self._messages)


class _Usage:
    def __init__(self) -> None:
        self.calls: list = []

    async def add_auxiliary(self, run, tokens):
        self.calls.append(tokens)
        return None


class _Completions:
    def __init__(self, content: str) -> None:
        self.content = content
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=self.content))],
            usage=SimpleNamespace(prompt_tokens=20, completion_tokens=10, total_tokens=30),
        )


class _Client:
    def __init__(self, content: str) -> None:
        self.completions = _Completions(content)
        self.chat = SimpleNamespace(completions=self.completions)


def _payload(*, confidence: float = 0.95, action: str = "new", scope: str = "user",
             content: str = "用户偏好 pnpm", contradicts_id: int | None = None) -> str:
    return json.dumps(
        {
            "memory": [
                {
                    "index": 0,
                    "keep": True,
                    "content": content,
                    "category": "preference",
                    "scope": scope,
                    "confidence": confidence,
                    "action": action,
                    "contradicts_id": contradicts_id,
                    "reason": "用户明确表达",
                }
            ]
        },
        ensure_ascii=False,
    )


def _job(request_id: str = "r1", workspace_id: str = WORKSPACE, run=None) -> ExtractionJob:
    return ExtractionJob(
        request_id=request_id,
        user_id=USER,
        session_id=SESSION,
        workspace_id=workspace_id,
        run=run,
        model="test-model",
        base_url=None,
        api_key="sk-test",
    )


async def _fresh(
    payload: str,
    messages: list[dict] | None = None,
    *,
    traces=None,
    usage=None,
):
    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await create_schema(db)
    store = MemoryStore(db)
    log = ExtractionLog(db)
    client = _Client(payload)
    extractor = MemoryExtractor(
        store=store,
        log=log,
        messages=_Messages(messages if messages is not None else [USER_MESSAGE]),
        traces=traces,
        usage=usage,
        client_factory=lambda job: client,
    )
    return db, store, log, extractor, client


# ---------------------------------------------------------------- 正常路径


def test_high_confidence_becomes_active_with_evidence() -> None:
    async def go() -> None:
        db, store, log, extractor, _client = await _fresh(_payload())
        try:
            await extractor.run(_job())

            rows = await store.list(USER)
            assert len(rows) == 1
            row = rows[0]
            assert row["status"] == STATUS_ACTIVE
            assert row["source"] == "agent_inferred"
            assert row["confidence"] == 0.95
            assert row["scope"] == "user"  # 内容不是项目专属，落用户级

            evidence = await store.list_evidence(USER, row["id"])
            # quote 是用户消息原文（含逗号的那一整句），不是切分后的片段
            assert [item["quote"] for item in evidence] == [USER_MESSAGE["content"]]
            assert evidence[0]["message_id"] == 11
            assert evidence[0]["request_id"] == "r1"

            entry = await log.get("r1")
            assert entry is not None
            assert entry["status"] == EXTRACTION_DONE
            assert entry["accepted"] == 1
        finally:
            await db.close()

    asyncio.run(go())


def test_low_confidence_becomes_candidate() -> None:
    """低置信度不生效：默认列表里看不到，只有显式查 candidate 才出现。"""

    async def go() -> None:
        db, store, log, extractor, _client = await _fresh(_payload(confidence=0.4))
        try:
            await extractor.run(_job())

            assert await store.list(USER) == []
            pending = await store.list(USER, status=STATUS_CANDIDATE)
            assert len(pending) == 1
            assert pending[0]["confidence"] == 0.4

            entry = await log.get("r1")
            assert entry is not None
            assert entry["pending_conf"] == 1
        finally:
            await db.close()

    asyncio.run(go())


def test_workspace_scope_is_kept_when_workspace_present() -> None:
    async def go() -> None:
        db, store, _log, extractor, _client = await _fresh(_payload(scope="workspace"))
        try:
            await extractor.run(_job())
            rows = await store.list(USER, scope="workspace", scope_id=WORKSPACE)
            assert len(rows) == 1
            assert rows[0]["scope_id"] == WORKSPACE
            assert rows[0]["priority"] == 90  # 低于用户手写的 100
        finally:
            await db.close()

    asyncio.run(go())


def test_run_without_workspace_extracts_user_scope() -> None:
    """G8：普通对话（无工作区）也必须抽取，作用域为用户级。"""

    async def go() -> None:
        db, store, _log, extractor, _client = await _fresh(
            _payload(scope="workspace")
        )
        try:
            await extractor.run(_job(workspace_id=""))
            rows = await store.list(USER)
            assert len(rows) == 1
            # Judge 说要 workspace，但没有工作区：降级为用户级而不是丢弃
            assert rows[0]["scope"] == "user"
            assert rows[0]["scope_id"] == ""
        finally:
            await db.close()

    asyncio.run(go())


# ---------------------------------------------------------------- 幂等与去重


def test_same_request_id_is_extracted_once() -> None:
    async def go() -> None:
        db, store, log, extractor, client = await _fresh(_payload())
        try:
            await extractor.run(_job("r1"))
            await extractor.run(_job("r1"))

            assert len(await store.list(USER)) == 1
            assert len(client.completions.calls) == 1  # 第二次连模型都没调
            cursor = await db.execute("SELECT COUNT(*) FROM memory_extractions")
            row = await cursor.fetchone()
            await cursor.close()
            assert tuple(row) == (1,)
            assert (await log.get("r1"))["status"] == EXTRACTION_DONE
        finally:
            await db.close()

    asyncio.run(go())


def test_repeated_candidate_is_deduped() -> None:
    """两个 run 抽出同一句低置信度内容：只能有一条 candidate。"""

    async def go() -> None:
        db, store, _log, extractor, _client = await _fresh(_payload(confidence=0.4))
        try:
            await extractor.run(_job("r1"))
            await extractor.run(_job("r2"))
            pending = await store.list(USER, status=STATUS_CANDIDATE)
            assert len(pending) == 1
        finally:
            await db.close()

    asyncio.run(go())


def test_existing_active_suppresses_candidate() -> None:
    """同内容已经生效时不再造候选：待确认列表里不该出现一个「已经生效」的东西。"""

    async def go() -> None:
        db, store, log, extractor, _client = await _fresh(_payload(confidence=0.4))
        try:
            await store.add(
                USER,
                scope="user",
                scope_id="",
                content="用户偏好 pnpm",
                status=STATUS_ACTIVE,
            )
            await extractor.run(_job())

            assert len(await store.list(USER)) == 1
            assert await store.list(USER, status=STATUS_CANDIDATE) == []
            entry = await log.get("r1")
            assert entry is not None
            assert entry["rejected"] == 1
        finally:
            await db.close()

    asyncio.run(go())


def test_duplicate_action_is_discarded() -> None:
    async def go() -> None:
        db, store, log, extractor, _client = await _fresh(_payload(action="duplicate"))
        try:
            await extractor.run(_job())
            assert await store.list(USER, status="all") == []
            entry = await log.get("r1")
            assert entry is not None
            assert entry["rejected"] == 1
        finally:
            await db.close()

    asyncio.run(go())


# ---------------------------------------------------------------- 冲突


def test_contradiction_supersedes_old_row() -> None:
    async def go() -> None:
        db, store, _log, extractor, _client = await _fresh(
            _payload(action="contradicts", content="统一用 pnpm", contradicts_id=1)
        )
        try:
            old = await store.add(
                USER, scope="user", scope_id="", content="统一用 npm"
            )
            assert old == 1

            await extractor.run(_job())

            old_row = await store.get(USER, old)
            assert old_row is not None
            assert old_row["status"] == STATUS_SUPERSEDED
            assert old_row["superseded_by"] != old

            active = await store.list(USER)
            assert [row["content"] for row in active] == ["统一用 pnpm"]
        finally:
            await db.close()

    asyncio.run(go())


def test_low_confidence_contradiction_does_not_supersede() -> None:
    """没把握的矛盾不该让已生效的记忆失效——等用户确认时再走 promote 的取代逻辑。"""

    async def go() -> None:
        db, store, _log, extractor, _client = await _fresh(
            _payload(
                action="contradicts",
                content="统一用 pnpm",
                confidence=0.3,
                contradicts_id=1,
            )
        )
        try:
            old = await store.add(
                USER, scope="user", scope_id="", content="统一用 npm"
            )
            await extractor.run(_job())

            old_row = await store.get(USER, old)
            assert old_row is not None
            assert old_row["status"] == STATUS_ACTIVE
            assert len(await store.list(USER, status=STATUS_CANDIDATE)) == 1
        finally:
            await db.close()

    asyncio.run(go())


# ---------------------------------------------------------------- 失败与空转


def test_judge_garbage_writes_nothing_and_marks_failed() -> None:
    async def go() -> None:
        db, store, log, extractor, _client = await _fresh("这不是 JSON")
        try:
            await extractor.run(_job())
            assert await store.list(USER, status="all") == []
            entry = await log.get("r1")
            assert entry is not None
            assert entry["status"] == EXTRACTION_FAILED
            assert entry["error"]
        finally:
            await db.close()

    asyncio.run(go())


def test_no_candidates_marks_skipped() -> None:
    async def go() -> None:
        messages = [{"id": 1, "role": "user", "content": "你好"}]
        db, store, log, extractor, client = await _fresh(_payload(), messages)
        try:
            await extractor.run(_job())
            assert await store.list(USER, status="all") == []
            assert client.completions.calls == []  # 没有候选就不调模型
            entry = await log.get("r1")
            assert entry is not None
            assert entry["status"] == EXTRACTION_SKIPPED
        finally:
            await db.close()

    asyncio.run(go())


def test_usage_is_recorded_after_run() -> None:
    """Judge 成本要记在本次 run 上，否则账单里多一笔而账本没有。"""

    async def go() -> None:
        usage = _Usage()
        db, _store, _log, extractor, _client = await _fresh(_payload(), usage=usage)
        try:
            run = SimpleNamespace(request_id="r1", user_id=USER, session_id=SESSION)
            await extractor.run(_job(run=run))
            assert len(usage.calls) == 1
            assert usage.calls[0].total_tokens == 30
        finally:
            await db.close()

    asyncio.run(go())


# ---------------------------------------------------------------- 可观测性


def test_extraction_writes_its_own_trace_row() -> None:
    """独立 trace 行：抽取的耗时不能算进 run 的墙钟自耗时。"""

    async def go() -> None:
        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await create_schema(db)
        await create_trace_schema(db)
        traces = TraceStore(db)
        store = MemoryStore(db)
        log = ExtractionLog(db)
        extractor = MemoryExtractor(
            store=store,
            log=log,
            messages=_Messages([USER_MESSAGE]),
            traces=traces,
            client_factory=lambda job: _Client(_payload()),
        )
        try:
            await extractor.run(_job("run-9"))
            cursor = await db.execute("SELECT request_id, status FROM traces ORDER BY request_id")
            rows = await cursor.fetchall()
            await cursor.close()
            assert [tuple(row) for row in rows] == [("run-9:mem", "ok")]
        finally:
            await db.close()

    asyncio.run(go())


def test_recover_interrupted_marks_leftover_rows() -> None:
    async def go() -> None:
        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await create_schema(db)
        log = ExtractionLog(db)
        try:
            assert await log.claim(
                request_id="r-old", user_id=USER, session_id=SESSION
            )
            recovered = await log.recover_interrupted()
            assert recovered == 1
            entry = await log.get("r-old")
            assert entry is not None
            assert entry["status"] == "interrupted"
        finally:
            await db.close()

    asyncio.run(go())


# ---------------------------------------------------------------- 调度器与接线


def test_scheduler_drains_pending_tasks() -> None:
    async def go() -> None:
        db, store, log, extractor, _client = await _fresh(_payload())
        scheduler = ExtractionScheduler(extractor)
        try:
            scheduler.submit(_job("r1"))
            scheduler.submit(_job("r2"))
            assert scheduler.pending == 2
            await scheduler.drain(timeout=5)
            assert scheduler.pending == 0
            # 两个任务都跑完了；同内容只留一条，第二个被去重
            assert len(await store.list(USER)) == 1
            assert (await log.get("r1"))["status"] == EXTRACTION_DONE
            second = await log.get("r2")
            assert second is not None
            assert second["status"] == EXTRACTION_DONE
            assert second["rejected"] == 1
        finally:
            await db.close()

    asyncio.run(go())


def test_scheduler_swallows_extractor_crash() -> None:
    """抽取任务内部抛出 BaseException 时，调度器必须留痕且不影响其它任务。"""

    async def go() -> None:
        class _Boom:
            async def run(self, job):
                raise RuntimeError("boom")

        scheduler = ExtractionScheduler(_Boom())
        scheduler.submit(_job("r1"))
        await scheduler.drain(timeout=5)
        assert scheduler.pending == 0

    asyncio.run(go())


class _RecordingScheduler:
    def __init__(self) -> None:
        self.jobs: list[ExtractionJob] = []

    def submit(self, job: ExtractionJob) -> None:
        self.jobs.append(job)


def _configured(workspace_id: str = ""):
    return SimpleNamespace(
        request=SimpleNamespace(
            request_id="r1",
            user_id=USER,
            session_id=SESSION,
            workspace_id=workspace_id,
        ),
        definition=SimpleNamespace(api_model="test-model", base_url=None),
        api_key="sk-test",
    )


def test_submit_only_on_completed() -> None:
    """取消/失败的 run 不抽取：上下文被截断，Judge 更容易判错作用域。"""
    scheduler = _RecordingScheduler()
    service = SimpleNamespace(memory_extractions=scheduler)

    Service._submit_memory_extraction(service, _configured(), SimpleNamespace(), "run.canceled")
    assert scheduler.jobs == []

    Service._submit_memory_extraction(service, _configured(), SimpleNamespace(), "run.completed")
    assert len(scheduler.jobs) == 1
    assert scheduler.jobs[0].model == "test-model"


def test_submit_without_scheduler_is_noop() -> None:
    service = SimpleNamespace(memory_extractions=None)
    # 不应抛异常：没有抽取能力时 run 必须照常结束
    Service._submit_memory_extraction(service, _configured(), SimpleNamespace(), "run.completed")


def test_submit_swallows_submit_errors() -> None:
    class _Broken:
        def submit(self, job):
            raise RuntimeError("scheduler broke")

    service = SimpleNamespace(memory_extractions=_Broken())
    Service._submit_memory_extraction(service, _configured(), SimpleNamespace(), "run.completed")


def test_add_status_is_validated() -> None:
    """阶段 2 给 add 加了 status 参数，非法值必须被拒而不是写进库。"""

    async def go() -> None:
        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await create_schema(db)
        store = MemoryStore(db)
        try:
            try:
                await store.add(
                    USER, scope="user", scope_id="", content="x", status="bogus"
                )
            except Exception as exc:
                assert "status" in str(exc)
            else:  # pragma: no cover - 校验失效才会到这里
                raise AssertionError("expected MemoryInvalid")
        finally:
            await db.close()

    asyncio.run(go())
