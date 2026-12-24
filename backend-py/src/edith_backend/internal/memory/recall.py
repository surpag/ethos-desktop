"""记忆召回与注入渲染（阶段 3）。

这一段回答的是「这次 run 该把哪些记忆放进 system prompt」，与抽取（阶段 2）
方向相反，但两条设计原则完全一致：

- **不静默丢弃**。预算不够就截断，截断的条数必须回到调用方（trace + 提示语），
  否则「我明明记过，它却不遵守」永远无法归因。
- **宁可少注入**。记忆是常驻文本，条数越多模型对每一条的注意力越薄。预算的
  意义是保护注意力，不是省钱。

三条刻意的取舍：

1. **user 级全量、workspace 级检索**。用户级记忆是跨项目的个人偏好，数量少且
   「总是该生效」，按 id/时间检索反而会漏；项目级记忆随着项目变多会膨胀，必须
   按当前这句输入筛一遍，否则注入的就是一堆与本轮无关的约定。
2. **不命中就不注入，但保留一个有上限的兜底**。纯关键词命中会漏（「装依赖」
   与「包管理器用 pnpm」未必共享字面），所以零命中时按 priority 取 top-K 兜底，
   并把这个事实写进 trace（`fallback=True`）。兜底可见，才能反过来调关键词。
3. **不引入向量检索**。embedding 需要额外一次网络调用与一个索引存储，收益在
   记忆条数到几百以上才明显。此处只预留 `Recaller` 这个接缝，默认实现是纯 SQL +
   字面打分，将来换实现不必改 `agentrun`。

与 `constraint_store` 的分工：约束是「不许做什么」，位置更靠前、措辞更强硬；
记忆是「应该知道什么」，段落标题刻意用陈述语气，避免模型把背景当成硬指令。
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from typing import Protocol

from .store import MemoryStore
from .types import CATEGORY_CONVENTION, CATEGORY_DECISION, STATUS_ACTIVE

logger = logging.getLogger(__name__)

# ── 预算 ────────────────────────────────────────────────────────────────
# 默认合计 2400 字符（中文约 1200-1600 token）。三段分开给预算，是因为它们的
# 膨胀方式不同：user 段靠用户自己攒、workspace 段靠项目变大、session 段靠
# 任务变长。一个总预算会让「项目记忆挤掉个人偏好」这种事故没有任何痕迹。
_DEFAULT_BUDGET_USER = 400
_DEFAULT_BUDGET_WORKSPACE = 1200
_DEFAULT_BUDGET_SESSION = 800

# 零命中时的兜底条数。0 = 关掉兜底（宁可什么都不注入）。
_DEFAULT_FALLBACK = 3

# 单条记忆渲染时的正文上限。content 本身最多 200 字，这里再压一次是因为
# 一条 200 字的记忆会吃掉 workspace 段六分之一的预算。
_MAX_LINE_CHARS = 120

# ── 记忆模式（用户设置，阶段 5）────────────────────────────────────────
# auto   ：对话结束后自动抽取 + 每轮自动注入（默认，等于阶段 2/3 的行为）
# manual ：不自动抽取，但手动新增/确认的记忆照常注入
# off    ：既不抽取也不注入（数据全部保留，随时可以打开）
MODE_AUTO = "auto"
MODE_MANUAL = "manual"
MODE_OFF = "off"
ALLOWED_MODES = (MODE_AUTO, MODE_MANUAL, MODE_OFF)
DEFAULT_MODE = MODE_AUTO

# 用户只填一个「总预算」，内部按 1:3:2 拆成三段。
# 这个比例来自各段的膨胀方式：个人偏好最少、项目约定最多、会话进展居中。
# 拆成三个输入框等于把「该给谁多少」这个判断题推给用户，而他并不知道
# 模型一次对话里能吸收多少字符。
_BUDGET_SPLIT = (1, 3, 2)
_MIN_SEGMENT_CHARS = 80

# 用户可填的总预算范围。下限 600 是为了让三段都还剩得下至少一条完整记忆
# （80 字的下限在 600/6=100 时刚好够用）；上限 6000 不是一个技术限制，
# 而是「再多模型也不会逐条遵守」的经验边界——注入越多，每条被忽略的概率越高。
BUDGET_MIN_CHARS = 600
BUDGET_MAX_CHARS = 6000

_SECTION_TITLE = "【长期记忆】"
_SCOPE_USER_TITLE = "关于你（跨项目）："
_SCOPE_WORKSPACE_TITLE = "关于当前项目："
_SESSION_TITLE = "【当前进展】"


def memory_injection_enabled() -> bool:
    """注入总开关。与 `extraction_enabled` 同风格：一处判断，避免语义漂移。

    关掉它不会删任何数据，只是不再往 prompt 里放——这是排查「注入是不是把
    模型带偏了」时唯一干净的对照实验。
    """
    return os.environ.get("EDITH_MEMORY_INJECT_ENABLED", "1") not in (
        "0",
        "false",
        "False",
    )


def _budget(env_name: str, default: int) -> int:
    try:
        value = int(os.environ.get(env_name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


def recall_budgets() -> tuple[int, int, int]:
    """(user, workspace, session) 三段预算，均可单独覆盖。"""
    return (
        _budget("EDITH_MEMORY_BUDGET_USER", _DEFAULT_BUDGET_USER),
        _budget("EDITH_MEMORY_BUDGET_WORKSPACE", _DEFAULT_BUDGET_WORKSPACE),
        _budget("EDITH_MEMORY_BUDGET_SESSION", _DEFAULT_BUDGET_SESSION),
    )


def _fallback_limit() -> int:
    try:
        return max(0, int(os.environ.get("EDITH_MEMORY_RECALL_FALLBACK", "")))
    except ValueError:
        return _DEFAULT_FALLBACK


# ── 关键词 ──────────────────────────────────────────────────────────────
# 没有分词器，就用「英文词 + 中文二元组」。二元组必然带来噪声（"以后"、"都用"
# 这种 gram 会误命中），但打分只用于**相对排序**，噪声只影响顺序、不影响是否
# 注入某条无关记忆——真正挡住无关记忆的是「命中数为 0 就不进」。
_ASCII_TOKEN = re.compile(r"[a-zA-Z][a-zA-Z0-9_.+#-]*|\d{2,}")
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")

# 停用二元组：几乎出现在任何一句话里，命中了也不代表相关。
_STOP_GRAMS = frozenset(
    {
        "以后",
        "现在",
        "这个",
        "那个",
        "我们",
        "你们",
        "他们",
        "什么",
        "怎么",
        "可以",
        "需要",
        "一个",
        "一下",
        "还是",
        "就是",
        "因为",
        "所以",
        "但是",
        "如果",
        "时候",
        "这样",
        "那样",
    }
)
_STOP_WORDS = frozenset(
    {"the", "and", "for", "with", "use", "using", "please", "this", "that"}
)

# 关键词上限：一条长消息（尤其粘贴的日志）能产出上千个 gram，每个都去 LIKE
# 一遍没有意义——命中率在 24 个之后基本不再变化。
_MAX_KEYWORDS = 24


def extract_keywords(text: str) -> list[str]:
    """从当前用户输入里取检索词。保留原序，去重后截断。"""
    if not text:
        return []
    keywords: list[str] = []
    seen: set[str] = set()

    def push(token: str) -> None:
        key = token.lower()
        if not key or key in seen:
            return
        seen.add(key)
        keywords.append(key)

    for raw in _ASCII_TOKEN.findall(text):
        token = raw.strip("._-").lower()
        if len(token) >= 2 and token not in _STOP_WORDS:
            push(token)

    for run in _CJK_RUN.findall(text):
        if len(run) < 2:
            continue
        for index in range(len(run) - 1):
            gram = run[index : index + 2]
            if gram not in _STOP_GRAMS:
                push(gram)

    return keywords[:_MAX_KEYWORDS]


def score_memory(content: str, keywords: list[str]) -> int:
    """一条记忆命中了几个检索词。0 表示与本轮输入没有字面交集。"""
    if not content or not keywords:
        return 0
    lowered = content.lower()
    return sum(1 for keyword in keywords if keyword in lowered)


# ── 结果 ────────────────────────────────────────────────────────────────


@dataclass
class RecallResult:
    """一次召回的产物。

    `text` 直接追加到 system prompt（可能为空串）；其余字段供 trace 与日志使用。
    `omitted` 只统计「本可以注入但因为预算没进来」的条数，不含被检索过滤掉的
    ——后者不是省略，是无关。
    """

    text: str = ""
    injected: int = 0
    omitted: int = 0
    by_scope: dict[str, int] = field(default_factory=dict)
    by_category: dict[str, int] = field(default_factory=dict)
    #: 项目级零命中，走了 priority 兜底。这个标记存在的唯一目的是让它可被观测。
    fallback: bool = False


class MemoryRecallSource(Protocol):
    """`agentrun` 只需要这一个方法（与 `WorkspaceRecordSource` 同一种窄接口）。"""

    async def recall(
        self,
        user_id: str,
        *,
        session_id: str = "",
        workspace_id: str = "",
        query: str = "",
        budget_chars: int | None = None,
    ) -> RecallResult: ...


# ── 实现 ────────────────────────────────────────────────────────────────


class MemoryRecaller:
    """默认的召回实现：纯 SQL + 字面打分，不调模型、不发网络请求。"""

    def __init__(
        self,
        store: MemoryStore,
        *,
        summaries=None,
        plans=None,
        user_budget: int | None = None,
        workspace_budget: int | None = None,
        session_budget: int | None = None,
        fallback_limit: int | None = None,
    ) -> None:
        self._store = store
        # 两个可选的会话侧数据源（`SessionStore.get_summary` / `RunPlanStore.latest`）。
        # 用可选参数而不是硬依赖：没有它们时只是少一段「当前进展」，召回本身不降级。
        self._summaries = summaries
        self._plans = plans
        defaults = recall_budgets()
        self._user_budget = user_budget or defaults[0]
        self._workspace_budget = workspace_budget or defaults[1]
        self._session_budget = session_budget or defaults[2]
        self._fallback_limit = (
            _fallback_limit() if fallback_limit is None else max(0, fallback_limit)
        )

    async def recall(
        self,
        user_id: str,
        *,
        session_id: str = "",
        workspace_id: str = "",
        query: str = "",
        budget_chars: int | None = None,
    ) -> RecallResult:
        keywords = extract_keywords(query)
        user_budget, workspace_budget, session_budget = self._budgets(budget_chars)

        user_rows = await self._store.list(
            user_id, scope="user", status=STATUS_ACTIVE, limit=200
        )
        workspace_rows = (
            await self._store.list(
                user_id,
                scope="workspace",
                scope_id=workspace_id,
                status=STATUS_ACTIVE,
                limit=200,
            )
            if workspace_id
            else []
        )

        # user 段不检索（数量少且总是该生效），workspace 段必须先过关键词。
        picked_workspace, fallback = _pick_workspace(workspace_rows, keywords, self._fallback_limit)
        user_rows = _sort_by_priority(user_rows)

        user_lines, user_injected, user_omitted = _render_rows(user_rows, user_budget)
        workspace_lines, workspace_injected, workspace_omitted = _render_rows(
            picked_workspace, workspace_budget
        )
        session_lines, session_injected, session_omitted = await self._render_session(
            user_id, session_id, budget=session_budget
        )

        blocks: list[str] = []
        if user_lines or workspace_lines:
            body: list[str] = []
            if user_lines:
                body.append(_SCOPE_USER_TITLE)
                body.extend(user_lines)
            if workspace_lines:
                body.append(_SCOPE_WORKSPACE_TITLE)
                body.extend(workspace_lines)
            omitted = user_omitted + workspace_omitted
            if omitted:
                body.append(f"（另有 {omitted} 条记忆因长度限制未展示，需要时可追问用户）")
            blocks.append(_SECTION_TITLE + "\n" + "\n".join(body))
        if session_lines:
            blocks.append(_SESSION_TITLE + "\n" + "\n".join(session_lines))
            omitted_session = session_omitted
            if omitted_session:
                blocks.append(f"（另有 {omitted_session} 条进展未展示）")

        injected_rows = user_rows[:user_injected] + picked_workspace[:workspace_injected]
        result = RecallResult(
            text="\n\n".join(blocks),
            injected=len(injected_rows),
            omitted=user_omitted + workspace_omitted + session_omitted,
            by_scope=_count_by(injected_rows, "scope"),
            by_category=_count_by(injected_rows, "category"),
            fallback=fallback,
        )
        if result.omitted:
            # 与约束层同理：截断必须留痕，否则「记了却没生效」无法归因。
            logger.warning(
                "memory_recall_truncated user=%s session=%s injected=%d omitted=%d",
                user_id,
                session_id,
                result.injected,
                result.omitted,
            )
        return result

    def _budgets(self, total: int | None) -> tuple[int, int, int]:
        """把用户填的「总预算」拆成三段；没填就用环境变量/默认的三段值。"""
        if not total or total <= 0:
            return self._user_budget, self._workspace_budget, self._session_budget
        weight = sum(_BUDGET_SPLIT)
        return tuple(  # type: ignore[return-value]
            max(_MIN_SEGMENT_CHARS, int(total * part / weight)) for part in _BUDGET_SPLIT
        )

    async def _render_session(
        self, user_id: str, session_id: str, *, budget: int
    ) -> tuple[list[str], int, int]:
        """会话段：摘要 + 计划里没做完的项。

        只提供「上一轮停在哪」，不复制对话历史——历史由压缩流水线负责，
        这里再放一份会让同一件事在上下文里出现两次。
        """
        if not session_id:
            return [], 0, 0

        candidates: list[str] = []
        if self._summaries is not None:
            try:
                summary = await self._summaries.get_summary(user_id, session_id)
            except Exception:  # noqa: BLE001 - 摘要读失败不该让召回整体失败
                logger.warning("memory_recall_summary_failed session=%s", session_id, exc_info=True)
                summary = None
            text = str((summary or {}).get("summary") or "").strip()
            if text:
                candidates.append("摘要：" + _clip(text, budget // 2))

        if self._plans is not None:
            try:
                plan = await self._plans.latest(user_id, session_id)
            except Exception:  # noqa: BLE001 - 计划读失败同上
                logger.warning("memory_recall_plan_failed session=%s", session_id, exc_info=True)
                plan = None
            pending = _pending_titles((plan or {}).get("items") or [])
            if pending:
                candidates.append("未完成：" + "；".join(pending))

        lines: list[str] = []
        used = len(_SESSION_TITLE) + 2
        injected = 0
        for line in candidates:
            cost = len(line) + 1
            if used + cost > budget:
                break
            lines.append("- " + line)
            used += cost
            injected += 1
        return lines, injected, len(candidates) - injected


def _pick_workspace(
    rows: list[dict], keywords: list[str], fallback_limit: int
) -> tuple[list[dict], bool]:
    """项目级筛选：先按命中数排序，零命中时按 priority 兜底。

    命中数为 0 的行**不进注入**——那正是「无关记忆因 id 小、写入早而被优先
    注入」的老问题。兜底只在一个条件下发生：一条都不命中。此时宁可给几条
    高优先级背景，也不要让模型在一个有约定的项目里从零开始猜。
    """
    if not rows:
        return [], False
    scored = [(score_memory(row.get("content", ""), keywords), row) for row in rows]
    matched = [row for score, row in scored if score > 0]
    if matched:
        order = {id(row): score for score, row in scored}
        matched.sort(
            key=lambda row: (
                order.get(id(row), 0),
                int(row.get("priority") or 0),
                str(row.get("updated_at") or ""),
                int(row.get("id") or 0),
            ),
            reverse=True,
        )
        return matched, False
    if fallback_limit <= 0:
        return [], False
    return _sort_by_priority(rows)[:fallback_limit], True


def _sort_by_priority(rows: list[dict]) -> list[dict]:
    """同分时用更新时间兜底：刚确认的偏好比两年前的更可能是「现在的我」。"""
    return sorted(
        rows,
        key=lambda row: (
            int(row.get("priority") or 0),
            str(row.get("updated_at") or ""),
            int(row.get("id") or 0),
        ),
        reverse=True,
    )


def _render_rows(rows: list[dict], budget: int) -> tuple[list[str], int, int]:
    """渲染一段列表，超预算截断。返回 (行, 注入条数, 省略条数)。"""
    lines: list[str] = []
    used = 0
    injected = 0
    for row in rows:
        text = _clip(str(row.get("content") or ""), _MAX_LINE_CHARS)
        line = "- " + _decorate(row, text)
        cost = len(line) + 1
        if used + cost > budget:
            break
        lines.append(line)
        used += cost
        injected += 1
    return lines, injected, max(0, len(rows) - injected)


def _decorate(row: dict, text: str) -> str:
    """给决策/约定类记忆加一个极短的来源标记。

    只有这两类需要：它们是「当时定了，之后要照做」的东西，模型看到标记才会
    把它当结论而不是当闲聊；偏好与事实加了反而噪音。
    """
    category = str(row.get("category") or "")
    if category == CATEGORY_DECISION:
        return "（已定）" + text
    if category == CATEGORY_CONVENTION:
        return "（约定）" + text
    return text


def _pending_titles(items: list) -> list[str]:
    titles: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if str(item.get("status") or "") in ("done", "blocked"):
            continue
        title = str(item.get("title") or "").strip()
        if title:
            titles.append(_clip(title, 40))
    return titles[:5]


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: max(0, limit - 1)] + "…"


def _count_by(rows: list[dict], column: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        key = str(row.get(column) or "")
        counts[key] = counts.get(key, 0) + 1
    return counts
