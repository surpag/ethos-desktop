"""记忆模块的类型定义：常量、异常、证据输入，以及 HTTP 契约（camelCase 对齐前端）。

常量放在这里而不是散落在 store/http 两处：状态与分类的合法性必须只有一份，
否则 API 白名单与写入路径会慢慢分叉——那时「库里出现一个 API 不认识的
category」就变成一件只能在线上发现的事。
"""

from __future__ import annotations

from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

# ===== 作用域 =====
# 只有两级：user（跨工作区的个人偏好）/ workspace（项目约定）。
# 会话级不在记忆层——会话私有的东西不该活过会话，那是 run_checkpoints / 摘要的职责。

SCOPE_USER = "user"
SCOPE_WORKSPACE = "workspace"
ALLOWED_SCOPES = (SCOPE_USER, SCOPE_WORKSPACE)

# ===== 分类 =====
# 分类只服务于「召回排序 + 界面分组」，不参与任何判定。刻意保持少而稳定。

CATEGORY_FACT = "fact"
CATEGORY_PREFERENCE = "preference"
CATEGORY_DECISION = "decision"
CATEGORY_CONVENTION = "convention"
CATEGORY_TASK_STATE = "task_state"
ALLOWED_CATEGORIES = (
    CATEGORY_FACT,
    CATEGORY_PREFERENCE,
    CATEGORY_DECISION,
    CATEGORY_CONVENTION,
    CATEGORY_TASK_STATE,
)

# ===== 状态 =====
# active 参与注入；superseded / revoked / archived 都退出部分唯一索引，因此
# 「撤销之后重新加回同内容」是合法的。
#
# archived 与 revoked 的区别是语义而非实现：revoked = 「这条记错了，作废」，
# archived = 「这条曾经有效，只是现在不注入」（阶段 4 的整理功能会用到）。
#
# candidate（阶段 2）：Judge 判为「可能值得记，但没把握」的行。**不注入**，
# 只在管理界面出现，等用户确认（→ active）或拒绝（→ revoked）。
# 它有自己的部分唯一索引，否则同一句偏好被重复抽取会堆出一排相同的待确认卡片。

STATUS_ACTIVE = "active"
STATUS_CANDIDATE = "candidate"
STATUS_SUPERSEDED = "superseded"
STATUS_REVOKED = "revoked"
STATUS_ARCHIVED = "archived"
ALLOWED_STATUS = (
    STATUS_ACTIVE,
    STATUS_CANDIDATE,
    STATUS_SUPERSEDED,
    STATUS_REVOKED,
    STATUS_ARCHIVED,
)
# 查询用的伪状态：不过滤
STATUS_ALL = "all"

# ===== 来源 =====
# 保留来源是为了让「这条记忆凭什么在这里」可回答。legacy_auto 的置信度固定 0.5：
# 它是模型在旧链路里自动总结的，没有用户确认过。

SOURCE_USER_EXPLICIT = "user_explicit"
SOURCE_MANUAL = "manual"
SOURCE_LEGACY_AUTO = "legacy_auto"
SOURCE_AGENT_INFERRED = "agent_inferred"
ALLOWED_SOURCES = (
    SOURCE_USER_EXPLICIT,
    SOURCE_MANUAL,
    SOURCE_LEGACY_AUTO,
    SOURCE_AGENT_INFERRED,
)

# ===== 长度与数量上限 =====
# content 是「一句话」，不是段落：超过 200 字的多半是一段指令原文，
# 那属于工作区指令（project_memories.kind='user'）的地盘。
MAX_CONTENT_CHARS = 200
MAX_QUOTE_CHARS = 500
MAX_EVIDENCE_PER_WRITE = 20


# ===== 异常 =====
# 刻意不继承 EDITHError：store 层不应该知道 HTTP 状态码。
# 映射由 `http.py` 一处完成，避免「同一个错误在不同路由给出不同状态码」。


class MemoryStoreError(Exception):
    """记忆层业务错误的基类。"""


class MemoryNotFound(MemoryStoreError):
    """记忆不存在，或不属于该 user（两种情况对外都是 404，不区分）。"""


class MemoryConflict(MemoryStoreError):
    """同作用域下已存在同内容的 active 记忆（409）。"""


class MemoryInvalid(MemoryStoreError):
    """入参不合法（422）：分类/作用域/长度。"""


@dataclass(frozen=True)
class EvidenceInput:
    """一条待写入的来源证据（尚未落库）。"""

    quote: str
    session_id: str | None = None
    request_id: str | None = None
    message_id: int | None = None


