"""记忆召回与注入渲染的测试（阶段 3）。

这一层最容易出的错不是「没捞到」，而是「捞到了不该捞的」，所以断言偏向负样本：

1. 零命中的项目记忆**不进注入**（否则无关记忆会靠 id/priority 长期占位）；
2. `candidate` 不进注入（用户还没确认的东西不能改变 Agent 行为）；
3. 作用域隔离：别的项目的约定不能出现；
4. 预算截断必须把省略条数交回去（截断不可见 = 无法归因）；
5. 会话段只带摘要与未完成项，已完成的不重复占上下文。
"""

from __future__ import annotations

import asyncio
from typing import Any

import aiosqlite

from edith_backend.internal.memory import (
    STATUS_CANDIDATE,
    MemoryRecaller,
    MemoryStore,
    create_schema,
    extract_keywords,
)

USER = "u-recall"
OTHER = "u-other"
WORKSPACE = "w-recall"


async def _fresh(**kwargs: Any):
    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await create_schema(db)
    store = MemoryStore(db)
    return db, store, MemoryRecaller(store, **kwargs)


async def _add(store: MemoryStore, content: str, **kwargs: Any) -> int | None:
    scope = kwargs.pop("scope", "user")
    scope_id = kwargs.pop("scope_id", "")
    return await store.add(
        kwargs.pop("user_id", USER),
        scope=scope,
        scope_id=scope_id,
        content=content,
        **kwargs,
    )


# ---------------------------------------------------------------- 关键词


def test_extract_keywords_keeps_ascii_and_cjk_bigrams() -> None:
    keywords = extract_keywords("以后都用 pnpm 管理依赖")
    assert "pnpm" in keywords
    assert "依赖" in keywords
    # 停用二元组不进检索词，否则任何一句话都能命中任何一条记忆
    assert "以后" not in keywords


def test_extract_keywords_caps_huge_input() -> None:
    """粘贴一段长日志不会产出上千个检索词。"""
    assert len(extract_keywords("a1 " * 200)) <= 24


# ---------------------------------------------------------------- 作用域


def test_user_memories_always_injected() -> None:
    """用户级记忆不检索：数量少且「总是该生效」。"""

    async def go() -> None:
        db, store, recaller = await _fresh()
        try:
            await _add(store, "回答尽量用中文", category="preference")
            await _add(store, "提交信息统一用英文", category="convention")
            result = await recaller.recall(USER, query="帮我看看这个函数")
            assert result.injected == 2
            assert "回答尽量用中文" in result.text
            assert "提交信息统一用英文" in result.text
        finally:
            await db.close()

    asyncio.run(go())


def test_other_users_and_workspaces_do_not_leak() -> None:
    async def go() -> None:
        db, store, recaller = await _fresh()
        try:
            await _add(store, "别的项目的约定", scope="workspace", scope_id="w-other")
            await _add(store, "别人的偏好", user_id=OTHER, category="preference")
            result = await recaller.recall(USER, workspace_id=WORKSPACE, query="约定")
            assert "别的项目的约定" not in result.text
            assert "别人的偏好" not in result.text
            assert result.injected == 0
        finally:
            await db.close()

    asyncio.run(go())


# ---------------------------------------------------------------- 检索


def test_workspace_candidates_rank_by_hit_not_by_id() -> None:
    """先写入的高优先级无关记忆，不能因为 id 小而排到相关记忆前面。"""

    async def go() -> None:
        db, store, recaller = await _fresh()
        try:
            # id 更小、priority 更高，但与本轮输入毫无字面交集
            await _add(
                store,
                "数据库迁移一律先备份再执行",
                scope="workspace",
                scope_id=WORKSPACE,
                priority=300,
            )
            # id 更大、priority 更低，但命中「依赖」
            await _add(
                store,
                "依赖用 uv 管理，不要直接 pip install",
                scope="workspace",
                scope_id=WORKSPACE,
                priority=90,
            )
            result = await recaller.recall(
                USER, workspace_id=WORKSPACE, query="这个依赖怎么装"
            )
            assert "依赖用 uv 管理" in result.text
            assert "数据库迁移" not in result.text
            assert result.fallback is False
        finally:
            await db.close()

    asyncio.run(go())


