"""规则预筛的测试。

这一层的价值全在「少留」：多放一条进 Judge，就多一次成本、多一次误判机会。
所以断言的重点是**该丢的都丢了**，而不是「能留下一些」。
"""

from __future__ import annotations

from edith_backend.internal.memory.prescreen import prescreen


def _user(content: str, message_id: int = 1) -> dict:
    return {"id": message_id, "role": "user", "content": content}


def test_greeting_is_dropped() -> None:
    assert prescreen([_user("你好")]) == []
    assert prescreen([_user("好的，谢谢！")]) == []


def test_one_off_instruction_is_dropped() -> None:
    """一次性限定不能进长期记忆——误收的代价是模型永远遵守一条早已失效的要求。"""
    assert prescreen([_user("这次先不要动 tests 目录")]) == []
    assert prescreen([_user("今天暂时用 CPU 跑就行")]) == []


def test_question_is_dropped() -> None:
    """问句不是陈述。"""
    assert prescreen([_user("这个项目怎么部署的？")]) == []


def test_agent_message_never_produces_candidate() -> None:
    """Agent 的建议不是用户偏好——这一条规则砍掉绝大部分误记。"""
    messages = [
        {"id": 1, "role": "assistant", "content": "建议以后都先看源码再改代码"},
    ]
    assert prescreen(messages) == []


def test_plain_chat_is_dropped() -> None:
    assert prescreen([_user("我们看看这个函数在做什么")]) == []
    assert prescreen([_user("ok")]) == []


def test_explicit_preference_is_kept_verbatim() -> None:
    """候选的 quote 必须是原文，不能改写——它就是将来核对「当时说了什么」的依据。"""
    sentence = "我以后都用 pnpm 管理依赖"
    candidates = prescreen([_user(sentence, message_id=7)])
    assert len(candidates) == 1
    assert candidates[0].quote == sentence
    assert candidates[0].content == sentence
    assert candidates[0].message_id == 7


def test_persistent_marker_overrides_one_off() -> None:
    """「以后每次…」虽然含「这次」类的词，但持久副词优先。"""
    candidates = prescreen([_user("以后每次提交前必须跑一遍 ruff")])
    assert [c.content for c in candidates] == ["以后每次提交前必须跑一遍 ruff"]


def test_sentences_are_split_and_deduped() -> None:
    content = "必须统一用 uv 管理依赖。必须统一用 uv 管理依赖。记住不要用 pip。"
    candidates = prescreen([_user(content)])
    assert [c.content for c in candidates] == [
        "必须统一用 uv 管理依赖",
        "记住不要用 pip",
    ]


def test_message_without_id_is_ignored() -> None:
    """没有 message_id 就没有证据，绑不上原文的候选不该进 Judge。"""
    assert prescreen([{"role": "user", "content": "我以后都用 pnpm"}]) == []
