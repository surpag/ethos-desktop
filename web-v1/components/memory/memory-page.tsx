"use client";

import { Check, Loader2, Plus, Search, X } from "lucide-react";
import { useCallback, useEffect, useState } from "react";

import { PageSidebar } from "@/components/page-sidebar";
import { formatRelative } from "@/lib/memory/format";
import {
  CATEGORY_LABEL,
  CATEGORY_ORDER,
  type MemoryCategory,
  type MemoryItem,
  type MemoryListResponse,
  type MemoryStats,
} from "@/lib/memory/type";

import { MemoryComposer } from "./memory-composer";
import { MemoryDetailPanel } from "./memory-detail";

type Tab = "candidate" | "active" | "all";

const CHIP = "inline-flex items-center rounded-full border border-border px-2 py-0.5 text-[11px]";

const EMPTY_STATS: MemoryStats = { byStatus: {}, byScope: {}, byCategory: {}, legacyAuto: 0 };

type QueryResult = { list: MemoryListResponse; stats: MemoryStats };

// 纯取数，不含任何 setState：effect 与事件回调共用它，保证两条路径的口径一致。
// 一次要两个接口（列表 + 计数），所以用 Promise.all——串行会让首屏多等一个来回。
async function queryMemories(
  tab: Tab,
  query: string,
  category: MemoryCategory | "",
): Promise<QueryResult> {
  const params = new URLSearchParams();
  params.set("status", tab === "all" ? "all" : tab);
  params.set("limit", "100");
  if (query) params.set("q", query);
  if (category) params.set("category", category);

  const [listResponse, statsResponse] = await Promise.all([
    fetch(`/api/memories?${params.toString()}`),
    fetch("/api/memories/stats"),
  ]);
  if (!listResponse.ok) throw new Error("memory list failed");
  const list = await listResponse.json() as MemoryListResponse;
  const stats = statsResponse.ok
    ? (await statsResponse.json() as MemoryStats)
    : EMPTY_STATS;
  return { list, stats };
}