# ===== HTTP 契约 =====


class _CamelModel(BaseModel):
    """统一基类：请求/响应都用 camelCase 别名，同时允许按字段名构造。"""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class EvidenceRequest(_CamelModel):
    """POST /internal/memories 里可选附带的一条证据。"""

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid"
    )

    quote: str = Field(..., min_length=1, max_length=MAX_QUOTE_CHARS)
    session_id: str | None = None
    request_id: str | None = None
    message_id: int | None = None


class MemoryCreateRequest(_CamelModel):
    """POST /internal/memories 的请求体。"""

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid"
    )

    user_id: str = Field(..., min_length=1)
    scope: str = SCOPE_USER
    # scope='workspace' 时必填；scope='user' 时忽略传入值（一律存空串）
    scope_id: str = ""
    category: str = CATEGORY_FACT
    content: str = Field(..., min_length=1, max_length=MAX_CONTENT_CHARS)
    evidence: list[EvidenceRequest] = Field(default_factory=list)
    # 手工写入的来源默认 manual；agent 抽取链路（阶段 2）自己指定
    source: str = SOURCE_MANUAL
    priority: int = 100
    # 允许直接写 candidate：界面上的「先记下来，等我想想」用它。
    # 只接受 active / candidate —— superseded / revoked / archived 是流转结果，
    # 不能作为创建时的初始状态（那等于绕过状态机）。
    status: str = STATUS_ACTIVE
    #: 阶段 4：这条（待确认的）记忆确认后要取代哪条旧记忆。
    #: 只有 candidate 有意义；校验（同 user、同作用域、目标仍 active）在 store 里做。
    contradicts_id: int | None = None


class MemoryUpdateRequest(_CamelModel):
    """PATCH /internal/memories/{id} 的请求体（只改传了的字段）。"""

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid"
    )

    user_id: str = Field(..., min_length=1)
    content: str | None = Field(None, min_length=1, max_length=MAX_CONTENT_CHARS)
    category: str | None = None
    priority: int | None = None
    confidence: float | None = Field(None, ge=0.0, le=1.0)


class MemoryConfirmRequest(_CamelModel):
    """POST /internal/memories/{id}/confirm 的请求体：用户确认一条候选记忆。"""

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid"
    )

    user_id: str = Field(..., min_length=1)


class EvidenceResponse(_CamelModel):
    """单条证据。"""

    id: int
    quote: str
    session_id: str | None = None
    request_id: str | None = None
    message_id: int | None = None
    created_at: str


class MemoryItemResponse(_CamelModel):
    """列表项（不含证据，避免列表响应膨胀）。"""

    id: int
    scope: str
    scope_id: str
    category: str
    content: str
    status: str
    confidence: float
    source: str
    priority: int
    superseded_by: int | None = None
    #: 阶段 4：这条（待确认的）记忆拟取代哪条旧记忆。生效后没有意义，为 None。
    contradicts_id: int | None = None
    created_at: str
    updated_at: str


class MemorySupersedes(_CamelModel):
    """「确认后会取代谁」的最小快照。

    只带 id 与内容：前端要在确认按钮旁边说清后果，多查一次详情接口既慢又
    容易在并发下展示到另一版内容。
    """

    id: int
    content: str


class MemoryDetailResponse(MemoryItemResponse):
    """详情：列表项 + 全部证据 + 拟取代对象。"""

    evidence: list[EvidenceResponse] = Field(default_factory=list)
    supersedes: MemorySupersedes | None = None


class MemoryListResponse(_CamelModel):
    """GET /internal/memories 的响应。total 是过滤后的总数（不受 limit 影响）。"""

    memories: list[MemoryItemResponse]
    total: int


class MemoryCreateResponse(_CamelModel):
    """POST /internal/memories 的响应。

    `created=False` 表示幂等命中：同作用域下已有同内容的 active 记忆，
    返回的是已存在那条的 id，而不是新插入一行。
    """

    id: int
    status: str
    created: bool


class MemoryDeleteResponse(_CamelModel):
    """DELETE /internal/memories/{id}：软删除，行仍在。"""

    id: int
    status: str


class EvidenceListResponse(_CamelModel):
    evidence: list[EvidenceResponse]


class MemoryStatsResponse(_CamelModel):
    """GET /internal/memories/stats：管理界面与迁移校验共用的计数快照。"""

    by_status: dict[str, int] = Field(default_factory=dict)
    by_scope: dict[str, int] = Field(default_factory=dict)
    by_category: dict[str, int] = Field(default_factory=dict)
    legacy_auto: int = 0
