"use client";

import { Check, Quote, Trash2, X } from "lucide-react";
import { useEffect, useState } from "react";

import { formatMemoryTime } from "@/lib/memory/format";
import {
  CATEGORY_LABEL,
  CATEGORY_ORDER,
  SOURCE_LABEL,
  STATUS_LABEL,
  type MemoryCategory,
  type MemoryDetail,
} from "@/lib/memory/type";

type MemoryDetailPanelProps = {
  memoryId: number;
  onClose: () => void;
  /** 任何改变后通知列表刷新（确认/编辑/撤销都会影响列表与计数） */
  onChanged: () => void;
};

// 徽标样式。globals.css 里没有通用的 chip 类，而这一屏要显示 4 个，
// 所以在这里定一次，避免每处各写一遍 Tailwind。
const CHIP = "inline-flex items-center rounded-full border border-border px-2 py-0.5 text-[11px]";

// 置信度用文字而不是数字条：0.83 与 0.87 的差别对用户没有意义，
// 但「自动提取、没把握」这件事必须一眼看出来。
function confidenceHint(confidence: number): { label: string; className: string } {
  if (confidence >= 0.9) return { label: "高", className: "text-success" };
  if (confidence >= 0.75) return { label: "中", className: "text-warning" };
  return { label: "低", className: "text-danger" };
}



