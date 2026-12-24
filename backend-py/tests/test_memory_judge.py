"""Memory Judge 的解析与容错测试。

Judge 的所有失败都必须是**可降级且可见的**：
- 格式脏（围栏、前后废话）→ 尽量解析出来；
- 完全解析不了 → 返回 error，调用方记 failed，库里零新增；
- 单条字段非法 → 只丢那一条，不连坐。

最不能接受的是「看起来成功、实际什么都没写」——所以每条失败路径都要断言。
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from edith_backend.internal.memory.judge import (
    ACTION_CONTRADICTS,
    ACTION_DUPLICATE,
    build_prompt,
    judge,
    parse_verdicts,
)
from edith_backend.internal.memory.prescreen import Candidate

CANDIDATES = [
    Candidate(content="我以后都用 pnpm", quote="我以后都用 pnpm", message_id=11),
    Candidate(content="不要用 npm", quote="不要用 npm", message_id=12),
]

DIGEST = [{"id": 3, "scope": "user", "content": "喜欢简洁的解释"}]


def _verdict(**overrides) -> dict:
    payload = {
        "index": 0,
        "keep": True,
        "content": "用户偏好 pnpm",
        "category": "preference",
        "scope": "user",
        "confidence": 0.95,
        "action": "new",
        "reason": "明确表达",
    }
    payload.update(overrides)
    return payload


def _payload(items: list[dict]) -> str:
    return json.dumps({"memory": items}, ensure_ascii=False)


def test_build_prompt_contains_digest_and_candidates() -> None:
    prompt = build_prompt(
        CANDIDATES, DIGEST, default_scope="user", scope_id=""
    )
    assert "[3] user | 喜欢简洁的解释" in prompt
    assert "[0] 我以后都用 pnpm" in prompt
    assert "user | workspace" in prompt


def test_parse_plain_json() -> None:
    verdicts = parse_verdicts(
        _payload([_verdict()]), CANDIDATES, default_scope="user", scope_id=""
    )
    assert len(verdicts) == 1
    verdict = verdicts[0]
    assert verdict.content == "用户偏好 pnpm"
    assert verdict.category == "preference"
    assert verdict.confidence == 0.95
    # 证据来自候选原文，不是模型给的 content
    assert verdict.quote == "我以后都用 pnpm"
    assert verdict.message_id == 11


def test_parse_code_fence_and_chatter() -> None:
    raw = "好的，下面是结果：\n```json\n" + _payload([_verdict()]) + "\n```\n以上。"
    verdicts = parse_verdicts(
        raw, CANDIDATES, default_scope="user", scope_id=""
    )
    assert len(verdicts) == 1


def test_parse_plain_array() -> None:
    raw = json.dumps([_verdict()], ensure_ascii=False)
    verdicts = parse_verdicts(
        raw, CANDIDATES, default_scope="user", scope_id=""
    )
    assert len(verdicts) == 1


def test_parse_garbage_returns_empty() -> None:
    assert parse_verdicts("完全不是 JSON", CANDIDATES, default_scope="user", scope_id="") == []
    assert parse_verdicts("", CANDIDATES, default_scope="user", scope_id="") == []


def test_keep_false_is_dropped() -> None:
    verdicts = parse_verdicts(
        _payload([_verdict(keep=False)]), CANDIDATES, default_scope="user", scope_id=""
    )
    assert verdicts == []


def test_invalid_single_item_does_not_drop_others() -> None:
    """一条非法只丢一条：整批连坐会让「模型偶尔多说一句」变成整轮无记忆。"""
    verdicts = parse_verdicts(
        _payload(
            [
                _verdict(index=0, category="不存在的分类", confidence=9),
                _verdict(index=1, content="不要用 npm", action="what"),
            ]
        ),
        CANDIDATES,
        default_scope="user",
        scope_id="",
    )
    assert len(verdicts) == 2
    # 非法分类退回 fact，越界置信度被 clamp
    assert verdicts[0].category == "fact"
    assert verdicts[0].confidence == 1.0
    # 非法 action 退回 new
    assert verdicts[1].action == "new"


def test_workspace_scope_without_workspace_falls_back_to_user() -> None:
    """没有工作区时不能凭空造一个：降级为用户级，而不是丢弃这条。"""
    verdicts = parse_verdicts(
        _payload([_verdict(scope="workspace")]),
        CANDIDATES,
        default_scope="user",
        scope_id="",
    )
    assert verdicts[0].scope == "user"


def test_index_out_of_range_falls_back_to_content_match() -> None:
    verdicts = parse_verdicts(
        _payload([_verdict(index=99, content="不要用 npm")]),
        CANDIDATES,
        default_scope="user",
        scope_id="",
    )
    assert len(verdicts) == 1
    assert verdicts[0].message_id == 12


def test_unbindable_verdict_is_dropped() -> None:
    """绑不回原文的结论没有证据，也就不该被写进库。"""
    verdicts = parse_verdicts(
        _payload([_verdict(index=99, content="完全不相干的内容")]),
        CANDIDATES,
        default_scope="user",
        scope_id="",
    )
    assert verdicts == []


def test_contradicts_id_is_parsed() -> None:
    verdicts = parse_verdicts(
        _payload([_verdict(action=ACTION_CONTRADICTS, contradicts_id="3")]),
        CANDIDATES,
        default_scope="user",
        scope_id="",
    )
    assert verdicts[0].action == ACTION_CONTRADICTS
    assert verdicts[0].contradicts_id == 3


def test_duplicate_action_is_parsed() -> None:
    verdicts = parse_verdicts(
        _payload([_verdict(action=ACTION_DUPLICATE)]),
        CANDIDATES,
        default_scope="user",
        scope_id="",
    )
    assert verdicts[0].action == ACTION_DUPLICATE


# ---------------------------------------------------------------- judge() 调用层


class _Completions:
    def __init__(self, content: str, *, delay: float = 0.0) -> None:
        self.content = content
        self.delay = delay
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        if self.delay:
            await asyncio.sleep(self.delay)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=self.content))],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )


class _Client:
    def __init__(self, content: str, *, delay: float = 0.0) -> None:
        self.completions = _Completions(content, delay=delay)
        self.chat = SimpleNamespace(completions=self.completions)


def test_judge_returns_tokens() -> None:
    client = _Client(_payload([_verdict()]))

    async def go():
        return await judge(
            client,
            model="m",
            candidates=CANDIDATES,
            digest=DIGEST,
            default_scope="user",
            scope_id="",
        )

    outcome = asyncio.run(go())
    assert outcome.ok
    assert len(outcome.verdicts) == 1
    assert outcome.tokens is not None and outcome.tokens.total_tokens == 15


def test_judge_timeout_is_reported() -> None:
    client = _Client(_payload([_verdict()]), delay=0.2)

    async def go():
        return await judge(
            client,
            model="m",
            candidates=CANDIDATES,
            digest=DIGEST,
            default_scope="user",
            scope_id="",
            timeout=0.01,
        )

    outcome = asyncio.run(go())
    assert not outcome.ok
    assert "timeout" in outcome.error


def test_judge_unparsed_output_is_reported() -> None:
    client = _Client("我不知道该怎么回答")

    async def go():
        return await judge(
            client,
            model="m",
            candidates=CANDIDATES,
            digest=DIGEST,
            default_scope="user",
            scope_id="",
        )

    outcome = asyncio.run(go())
    assert not outcome.ok
    assert "unparsed" in outcome.error


def test_judge_without_candidates_skips_call() -> None:
    client = _Client(_payload([]))

    async def go():
        return await judge(
            client,
            model="m",
            candidates=[],
            digest=DIGEST,
            default_scope="user",
            scope_id="",
        )

    outcome = asyncio.run(go())
    assert outcome.ok and outcome.verdicts == []
    assert client.completions.calls == []