// MemoryPage：长期记忆的管理界面。
//
// 默认停在「待确认」而不是「全部」——用户打开这一页通常是为了处理积压的候选，
// 而不是浏览。生效中的记忆由系统自己维护，只有出问题时才需要看。
export function MemoryPage() {
  const [tab, setTab] = useState<Tab>("candidate");
  const [category, setCategory] = useState<MemoryCategory | "">("");
  const [queryInput, setQueryInput] = useState("");
  const [query, setQuery] = useState("");
  const [memories, setMemories] = useState<MemoryItem[]>([]);
  const [total, setTotal] = useState(0);
  const [stats, setStats] = useState<MemoryStats>(EMPTY_STATS);
  const [loading, setLoading] = useState(true);
  const [message, setMessage] = useState("");
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [composerOpen, setComposerOpen] = useState(false);

  // 输入停顿 300ms 再查。逐字请求会让后端每次按键都扫一遍 LIKE，
  // 而用户真正想看的只是「输完之后的结果」。
  useEffect(() => {
    const timer = setTimeout(() => {
      setLoading(true);
      setQuery(queryInput.trim());
    }, 300);
    return () => clearTimeout(timer);
  }, [queryInput]);

  // 首屏与筛选变化：setState 全部发生在 await 之后，否则会触发
  // React 19 的 `set-state-in-effect`（同步 setState 导致级联渲染）。
  useEffect(() => {
    let cancelled = false;
    async function run() {
      try {
        const result = await queryMemories(tab, query, category);
        if (cancelled) return;
        setMemories(result.list.memories);
        setTotal(result.list.total);
        setStats(result.stats);
        setMessage("");
      } catch {
        if (!cancelled) setMessage("无法加载记忆。");
      } finally {
        if (!cancelled) setLoading(false);
      }
    }
    void run();
    return () => {
      cancelled = true;
    };
  }, [tab, query, category]);

  // 确认/忽略/编辑之后的局部刷新。这里可以直接 setState——
  // 它由事件触发，不在 effect 的同步路径里。
  const refresh = useCallback(async () => {
    try {
      const result = await queryMemories(tab, query, category);
      setMemories(result.list.memories);
      setTotal(result.list.total);
      setStats(result.stats);
      setMessage("");
    } catch {
      setMessage("无法加载记忆。");
    }
  }, [tab, query, category]);

  function switchTab(value: Tab) {
    if (tab === value) return;
    setLoading(true);
    setTab(value);
  }

  async function confirmOne(id: number) {
    const response = await fetch(`/api/memories/${id}/confirm`, { method: "POST" });
    if (!response.ok) {
      setMessage("确认失败。");
      return;
    }
    await refresh();
  }

  async function ignoreOne(id: number) {
    const response = await fetch(`/api/memories/${id}`, { method: "DELETE" });
    if (!response.ok) {
      setMessage("忽略失败。");
      return;
    }
    await refresh();
  }

  const pending = stats.byStatus.candidate ?? 0;
  const active = stats.byStatus.active ?? 0;
  const revoked = (stats.byStatus.revoked ?? 0) + (stats.byStatus.superseded ?? 0);

  const emptyHint =
    tab === "candidate"
      ? "没有待确认的记忆。系统会在对话结束后自动提取，不需要你手动整理。"
      : tab === "active"
        ? "还没有生效中的记忆。"
        : query || category
          ? "没有匹配的记忆。"
          : "还没有任何记忆。";

  return (
    <main className="flex h-screen overflow-hidden bg-canvas">
      <PageSidebar activePage="memory" />
      <section className="min-w-0 flex-1 overflow-y-auto p-6 md:p-8">
        <div className="mx-auto max-w-4xl">
          <header className="mb-6 flex items-start gap-4">
            <div className="min-w-0 flex-1">
              <p className="mb-2 text-xs font-medium tracking-[0.12em] text-accent">MEMORY</p>
              <h1 className="ui-page-title text-2xl">记忆</h1>
              <p className="ui-page-description">
                ETHOS 在对话中记住的偏好与约定。每条都能追到当时的原话。
              </p>
            </div>
            <button
              className="ui-button-primary h-9 shrink-0 px-3 text-sm"
              onClick={() => setComposerOpen(true)}
              type="button"
            >
              <Plus className="size-4" />新增
            </button>
          </header>

          <div className="mb-5 grid grid-cols-2 gap-3 sm:grid-cols-4">
            <SummaryCard
              active={tab === "candidate"}
              hint="等你看一眼"
              label="待确认"
              onClick={() => switchTab("candidate")}
              value={pending}
              warn={pending > 0}
            />
            <SummaryCard
              active={tab === "active"}
              label="生效中"
              onClick={() => switchTab("active")}
              value={active}
            />
            <SummaryCard
              active={false}
              label="已失效"
              onClick={() => switchTab("all")}
              value={revoked}
            />
            <SummaryCard
              active={false}
              hint="从旧版迁移"
              label="旧数据"
              onClick={() => switchTab("all")}
              value={stats.legacyAuto}
            />
          </div>

          <div className="mb-4 flex flex-wrap items-center gap-2">
            <div className="flex rounded-lg border border-border bg-surface p-0.5">
              {(
                [
                  ["candidate", `待确认${pending > 0 ? ` ${pending}` : ""}`],
                  ["active", "生效中"],
                  ["all", "全部"],
                ] as [Tab, string][]
              ).map(([value, label]) => (
                <button
                  className={`rounded-md px-3 py-1 text-xs font-medium transition-colors ${
                    tab === value
                      ? "bg-accent-soft text-accent"
                      : "text-muted hover:text-ink"
                  }`}
                  key={value}
                  onClick={() => switchTab(value)}
                  type="button"
                >
                  {label}
                </button>
              ))}
            </div>

            <div className="relative min-w-40 flex-1">
              <Search className="pointer-events-none absolute left-2.5 top-1/2 size-3.5 -translate-y-1/2 text-faint" />
              <input
                className="ui-field h-8 pl-8 pr-8 text-sm"
                onChange={(event) => setQueryInput(event.target.value)}
                placeholder="搜内容或原话"
                value={queryInput}
              />
              {queryInput && (
                <button
                  aria-label="清除搜索"
                  className="absolute right-1.5 top-1/2 flex size-6 -translate-y-1/2 items-center justify-center rounded text-faint hover:text-ink"
                  onClick={() => setQueryInput("")}
                  type="button"
                >
                  <X className="size-3.5" />
                </button>
              )}
            </div>

            <select
              className="ui-field h-8 w-28 px-2 text-xs"
              onChange={(event) => {
                setLoading(true);
                setCategory(event.target.value as MemoryCategory | "");
              }}
              value={category}
            >
              <option value="">全部分类</option>
              {CATEGORY_ORDER.map((item) => (
                <option key={item} value={item}>
                  {CATEGORY_LABEL[item]}
                </option>
              ))}
            </select>
          </div>

          {message && <p className="mb-3 text-xs text-danger">{message}</p>}

          {loading ? (
            <div className="flex items-center justify-center gap-2 py-16 text-sm text-faint">
              <Loader2 className="size-4 animate-spin" />加载中…
            </div>
          ) : memories.length === 0 ? (
            <div className="ui-surface px-6 py-16 text-center">
              <p className="text-sm text-muted">{emptyHint}</p>
            </div>
          ) : (
            <>
              <ul className="space-y-2">
                {memories.map((memory) => (
                  <li key={memory.id}>
                    <MemoryRow
                      memory={memory}
                      onConfirm={() => void confirmOne(memory.id)}
                      onIgnore={() => void ignoreOne(memory.id)}
                      onOpen={() => setSelectedId(memory.id)}
                    />
                  </li>
                ))}
              </ul>
              <p className="mt-3 text-center text-[11px] text-faint">
                显示 {memories.length} / {total} 条
              </p>
            </>
          )}
        </div>
      </section>

      {selectedId !== null && (
        <MemoryDetailPanel
          memoryId={selectedId}
          onChanged={() => void refresh()}
          onClose={() => setSelectedId(null)}
        />
      )}
      {composerOpen && (
        <MemoryComposer
          onClose={() => setComposerOpen(false)}
          onCreated={() => void refresh()}
        />
      )}
    </main>
  );
}