def test_workspace_fallback_is_visible_and_capped() -> None:
    """零命中时按 priority 取少数几条兜底，并把这件事标记出来。"""

    async def go() -> None:
        db, store, recaller = await _fresh(fallback_limit=1)
        try:
            await _add(
                store, "测试一律先跑 pytest", scope="workspace",
                scope_id=WORKSPACE, priority=200,
            )
            await _add(
                store, "分支命名用 feature/ 前缀", scope="workspace",
                scope_id=WORKSPACE, priority=100,
            )
            result = await recaller.recall(USER, workspace_id=WORKSPACE, query="zzz")
            assert result.fallback is True
            assert "测试一律先跑 pytest" in result.text
            # 兜底条数受 fallback_limit 约束
            assert "分支命名" not in result.text
        finally:
            await db.close()

    asyncio.run(go())


def test_candidate_is_never_injected() -> None:
    """待确认的记忆不能改变 Agent 行为——这是 candidate 状态存在的意义。"""

    async def go() -> None:
        db, store, recaller = await _fresh()
        try:
            await _add(
                store, "提交信息用英文", status=STATUS_CANDIDATE, category="convention"
            )
            result = await recaller.recall(USER, query="提交信息")
            assert result.injected == 0
            assert result.text == ""
        finally:
            await db.close()

    asyncio.run(go())


# ---------------------------------------------------------------- 预算


def test_budget_truncation_reports_omitted() -> None:
    async def go() -> None:
        db, store, recaller = await _fresh(user_budget=60)
        try:
            for index in range(3):
                await _add(store, f"偏好第{index}条：" + "细节" * 20, category="preference")
            result = await recaller.recall(USER, query="")
            assert result.injected == 1
            assert result.omitted == 2
            # 截断必须写在 prompt 里，模型才知道「还有别的」
            assert "另有 2 条记忆因长度限制未展示" in result.text
        finally:
            await db.close()

    asyncio.run(go())


def test_decision_and_convention_carry_a_tag() -> None:
    """决策/约定带来源标记，模型才会当结论；偏好不带，避免噪音。"""

    async def go() -> None:
        db, store, recaller = await _fresh()
        try:
            await _add(store, "用 SQLite 存本地数据", category="decision")
            await _add(store, "提交信息用英文", category="convention")
            await _add(store, "喜欢短回答", category="preference")
            result = await recaller.recall(USER, query="")
            assert "（已定）用 SQLite 存本地数据" in result.text
            assert "（约定）提交信息用英文" in result.text
            assert "（已定）喜欢短回答" not in result.text
            assert "- 喜欢短回答" in result.text
        finally:
            await db.close()

    asyncio.run(go())


# ---------------------------------------------------------------- 会话段


class _Summaries:
    def __init__(self, text: str) -> None:
        self._text = text

    async def get_summary(self, user_id: str, session_id: str):
        return {"summary": self._text, "summarized_until_id": 1}


class _Plans:
    def __init__(self, items: list[dict]) -> None:
        self._items = items

    async def latest(self, user_id: str, session_id: str):
        return {"request_id": "r1", "revision": 2, "items": self._items}


def test_session_section_uses_summary_and_pending_items() -> None:
    async def go() -> None:
        db, store, recaller = await _fresh(
            summaries=_Summaries("把抽取链路改成后台任务"),
            plans=_Plans(
                [
                    {"id": "1", "title": "写 recall", "status": "done"},
                    {"id": "2", "title": "接线 configuration", "status": "pending"},
                ]
            ),
        )
        try:
            result = await recaller.recall(USER, session_id="s1", query="")
            assert "【当前进展】" in result.text
            assert "摘要：把抽取链路改成后台任务" in result.text
            assert "接线 configuration" in result.text
            # 已完成项不重复占上下文
            assert "写 recall" not in result.text
        finally:
            await db.close()

    asyncio.run(go())


def test_session_read_failure_does_not_break_recall() -> None:
    """摘要/计划读失败只丢那一段，不能把整次召回变成异常。"""

    class _Broken:
        async def get_summary(self, user_id: str, session_id: str):
            raise RuntimeError("boom")

        async def latest(self, user_id: str, session_id: str):
            raise RuntimeError("boom")

    async def go() -> None:
        db, store, recaller = await _fresh(summaries=_Broken(), plans=_Broken())
        try:
            await _add(store, "回答用中文", category="preference")
            result = await recaller.recall(USER, session_id="s1", query="")
            assert "回答用中文" in result.text
            assert "【当前进展】" not in result.text
        finally:
            await db.close()

    asyncio.run(go())


def test_empty_store_renders_nothing() -> None:
    async def go() -> None:
        db, store, recaller = await _fresh()
        try:
            result = await recaller.recall(USER, workspace_id=WORKSPACE, query="随便说点什么")
            assert result.text == ""
            assert result.injected == 0
            assert result.omitted == 0
        finally:
            await db.close()

    asyncio.run(go())
