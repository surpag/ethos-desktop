// 记忆管理的类型定义。字段与后端 `internal/memory/types.py` 的响应模型一一对应
// （后端用 camelCase 别名序列化，这里不需要再做任何转换）。

export type MemoryScope = "user" | "workspace";

export type MemoryStatus =
  | "active"
  | "candidate"
  | "superseded"
  | "revoked"
  | "archived";

export type MemoryCategory =
  | "fact"
  | "preference"
  | "decision"
  | "convention"
  | "task_state";

export type MemoryEvidence = {
  id: number;
  quote: string;
  sessionId: string | null;
  requestId: string | null;
  messageId: number | null;
  createdAt: string;
};

export type MemoryItem = {
  id: number;
  scope: MemoryScope;
  /** user 级恒为空串；workspace 级为 workspaceId */
  scopeId: string;
  category: MemoryCategory;
  content: string;
  status: MemoryStatus;
  /** 0..1。自动提取时是 Judge 的判断，不是客观概率。 */
  confidence: number;
  source: string;
  priority: number;
  supersededBy: number | null;
  /** 待确认的记忆确认后要取代哪条旧记忆；非 candidate 时恒为 null。 */
  contradictsId: number | null;
  createdAt: string;
  updatedAt: string;
};

/** 确认候选时会被取代的那条记忆（后端只给 id 与内容）。 */
export type MemorySupersedes = {
  id: number;
  content: string;
};

export type MemoryDetail = MemoryItem & {
  evidence: MemoryEvidence[];
  /** 仅 candidate 有值：确认后哪条旧记忆会失效。 */
  supersedes: MemorySupersedes | null;
};

export type MemoryListResponse = {
  memories: MemoryItem[];
  total: number;
};

export type MemoryStats = {
  byStatus: Record<string, number>;
  byScope: Record<string, number>;
  byCategory: Record<string, number>;
  legacyAuto: number;
};

export type CreateMemoryRequest = {
  scope: MemoryScope;
  scopeId?: string;
  category?: MemoryCategory;
  content: string;
  status?: "active" | "candidate";
  evidence?: { quote: string; sessionId?: string; messageId?: number }[];
};

export type UpdateMemoryRequest = {
  content?: string;
  category?: MemoryCategory;
  priority?: number;
  confidence?: number;
};

export type MemoryCreateResponse = {
  id: number;
  status: MemoryStatus;
  created: boolean;
};

// 展示用的元数据。放在类型文件里而不是组件里，是因为侧边栏与详情都要用到，
// 两处各写一份必然漂移。
export const CATEGORY_LABEL: Record<MemoryCategory, string> = {
  fact: "事实",
  preference: "偏好",
  decision: "决策",
  convention: "约定",
  task_state: "进展",
};

export const CATEGORY_ORDER: MemoryCategory[] = [
  "preference",
  "convention",
  "decision",
  "fact",
  "task_state",
];

export const STATUS_LABEL: Record<MemoryStatus, string> = {
  active: "生效中",
  candidate: "待确认",
  superseded: "已取代",
  revoked: "已撤销",
  archived: "已归档",
};

export const SOURCE_LABEL: Record<string, string> = {
  user_explicit: "用户明说",
  manual: "手动添加",
  agent_inferred: "自动提取",
  legacy_auto: "旧数据迁移",
};