function SummaryCard({
  label,
  value,
  hint,
  active,
  warn = false,
  onClick,
}: {
  label: string;
  value: number;
  hint?: string;
  active: boolean;
  warn?: boolean;
  onClick: () => void;
}) {
  return (
    <button
      className={`ui-surface px-3 py-2.5 text-left transition-colors hover:bg-surface-subtle ${
        active ? "border-accent/40" : ""
      }`}
      onClick={onClick}
      type="button"
    >
      <p className="text-[11px] text-faint">{label}</p>
      <p className={`mt-0.5 text-xl font-semibold ${warn ? "text-warning" : "text-ink"}`}>
        {value}
      </p>
      {hint && <p className="mt-0.5 text-[11px] text-faint">{hint}</p>}
    </button>
  );
}

function MemoryRow({
  memory,
  onOpen,
  onConfirm,
  onIgnore,
}: {
  memory: MemoryItem;
  onOpen: () => void;
  onConfirm: () => void;
  onIgnore: () => void;
}) {
  const isCandidate = memory.status === "candidate";
  const dimmed = memory.status === "revoked" || memory.status === "superseded";

  return (
    <div
      className={`ui-surface px-4 py-3 transition-colors hover:bg-surface-subtle ${
        dimmed ? "opacity-60" : ""
      }`}
    >
      <div className="flex items-start gap-3">
        <button
          className="min-w-0 flex-1 text-left"
          onClick={onOpen}
          title="查看来源原文"
          type="button"
        >
          <p className="text-sm leading-6 text-ink">{memory.content}</p>
          <div className="mt-1.5 flex flex-wrap items-center gap-1.5 text-[11px] text-faint">
            <span className={CHIP}>{CATEGORY_LABEL[memory.category]}</span>
            <span>{memory.scope === "user" ? "所有项目" : "当前项目"}</span>
            <span>·</span>
            <span>{formatRelative(memory.updatedAt)}</span>
            {!isCandidate && memory.status !== "active" && (
              <>
                <span>·</span>
                <span>
                  {memory.status === "superseded"
                    ? "已被取代"
                    : memory.status === "revoked"
                      ? "已撤销"
                      : "已归档"}
                </span>
              </>
            )}
          </div>
        </button>

        {/* 待确认的行直接把两个动作放出来：进详情再点一次确认，
            是这类列表最常见的多余一步。 */}
        {isCandidate && (
          <div className="flex shrink-0 items-center gap-1">
            <button
              className="inline-flex h-7 items-center gap-1 rounded-md bg-accent px-2 text-xs font-medium text-accent-foreground transition-colors hover:bg-accent-hover"
              onClick={onConfirm}
              type="button"
            >
              <Check className="size-3.5" />确认
            </button>
            <button
              className="inline-flex h-7 items-center rounded-md border border-border px-2 text-xs text-muted transition-colors hover:text-ink"
              onClick={onIgnore}
              type="button"
            >
              忽略
            </button>
          </div>
        )}
      </div>
    </div>
  );
}