export function MemoryDetailPanel({ memoryId, onClose, onChanged }: MemoryDetailPanelProps) {
  const [memory, setMemory] = useState<MemoryDetail | null>(null);
  const [draft, setDraft] = useState("");
  const [category, setCategory] = useState<MemoryCategory>("fact");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");

  useEffect(() => {
    let cancelled = false;
    async function load() {
      const response = await fetch(`/api/memories/${memoryId}`);
      if (cancelled) return;
      if (!response.ok) {
        setMessage("无法加载这条记忆。");
        return;
      }
      const body = await response.json() as MemoryDetail;
      if (cancelled) return;
      setMemory(body);
      setDraft(body.content);
      setCategory(body.category);
    }
    void load();
    return () => {
      cancelled = true;
    };
  }, [memoryId]);

  async function confirmCandidate() {
    setBusy(true);
    const response = await fetch(`/api/memories/${memoryId}/confirm`, { method: "POST" });
    setBusy(false);
    if (!response.ok) {
      setMessage("确认失败。");
      return;
    }
    const body = await response.json() as MemoryDetail;
    setMemory(body);
    setMessage("");
    onChanged();
  }

  async function saveEdits() {
    if (!memory) return;
    const content = draft.trim();
    if (!content) {
      setMessage("内容不能为空。");
      return;
    }
    if (content === memory.content && category === memory.category) {
      setMessage("");
      return;
    }
    setBusy(true);
    const response = await fetch(`/api/memories/${memoryId}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ content, category }),
    });
    setBusy(false);
    if (!response.ok) {
      // 409 表示改成了另一条已生效记忆的内容。这时不该吞掉错误——
      // 用户会以为存上了，实际列表里显示的还是旧文案。
      setMessage(response.status === 409 ? "已存在相同内容的生效记忆。" : "保存失败。");
      return;
    }
    setMemory(await response.json() as MemoryDetail);
    setMessage("");
    onChanged();
  }

  async function revoke() {
    if (!window.confirm("撤销这条记忆？它会立即停止生效，但记录与来源都保留。")) return;
    setBusy(true);
    const response = await fetch(`/api/memories/${memoryId}`, { method: "DELETE" });
    setBusy(false);
    if (!response.ok) {
      setMessage("撤销失败。");
      return;
    }
    setMemory(await response.json() as MemoryDetail);
    setMessage("");
    onChanged();
  }

  const hint = memory ? confidenceHint(memory.confidence) : null;
  const dirty = memory != null && (draft.trim() !== memory.content || category !== memory.category);

  return (
    <>
      <div
        aria-hidden
        className="fixed inset-0 z-30 bg-black/30"
        onClick={onClose}
      />
      <aside className="fixed inset-y-0 right-0 z-40 flex w-full max-w-[460px] flex-col border-l border-border bg-surface shadow-2xl">
        <header className="flex h-14 shrink-0 items-center gap-2 border-b border-border px-4">
          <p className="min-w-0 flex-1 truncate text-sm font-semibold text-ink">
            {memory ? `记忆 #${memory.id}` : "加载中…"}
          </p>
          <button
            aria-label="关闭"
            className="ui-icon-button"
            onClick={onClose}
            title="关闭"
            type="button"
          >
            <X className="size-4" />
          </button>
        </header>

        {!memory ? (
          <div className="flex flex-1 items-center justify-center text-sm text-faint">
            {message || "加载中…"}
          </div>
        ) : (
          <>
            <div className="min-h-0 flex-1 space-y-5 overflow-y-auto p-4">
              <div className="flex flex-wrap items-center gap-1.5">
                <span className={`${CHIP} ${memory.status === "candidate" ? "text-warning" : "text-muted"}`}>
                  {STATUS_LABEL[memory.status]}
                </span>
                <span className={`${CHIP} text-muted`}>{CATEGORY_LABEL[memory.category]}</span>
                <span className={`${CHIP} text-muted`}>
                  {memory.scope === "user" ? "所有项目" : "当前项目"}
                </span>
                {hint && (
                  <span className={`${CHIP} ${hint.className}`}>
                    置信度{hint.label} · {Math.round(memory.confidence * 100)}%
                  </span>
                )}
              </div>

              <label className="block">
                <span className="mb-1.5 block text-xs font-medium text-faint">内容</span>
                <textarea
                  className="ui-field min-h-24 w-full resize-y px-2.5 py-2 text-sm leading-6"
                  disabled={busy || memory.status !== "active" && memory.status !== "candidate"}
                  onChange={(event) => setDraft(event.target.value)}
                  value={draft}
                />
                <span className="mt-1 block text-[11px] text-faint">
                  {draft.trim().length} / 200 字
                </span>
              </label>

              <label className="block">
                <span className="mb-1.5 block text-xs font-medium text-faint">分类</span>
                <select
                  className="ui-field h-9 w-full px-2 text-sm"
                  disabled={busy || memory.status !== "active" && memory.status !== "candidate"}
                  onChange={(event) => setCategory(event.target.value as MemoryCategory)}
                  value={category}
                >
                  {CATEGORY_ORDER.map((item) => (
                    <option key={item} value={item}>
                      {CATEGORY_LABEL[item]}
                    </option>
                  ))}
                </select>
              </label>

              {/* 确认一条矛盾候选之前，必须让人看见「会顶掉哪条」。
                  只在点完之后才知道旧记忆没了，是这个流程最容易让人失去信任的地方。 */}
              {memory.status === "candidate" && memory.supersedes && (
                <div className="rounded-lg border border-warning/40 bg-warning-soft/40 px-3 py-2.5">
                  <p className="text-xs font-medium text-warning">确认后将取代</p>
                  <p className="mt-1 break-words text-xs leading-5 text-ink">
                    #{memory.supersedes.id}　{memory.supersedes.content}
                  </p>
                  <p className="mt-1 text-[11px] leading-4 text-faint">
                    旧的那条会标记为「已取代」并退出注入，记录与来源都保留，可在「全部」里查。
                  </p>
                </div>
              )}

              <dl className="grid grid-cols-2 gap-3 border-t border-border pt-4 text-xs">
                <div>
                  <dt className="text-faint">来源</dt>
                  <dd className="mt-0.5 text-ink">
                    {SOURCE_LABEL[memory.source] ?? memory.source}
                  </dd>
                </div>
                <div>
                  <dt className="text-faint">更新时间</dt>
                  <dd className="mt-0.5 text-ink">{formatMemoryTime(memory.updatedAt)}</dd>
                </div>
                {memory.supersededBy != null && (
                  <div>
                    <dt className="text-faint">被取代为</dt>
                    <dd className="mt-0.5 text-ink">#{memory.supersededBy}</dd>
                  </div>
                )}
              </dl>

              <section className="border-t border-border pt-4">
                <p className="mb-2 flex items-center gap-1.5 text-xs font-medium text-faint">
                  <Quote className="size-3.5" />
                  来源原文（{memory.evidence.length}）
                </p>
                {memory.evidence.length === 0 ? (
                  <p className="text-xs leading-5 text-faint">
                    这条没有来源记录。
                    {memory.source === "legacy_auto"
                      ? "它是从旧版自动记忆迁移过来的，当时就没有保存原文。"
                      : "手动添加的记忆可以不带原文。"}
                  </p>
                ) : (
                  <ul className="space-y-2">
                    {memory.evidence.map((item) => (
                      <li
                        className="rounded-lg border border-border bg-surface-subtle px-3 py-2"
                        key={item.id}
                      >
                        <p className="whitespace-pre-wrap break-words text-xs leading-5 text-ink">
                          {item.quote}
                        </p>
                        <p className="mt-1 text-[11px] text-faint">
                          {item.messageId != null ? `消息 #${item.messageId}` : "无消息关联"}
                          {item.sessionId ? ` · 会话 ${item.sessionId.slice(0, 8)}` : ""}
                        </p>
                      </li>
                    ))}
                  </ul>
                )}
              </section>

              {message && <p className="text-xs text-danger">{message}</p>}
            </div>

            <footer className="flex shrink-0 items-center gap-2 border-t border-border p-3">
              {memory.status === "candidate" && (
                <button
                  className="ui-button-primary h-9 flex-1 px-3 text-sm"
                  disabled={busy}
                  onClick={() => void confirmCandidate()}
                  type="button"
                >
                  <Check className="size-4" />确认生效
                </button>
              )}
              {(memory.status === "active" || memory.status === "candidate") && (
                <button
                  className="ui-button-secondary h-9 px-3 text-sm"
                  disabled={busy || !dirty}
                  onClick={() => void saveEdits()}
                  type="button"
                >
                  保存
                </button>
              )}
              {memory.status !== "revoked" && memory.status !== "superseded" && (
                <button
                  className="ui-button-danger h-9 px-3 text-sm"
                  disabled={busy}
                  onClick={() => void revoke()}
                  title="撤销后不再生效，但记录保留"
                  type="button"
                >
                  <Trash2 className="size-4" />
                </button>
              )}
            </footer>
          </>
        )}
      </aside>
    </>
  );
}
