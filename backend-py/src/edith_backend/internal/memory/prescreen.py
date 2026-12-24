"""规则预筛：从对话窗口里捞出「值得交给 Judge 看一眼」的候选句子。

职责边界必须守住：**这一层只做形式判断，不做语义判断**。

它回答的是「这句话有没有可能是一条记忆」，不是「这句话该不该记住」。
把语义判断塞进来（比如加一堆「看起来像偏好」的正则）的后果是：
半年后没人敢改这些规则，而它们每次误判都在悄悄改变记忆库的内容。

几条刻意的取舍：

- **只从 `user` 消息里抽候选**。Agent 的建议（"建议先看源码"）不是用户偏好，
  而区分「用户认同了 Agent 的建议」需要读后续对话——那是 Judge 的活。
  这条规则砍掉了绝大部分误记，代价是「用户只回一个『好』」的确认会漏掉。
  漏掉可以从下一轮重申里补，误记则会一直生效。
- **原文不改写**。候选的 `quote` 就是证据原文，与 `constraint_store` 同一个原则：
  改写即失效，而且改过之后没人能核对「当时到底说了什么」。
- **宁少勿多**。这里多留一条，Judge 就多一次成本、多一次误判机会。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# 与 `session/constraint_store.py` 的 `_SPLIT_RE` 几乎相同，唯一的差别是**不切问号**：
# 「这个项目怎么部署的？」如果被切成「这个项目怎么部署的」，问句判据就失效了，
# 而这条判据正是用来挡掉「看起来像事实的提问」。宁可让「A 吗？B 吗？」连成一句，
# 也不要把问句放进去。
# 刻意复制而不是 import 私有常量：那是约束抽取的实现细节，两边将来可能分开演化。
_SENTENCE_SPLIT = re.compile(r"[。！\n;；]+")

MIN_CHARS = 6
MAX_CHARS = 200

# 寒暄：整句就是这些词（允许尾随标点）。不构成任何事实。
_GREETING = re.compile(
    r"^(你好|您好|在吗|在不在|谢谢|多谢|感谢|好的|好|嗯+|哦+|ok|OK|收到|明白|知道了)"
    r"[\s!！。.,，?？~～]*$"
)

# 一次性限定：与约束层的判据同源。有持久副词时不算一次性。
_ONE_OFF = ("这次", "本次", "这一轮", "本轮", "今天", "暂时", "接下来")
_PERSISTENT = (
    "以后",
    "每次",
    "一律",
    "始终",
    "总是",
    "永远",
    "记住",
    "今后",
    "后续",
    "一直",
)

# 记忆价值信号：出现任意一个，这句话才可能值得长期保存。
# 「项目」「这个仓库」这种名词很泛（"这个项目怎么部署的？"），所以它们只用来
# 判断「有没有信息量」，不用来豁免问句——豁免只认下面的祈使/持久词。
_MEMORY_MARKERS = (
    "必须",
    "不要",
    "禁止",
    "不准",
    "不能",
    "记住",
    "记得",
    "以后",
    "习惯",
    "偏好",
    "喜欢",
    "倾向",
    "统一用",
    "一律",
    "始终",
    "项目",
    "这个仓库",
)

# 问句豁免：带明确要求或长期限定的问句仍是约束（"这个项目必须用 uv 吗？"）。
_IMPERATIVE_MARKERS = ("必须", "不要", "禁止", "不准", "记住", "以后", "一律", "始终")


@dataclass(frozen=True)
class Candidate:
    """一条待 Judge 评估的候选（原文，未改写）。"""

    content: str
    quote: str
    message_id: int


def prescreen(messages: list[dict]) -> list[Candidate]:
    """从消息窗口里筛出候选句子。

    `messages` 是 `SessionStore.get_messages` 的返回（含 `id` / `role` / `content`）。
    只读 `user` 消息——理由见模块头。
    """
    found: list[Candidate] = []
    seen: set[str] = set()

    for message in messages:
        if message.get("role") != "user":
            continue
        message_id = message.get("id")
        if not isinstance(message_id, int):
            continue
        content = str(message.get("content") or "")
        if not content:
            continue

        for raw in _SENTENCE_SPLIT.split(content):
            sentence = raw.strip()
            if not _keep(sentence):
                continue
            key = sentence.lower()
            if key in seen:  # 同一窗口里重复出现只留一条
                continue
            seen.add(key)
            found.append(
                Candidate(content=sentence, quote=sentence, message_id=message_id)
            )
    return found


def _keep(sentence: str) -> bool:
    """一句话是否值得进入 Judge。所有判据都必须是纯形式的。"""
    if not (MIN_CHARS <= len(sentence) <= MAX_CHARS):
        return False
    if _GREETING.match(sentence):
        return False
    if _is_one_off(sentence):
        return False
    # 问句不是陈述。带明确要求（"不要用 Go 吗？"）的除外——那种仍然是约束。
    if sentence.rstrip().endswith(("？", "?")) and not _has_marker(
        sentence, _IMPERATIVE_MARKERS
    ):
        return False
    return _has_marker(sentence, _MEMORY_MARKERS)


def _has_marker(sentence: str, markers: tuple[str, ...]) -> bool:
    return any(marker in sentence for marker in markers)


def _is_one_off(sentence: str) -> bool:
    """一次性指令不进候选。有持久副词时一律视为持久（"以后每次…"）。"""
    if any(marker in sentence for marker in _PERSISTENT):
        return False
    if any(marker in sentence for marker in _ONE_OFF):
        return True
    # "先" 单字太容易误伤（"先读文件再改"），只在句首出现时才算限定词
    return sentence.startswith("先")
