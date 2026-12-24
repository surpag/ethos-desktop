"""记忆生命周期与冲突处理（阶段 4）。

阶段 2 已经能在**高置信度**的矛盾上直接取代旧记忆。这一阶段补的是另外两件事：

1. 低置信度的矛盾会落成 `candidate`——那时「我打算取代谁」必须一起存下来，
   否则用户点「确认」只会得到一条与旧记忆并存的新记忆，而旧的那条还在注入。
2. 取代必须限制在同一作用域内：「我用 pnpm」与「这个仓库用 npm」可以同时成立，
   跨作用域取代等于把一个项目的决定悄悄升级成全局事实。
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import aiosqlite

from edith_backend.internal.memory import (
    STATUS_ACTIVE,
    STATUS_CANDIDATE,
    STATUS_SUPERSEDED,
    ExtractionJob,
    ExtractionLog,
    MemoryExtractor,
    MemoryStore,
    create_schema,
)

USER = "u-life"
WORKSPACE = "w-life"


async def _fresh() -> tuple[aiosqlite.Connection, MemoryStore]:
    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await create_schema(db)
    return db, MemoryStore(db)


def _status(row: dict | None) -> str:
    assert row is not None
    return str(row["status"])


# ---------------------------------------------------------------- 确认时取代


def test_promote_supersedes_contradicted_memory() -> None:
    """候选确认后，抽取时记下的矛盾对象必须一起失效。"""

    async def go() -> None:
        db, store = await _fresh()
        try:
            old = await store.add(
                USER, scope="user", scope_id="", content="依赖用 npm 管理",
                category="preference",
            )
            assert old is not None
            candidate = await store.add(
                USER,
                scope="user",
                scope_id="",
                content="依赖改用 yarn 管理",
                category="preference",
                confidence=0.6,
                status=STATUS_CANDIDATE,
                contradicts_id=old,
            )
            assert candidate is not None

            pending = await store.get(USER, candidate)
            assert pending is not None
            assert pending["contradicts_id"] == old

            assert await store.promote(USER, candidate) is True

            promoted = await store.get(USER, candidate)
            retired = await store.get(USER, old)
            assert _status(promoted) == STATUS_ACTIVE
            assert _status(retired) == STATUS_SUPERSEDED
            assert retired["superseded_by"] == candidate
        finally:
            await db.close()

    asyncio.run(go())


def test_contradiction_pointer_dropped_across_scopes() -> None:
    """项目级旧记忆不能被用户级的候选取代：指针在写入时就被丢掉。"""

    async def go() -> None:
        db, store = await _fresh()
        try:
            project = await store.add(
                USER, scope="workspace", scope_id=WORKSPACE,
                content="这个仓库用 npm", category="convention",
            )
            assert project is not None
            candidate = await store.add(
                USER,
                scope="user",
                scope_id="",
                content="我习惯用 pnpm",
                category="preference",
                status=STATUS_CANDIDATE,
                contradicts_id=project,
            )
            assert candidate is not None
            row = await store.get(USER, candidate)
            assert row["contradicts_id"] is None

            assert await store.promote(USER, candidate) is True
            # 项目约定仍然是 active：两条不冲突，只是作用域不同
            still = await store.get(USER, project)
            assert _status(still) == STATUS_ACTIVE
        finally:
            await db.close()

    asyncio.run(go())


# ---------------------------------------------------------------- 取代的作用域


def test_supersede_rejects_cross_workspace() -> None:
    async def go() -> None:
        db, store = await _fresh()
        try:
            one = await store.add(
                USER, scope="workspace", scope_id="w1",
                content="w1 用 SQLite", category="decision",
            )
            two = await store.add(
                USER, scope="workspace", scope_id="w2",
                content="w2 用 Postgres", category="decision",
            )
            assert one is not None and two is not None
            assert await store.supersede(USER, one, two) is False
            assert _status(await store.get(USER, one)) == STATUS_ACTIVE
        finally:
            await db.close()

    asyncio.run(go())


def test_supersede_within_scope_links_successor() -> None:
    async def go() -> None:
        db, store = await _fresh()
        try:
            old = await store.add(
                USER, scope="user", scope_id="", content="提交信息用中文",
                category="convention",
            )
            new = await store.add(
                USER, scope="user", scope_id="", content="提交信息用英文",
                category="convention",
            )
            assert old is not None and new is not None
            assert await store.supersede(USER, old, new) is True
            retired = await store.get(USER, old)
            assert _status(retired) == STATUS_SUPERSEDED
            assert retired["superseded_by"] == new
        finally:
            await db.close()

    asyncio.run(go())


def test_supersede_missing_target_is_noop() -> None:
    async def go() -> None:
        db, store = await _fresh()
        try:
            old = await store.add(
                USER, scope="user", scope_id="", content="随便一条", category="fact"
            )
            assert old is not None
            assert await store.supersede(USER, old, 999) is False
            assert _status(await store.get(USER, old)) == STATUS_ACTIVE
        finally:
            await db.close()

    asyncio.run(go())


# ---------------------------------------------------------------- 抽取链路


class _Completions:
    def __init__(self, content: str) -> None:
        self.content = content

    async def create(self, **kwargs):
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=self.content))],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )


class _Client:
    def __init__(self, content: str) -> None:
        self.chat = SimpleNamespace(completions=_Completions(content))


class _Messages:
    async def get_messages(self, user_id: str, session_id: str) -> list[dict]:
        return [
            {"id": 21, "role": "user", "content": "以后依赖改用 yarn，不要用 pnpm 了"}
        ]


def _contradicts_payload(contradicts_id: int, *, confidence: float) -> str:
    return json.dumps(
        {
            "memory": [
                {
                    "index": 0,
                    "keep": True,
                    "content": "依赖改用 yarn",
                    "category": "preference",
                    "scope": "user",
                    "confidence": confidence,
                    "action": "contradicts",
                    "contradicts_id": contradicts_id,
                    "reason": "与已有偏好矛盾",
                }
            ]
        },
        ensure_ascii=False,
    )


def test_low_confidence_contradiction_keeps_pointer() -> None:
    """0.6 的矛盾落 candidate，但「打算取代谁」不能丢。"""

    async def go() -> None:
        db, store = await _fresh()
        try:
            old = await store.add(
                USER, scope="user", scope_id="", content="依赖用 pnpm",
                category="preference",
            )
            assert old is not None
            extractor = MemoryExtractor(
                store=store,
                log=ExtractionLog(db),
                messages=_Messages(),
                client_factory=lambda job: _Client(
                    _contradicts_payload(old, confidence=0.6)
                ),
            )
            await extractor.run(
                ExtractionJob(
                    request_id="r-life",
                    user_id=USER,
                    session_id="s1",
                    model="test-model",
                    api_key="sk-test",
                )
            )

            rows = await store.list(USER, status=STATUS_CANDIDATE)
            assert len(rows) == 1
            candidate = rows[0]
            assert candidate["contradicts_id"] == old
            # 低置信度不得直接让旧记忆失效
            assert _status(await store.get(USER, old)) == STATUS_ACTIVE

            assert await store.promote(USER, int(candidate["id"])) is True
            retired = await store.get(USER, old)
            assert _status(retired) == STATUS_SUPERSEDED
            assert retired["superseded_by"] == candidate["id"]
        finally:
            await db.close()

    asyncio.run(go())


def test_high_confidence_contradiction_replaces_immediately() -> None:
    async def go() -> None:
        db, store = await _fresh()
        try:
            old = await store.add(
                USER, scope="user", scope_id="", content="依赖用 pnpm",
                category="preference",
            )
            assert old is not None
            extractor = MemoryExtractor(
                store=store,
                log=ExtractionLog(db),
                messages=_Messages(),
                client_factory=lambda job: _Client(
                    _contradicts_payload(old, confidence=0.95)
                ),
            )
            await extractor.run(
                ExtractionJob(
                    request_id="r-life-2",
                    user_id=USER,
                    session_id="s1",
                    model="test-model",
                    api_key="sk-test",
                )
            )
            retired = await store.get(USER, old)
            assert _status(retired) == STATUS_SUPERSEDED
            active = await store.list(USER, status=STATUS_ACTIVE)
            assert [row["content"] for row in active] == ["依赖改用 yarn"]
        finally:
            await db.close()

    asyncio.run(go())


# ---------------------------------------------------------------- HTTP 契约


def test_confirm_exposes_supersedes_in_detail(client) -> None:
    """详情里要能说清「确认后会取代哪条」，前端才敢把它放在确认按钮旁边。"""
    old = client.post(
        "/internal/memories",
        json={"userId": "u-life-http", "content": "依赖用 npm", "category": "preference"},
    )
    assert old.status_code == 200, old.text
    old_id = old.json()["id"]

    created = client.post(
        "/internal/memories",
        json={
            "userId": "u-life-http",
            "content": "依赖改用 yarn",
            "category": "preference",
            "status": "candidate",
            "contradictsId": old_id,
        },
    )
    assert created.status_code == 200, created.text
    candidate_id = created.json()["id"]

    detail = client.get(
        f"/internal/memories/{candidate_id}", params={"userId": "u-life-http"}
    )
    assert detail.status_code == 200
    payload = detail.json()
    assert payload["contradictsId"] == old_id
    assert payload["supersedes"] == {"id": old_id, "content": "依赖用 npm"}

    confirmed = client.post(
        f"/internal/memories/{candidate_id}/confirm", json={"userId": "u-life-http"}
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["status"] == "active"
    # 确认之后不再有「将取代」，因为它已经取代完了
    assert confirmed.json()["supersedes"] is None

    retired = client.get(f"/internal/memories/{old_id}", params={"userId": "u-life-http"})
    assert retired.status_code == 200
    assert retired.json()["status"] == "superseded"
    assert retired.json()["supersededBy"] == candidate_id
