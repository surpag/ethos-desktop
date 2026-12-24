"""Memory Judge：把预筛出的候选交给模型，判断「值不值得长期记住」。

为什么规则层不够：规则只能识别形式，不能区分下面三句几乎一样的话——

    用户："我喜欢先看源码，再讨论设计。"   → 长期偏好，值得记
    用户："这次先看一下源码。"             → 一次性，不该记
    Agent："建议先看源码。"                → 不是用户的偏好

关键词完全相同，记忆价值完全不同。这层判断只能靠语义。

几条刻意的设计：

- **一次调用评一批**。逐条调用会把成本乘以候选数，而候选之间没有上下文依赖。
- **输出必须结构化，但解析必须宽容**。宽容的是格式（围栏、多余文字），
  不是内容：`confidence` 越界会被 clamp，`scope` 非法会退回默认值，
  但解析不出来的条目**直接丢弃**——宁可少存，也不要把模型编造的东西当事实。
- **Judge 的 `confidence` 不是客观概率**。它是模型对「这条内容是否可靠、是否稳定」
  的判断，只用于决定「自动生效还是等用户确认」，绝不能当证据用。证据是 `quote`。
- **模型不可用就整体失败**。不降级到「无 Judge 直接落库」——那等于把规则层的
  半成品当成用户事实写进长期记忆，比不记更糟。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field

from ..usage.types import Tokens
from .prescreen import Candidate
from .types import (
    ALLOWED_CATEGORIES,
    MAX_CONTENT_CHARS,
    SCOPE_USER,
    SCOPE_WORKSPACE,
)

logger = logging.getLogger(__name__)

ACTION_NEW = "new"
ACTION_DUPLICATE = "duplicate"
ACTION_CONTRADICTS = "contradicts"
_ACTIONS = (ACTION_NEW, ACTION_DUPLICATE, ACTION_CONTRADICTS)

_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)

_PROMPT = """你是记忆审阅器。下面是从用户对话中预筛出的候选句子，以及该用户/项目已有的记忆。\
判断哪些候选值得长期保留。

对每条候选给出一个对象，字段：
- index: 候选编号（整数，必须与输入一致）
- keep: 是否值得长期记住（true/false）
- content: 用作记忆的一句话（不超过 50 字，保留原意，不要扩写）
- category: fact | preference | decision | convention | task_state
- scope: user | workspace
- confidence: 0.0-1.0。用户明确表达、语义无歧义给高分；有猜测成分给低分
- action: new | duplicate | contradicts
- contradicts_id: 当 action=contradicts 时填已有记忆的 id，否则为 null
- reason: 一句话说明依据

规则：
1. 只保留用户明确表达的内容。Agent 的建议、通用常识、一次性指令一律 keep=false。
2. 与已有记忆表达同一件事 → action=duplicate。
3. 与已有记忆矛盾（新旧不能同时成立）→ action=contradicts，并填 contradicts_id。
4. 没有把握就给低 confidence，不要为了凑数提高它。
5. 当前默认作用域是 {default_scope}（scope_id={scope_id}）。\
只有内容明确属于这个项目时才用 workspace，否则用 user。

已有记忆（id | scope | content）：
{digest}

候选句子：
{candidates}

