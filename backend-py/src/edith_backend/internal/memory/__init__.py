"""记忆层：长期记忆的存储、迁移、管理接口、抽取与召回。

依赖方向：只依赖 `aiosqlite` 与 `workspace`（校验工作区归属）。
`agentrun` 只经 `MemoryRecallSource` 这一个窄接口依赖本模块（阶段 3），
不引用 `MemoryStore` 本身——避免执行层被记忆层的表结构绑住。
"""

from .extraction import (
    ExtractionJob,
    ExtractionScheduler,
    MemoryExtractor,
    extraction_enabled,
)
from .extractions import (
    STATUS_DONE as EXTRACTION_DONE,
)
from .extractions import (
    STATUS_FAILED as EXTRACTION_FAILED,
)
from .extractions import (
    STATUS_INTERRUPTED as EXTRACTION_INTERRUPTED,
)
from .extractions import (
    STATUS_SKIPPED as EXTRACTION_SKIPPED,
)
from .extractions import ExtractionLog
from .http import build_memory_router
from .migrate import (
    LEGACY_MIGRATION_KEY,
    migrate_legacy_auto,
    rollback_legacy_auto,
    verify_legacy_auto,
)
from .prescreen import Candidate, prescreen
from .recall import (
    ALLOWED_MODES,
    BUDGET_MAX_CHARS,
    BUDGET_MIN_CHARS,
    MODE_AUTO,
    MODE_MANUAL,
    MODE_OFF,
    MemoryRecaller,
    MemoryRecallSource,
    RecallResult,
    extract_keywords,
    memory_injection_enabled,
    recall_budgets,
    score_memory,
)
from .schema import create_schema
from .store import MemoryStore
from .types import (
    ALLOWED_CATEGORIES,
    ALLOWED_SCOPES,
    ALLOWED_STATUS,
    SCOPE_USER,
    SCOPE_WORKSPACE,
    STATUS_ACTIVE,
    STATUS_ARCHIVED,
    STATUS_CANDIDATE,
    STATUS_REVOKED,
    STATUS_SUPERSEDED,
    EvidenceInput,
    MemoryConflict,
    MemoryInvalid,
    MemoryNotFound,
)

__all__ = [
    "ALLOWED_CATEGORIES",
    "ALLOWED_SCOPES",
    "ALLOWED_STATUS",
    "EXTRACTION_DONE",
    "EXTRACTION_FAILED",
    "EXTRACTION_INTERRUPTED",
    "EXTRACTION_SKIPPED",
    "LEGACY_MIGRATION_KEY",
    "SCOPE_USER",
    "SCOPE_WORKSPACE",
    "STATUS_ACTIVE",
    "STATUS_ARCHIVED",
    "STATUS_CANDIDATE",
    "STATUS_REVOKED",
    "STATUS_SUPERSEDED",
    "Candidate",
    "EvidenceInput",
    "ExtractionJob",
    "ExtractionLog",
    "ExtractionScheduler",
    "MemoryConflict",
    "MemoryExtractor",
    "MemoryInvalid",
    "MemoryNotFound",
    "MemoryRecaller",
    "MemoryRecallSource",
    "MemoryStore",
    "RecallResult",
    "build_memory_router",
    "create_schema",
    "extract_keywords",
    "extraction_enabled",
    "memory_injection_enabled",
    "recall_budgets",
    "score_memory",
    "migrate_legacy_auto",
    "prescreen",
    "rollback_legacy_auto",
    "verify_legacy_auto",
]