只输出 JSON 对象，形如 {{"memory": [ ... ]}}，不要输出任何其他文字。"""


@dataclass(frozen=True)
class Verdict:
    """Judge 对一条候选的结论。"""

    index: int
    content: str
    category: str
    scope: str
    confidence: float
    action: str
    contradicts_id: int | None
    reason: str
    # 关联回候选：quote 与 message_id 必须来自原文，不能由模型给
    quote: str
    message_id: int


@dataclass
class JudgeOutcome:
    verdicts: list[Verdict] = field(default_factory=list)
    tokens: Tokens | None = None
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error


def build_prompt(
    candidates: list[Candidate], digest: list[dict], *, default_scope: str, scope_id: str
) -> str:
    digest_text = (
        "\n".join(
            f"- [{row['id']}] {row['scope']} | {row['content']}" for row in digest
        )
        or "（暂无）"
    )
    candidate_text = "\n".join(
        f"[{index}] {item.quote}" for index, item in enumerate(candidates)
    )
    return _PROMPT.format(
        default_scope=default_scope,
        scope_id=scope_id or "（无工作区）",
        digest=digest_text,
        candidates=candidate_text,
    )


async def judge(
    client,
    *,
    model: str,
    candidates: list[Candidate],
    digest: list[dict],
    default_scope: str,
    scope_id: str,
    timeout: float = 20.0,
    max_tokens: int = 800,
) -> JudgeOutcome:
    """调用一次模型完成评估。任何失败都返回带 `error` 的结果，不抛异常。"""
    if not candidates:
        return JudgeOutcome()

    prompt = build_prompt(
        candidates, digest, default_scope=default_scope, scope_id=scope_id
    )

    raw = ""
    tokens: Tokens | None = None
    try:
        response = await asyncio.wait_for(
            client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=max_tokens,
                response_format={"type": "json_object"},
            ),
            timeout=timeout,
        )
        raw = response.choices[0].message.content or ""
        tokens = _tokens_from_usage(getattr(response, "usage", None))
    except TimeoutError:
        logger.warning("memory_judge_timeout candidates=%d", len(candidates))
        return JudgeOutcome(error="judge timeout")
    except Exception as exc:  # noqa: BLE001 - 不支持 response_format 的供应商走这里
        logger.info("memory_judge_retry_without_format error=%s", exc)
        try:
            response = await asyncio.wait_for(
                client.chat.completions.create(
                    model=model,
                    messages=[{"role": "user", "content": prompt}],
                    max_tokens=max_tokens,
                ),
                timeout=timeout,
            )
            raw = response.choices[0].message.content or ""
            tokens = _tokens_from_usage(getattr(response, "usage", None))
        except Exception as retry_exc:
            logger.warning("memory_judge_failed error=%s", retry_exc, exc_info=True)
            return JudgeOutcome(tokens=tokens, error=f"judge failed: {retry_exc}")

    verdicts = parse_verdicts(raw, candidates, default_scope=default_scope, scope_id=scope_id)
    if not verdicts and raw.strip():
        # 有回复但一条都没解出来：这几乎总是格式问题，必须显式留痕，
        # 否则表现成「Judge 说都不值得记」，从外部无法区分。
        logger.warning("memory_judge_unparsed raw_len=%d", len(raw))
        return JudgeOutcome(tokens=tokens, error="judge output unparsed")
    return JudgeOutcome(verdicts=verdicts, tokens=tokens)


def parse_verdicts(
    raw: str, candidates: list[Candidate], *, default_scope: str, scope_id: str
) -> list[Verdict]:
    """把模型输出解析成结论。单条非法只丢那一条。"""
    payload = _loads(raw)
    if payload is None:
        return []

    items = payload.get("memory") or payload.get("memories") or []
    if not isinstance(items, list):
        return []

    used: set[int] = set()
    verdicts: list[Verdict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("keep") is False:
            continue

        index = _as_int(item.get("index"))
        candidate = _resolve_candidate(index, item, candidates, used)
        if candidate is None:
            continue
        position = candidates.index(candidate)
        used.add(position)

        content = str(item.get("content") or "").strip() or candidate.quote
        content = content[:MAX_CONTENT_CHARS]
        if not content:
            continue

        category = str(item.get("category") or "fact")
        if category not in ALLOWED_CATEGORIES:
            category = "fact"

        scope = str(item.get("scope") or default_scope)
        if scope not in (SCOPE_USER, SCOPE_WORKSPACE):
            scope = default_scope
        # 没有工作区时不能凭空造一个：降级为用户级，而不是丢这条。
        if scope == SCOPE_WORKSPACE and not scope_id:
            scope = SCOPE_USER

        action = str(item.get("action") or ACTION_NEW)
        if action not in _ACTIONS:
            action = ACTION_NEW

        verdicts.append(
            Verdict(
                index=position,
                content=content,
                category=category,
                scope=scope,
                confidence=_clamp(item.get("confidence")),
                action=action,
                contradicts_id=_as_int(item.get("contradicts_id")),
                reason=str(item.get("reason") or "")[:200],
                quote=candidate.quote,
                message_id=candidate.message_id,
            )
        )
    return verdicts


def _resolve_candidate(
    index: int | None, item: dict, candidates: list[Candidate], used: set[int]
) -> Candidate | None:
    """把一条结论绑回候选。

    优先用 `index`；缺失时退化为「content 与候选原文逐字相同」。两者都不成立就丢弃——
    一条绑不上原文的记忆没有证据，也就不该被写进库。
    """
    if index is not None and 0 <= index < len(candidates) and index not in used:
        return candidates[index]
    content = str(item.get("content") or "").strip()
    if content:
        for position, candidate in enumerate(candidates):
            if position not in used and candidate.quote == content:
                return candidate
    return None


def _loads(raw: str) -> dict | None:
    """宽容地取 JSON 对象：去围栏 → 直接解析 → 截取首尾括号再解析。"""
    if not raw:
        return None
    text = _FENCE.sub("", raw).strip()

    for attempt in (text, _slice_object(text)):
        if not attempt:
            continue
        try:
            data = json.loads(attempt)
        except json.JSONDecodeError:
            continue
        if isinstance(data, list):
            return {"memory": data}
        if isinstance(data, dict):
            return data
    return None


def _slice_object(text: str) -> str:
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        return text[start : end + 1]
    return ""


def _as_int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _clamp(value) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.5
    return min(1.0, max(0.0, number))


def _tokens_from_usage(usage) -> Tokens | None:
    """从供应商响应取用量。没上报就返回 None——不掺估算进账本。"""
    if usage is None:
        return None
    prompt = int(getattr(usage, "prompt_tokens", 0) or 0)
    completion = int(getattr(usage, "completion_tokens", 0) or 0)
    total = int(getattr(usage, "total_tokens", 0) or 0) or (prompt + completion)
    if not total:
        return None
    return Tokens(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=total,
    )
