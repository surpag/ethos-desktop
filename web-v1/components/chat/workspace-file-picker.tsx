"use client";

import { ChevronDown, ChevronRight, File, Folder, FolderOpen, HardDrive, LoaderCircle, Search, X } from "lucide-react";
import { useEffect, useMemo, useState } from "react";

import type { SandboxFileEntry, SandboxFilesResponse } from "@/lib/sandbox/type";

/** 从工作区目录树里选中的文件。`path` 是沙箱内虚拟路径（`workspace/{id}/…`）。 */
export type PickedWorkspaceFile = { path: string; name: string; size?: number };

type DirectoryState = {
  entries?: SandboxFileEntry[];
  loading?: boolean;
  error?: string;
};

type PickerProps = {
  open: boolean;
  sessionID: string;
  workspaceId: string | null;
  workspaceName?: string;
  onClose: () => void;
  onConfirm: (files: PickedWorkspaceFile[]) => void;
  /** 左栏「本机文件…」：交给调用方弹系统选择框，面板自己不认识 File。 */
  onBrowseLocal: () => void;
};

function errorMessage(error: unknown) {
  return error instanceof Error ? error.message : "无法读取工作区文件";
}

export function WorkspaceFilePicker({
  open,
  sessionID,
  workspaceId,
  workspaceName,
  onClose,
  onConfirm,
  onBrowseLocal,
}: PickerProps) {
  // 根就是当前会话的工作区挂载点。没有工作区时整块面板只能给空态：
  // 普通对话没有 `workspace/{id}` 这个目录，硬拼一个路径只会得到 404。
  const root = workspaceId ? `workspace/${workspaceId}` : "";
  const [directories, setDirectories] = useState<Record<string, DirectoryState>>({});
  const [expanded, setExpanded] = useState<Set<string>>(() => new Set());
  const [selected, setSelected] = useState<Map<string, SandboxFileEntry>>(() => new Map());
  const [filter, setFilter] = useState("");

  const keyword = filter.trim().toLowerCase();

  async function loadDirectory(path: string, force = false) {
    if (!force && (directories[path]?.loading || directories[path]?.entries)) return;
    setDirectories((current) => ({ ...current, [path]: { ...current[path], loading: true, error: undefined } }));
    try {
      const query = new URLSearchParams({ sessionId: sessionID, path });
      const response = await fetch(`/api/sandbox/files?${query}`);
      if (!response.ok) {
        const body = await response.json().catch(() => null) as { type?: string; message?: string } | null;
        // 未使用过工具的会话没有 Sandbox：空状态，不是错误。
        if (body?.type === "sandbox_not_found") {
          setDirectories((current) => ({ ...current, [path]: { entries: [] } }));
          return;
        }
        throw new Error(body?.message || "读取目录失败");
      }
      const value = await response.json() as SandboxFilesResponse;
      setDirectories((current) => ({ ...current, [path]: { entries: value.entries } }));
    } catch (error) {
      setDirectories((current) => ({ ...current, [path]: { error: errorMessage(error) } }));
    }
  }

  // 每次打开都是一次新的选择：不清掉的话，上一次残留的勾选会被当成本次附件，
  // 而用户根本没看见它们。
  useEffect(() => {
    if (!open) return;
    setDirectories({});
    setExpanded(new Set());
    setSelected(new Map());
    setFilter("");
    if (root) void loadDirectory(root, true);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, root, sessionID]);

  useEffect(() => {
    if (!open) return;
    function onKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") onClose();
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, onClose]);

  function toggleDirectory(entry: SandboxFileEntry) {
    // 副作用不能写在 setExpanded 的 updater 里：updater 可能被重复调用，
    // 请求就会跟着发两遍。
    const opening = !expanded.has(entry.path);
    setExpanded((current) => {
      const next = new Set(current);
      if (opening) next.add(entry.path);
      else next.delete(entry.path);
      return next;
    });
    if (opening) void loadDirectory(entry.path);
  }

  function toggleFile(entry: SandboxFileEntry) {
    setSelected((current) => {
      const next = new Map(current);
      if (next.has(entry.path)) next.delete(entry.path);
      else next.set(entry.path, entry);
      return next;
    });
  }

  function confirm() {
    if (selected.size === 0) return;
    onConfirm([...selected.values()].map((entry) => ({ path: entry.path, name: entry.name, size: entry.size })));
  }

  const chosen = useMemo(() => [...selected.values()], [selected]);

  function renderEntries(path: string, depth = 0): React.ReactNode {
    const state = directories[path];
    if (state?.loading) {
      return <p className="flex items-center gap-1.5 px-3 py-2 text-xs text-muted"><LoaderCircle className="size-3 animate-spin" />加载中</p>;
    }
    if (state?.error) {
      return <button className="mx-3 my-2 flex items-center gap-1 text-left text-xs text-danger hover:opacity-80" onClick={() => void loadDirectory(path, true)} type="button">{state.error}，重试</button>;
    }
    const entries = (state?.entries ?? []).filter((entry) => !keyword || entry.name.toLowerCase().includes(keyword));
    if (entries.length === 0) {
      return <p className="px-3 py-2 text-xs text-faint">{state?.entries?.length === 0 ? "空目录" : "无匹配项"}</p>;
    }
    return entries.map((entry) => {
      const isDirectory = entry.type === "directory";
      const isOpen = expanded.has(entry.path);
      const isSelected = selected.has(entry.path);
      return <div key={entry.path}>
        <div
          className={`mx-1 flex items-center gap-1 rounded-lg pr-1 transition-colors ${
            isSelected ? "bg-accent-soft text-ink" : "text-muted hover:bg-surface-subtle hover:text-ink"
          }`}
          style={{ paddingLeft: `${6 + depth * 14}px` }}
        >
          <button
            className="flex min-w-0 flex-1 items-center gap-1.5 py-1.5 text-left text-sm"
            onClick={() => (isDirectory ? toggleDirectory(entry) : toggleFile(entry))}
            onDoubleClick={() => {
              if (isDirectory) return;
              onConfirm([{ path: entry.path, name: entry.name, size: entry.size }]);
            }}
            title={entry.path}
            type="button"
          >
            {isDirectory
              ? (isOpen ? <ChevronDown className="size-4 shrink-0" /> : <ChevronRight className="size-4 shrink-0" />)
              : <span className="w-4 shrink-0" />}
            {isDirectory
              ? <Folder className="size-4 shrink-0 text-warning" />
              : <File className="size-4 shrink-0 text-faint" />}
            <span className="truncate">{entry.name}</span>
          </button>
          {!isDirectory && typeof entry.size === "number" && (
            <span className="shrink-0 pr-1 text-[11px] text-faint">{(entry.size / 1024).toFixed(0)} KB</span>
          )}
        </div>
        {isDirectory && isOpen && renderEntries(entry.path, depth + 1)}
      </div>;
    });
  }

  if (!open) return null;

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-ink/30 p-6 backdrop-blur-sm" onMouseDown={onClose}>
      <div
        className="flex h-[560px] w-full max-w-[760px] flex-col overflow-hidden rounded-2xl border border-border bg-surface shadow-[0_24px_64px_rgba(20,23,42,0.22)]"
        onMouseDown={(event) => event.stopPropagation()}
      >
        <header className="flex h-14 shrink-0 items-center justify-between border-b border-border px-5">
          <div className="flex items-center gap-2">
            <FolderOpen className="size-4 text-accent" />
            <p className="text-sm font-semibold text-ink">打开文件</p>
          </div>
          <button aria-label="关闭" className="ui-icon-button" onClick={onClose} type="button"><X className="size-4" /></button>
        </header>

        <div className="flex min-h-0 flex-1">
          <aside className="flex w-52 shrink-0 flex-col border-r border-border bg-surface p-2">
            <p className="px-2 py-1 text-[11px] font-medium uppercase tracking-wide text-faint">位置</p>
            <div className="flex items-center gap-2 rounded-lg bg-accent-soft px-2 py-1.5 text-sm text-ink">
              <FolderOpen className="size-4 shrink-0 text-accent" />
              <span className="truncate" title={workspaceId ?? undefined}>{workspaceName || workspaceId || "工作区"}</span>
            </div>
            <button
              className="mt-1 flex items-center gap-2 rounded-lg px-2 py-1.5 text-left text-sm text-muted hover:bg-surface-subtle hover:text-ink"
              onClick={onBrowseLocal}
              type="button"
            >
              <HardDrive className="size-4 shrink-0" />
              <span>本机文件…</span>
            </button>
            <div className="mt-auto px-2 pb-1 text-[11px] leading-5 text-faint">
              从工作区目录树中选择文件，选中的文件不会被复制。
            </div>
          </aside>

          <section className="flex min-w-0 flex-1 flex-col">
            <div className="shrink-0 border-b border-border p-3">
              <label className="flex items-center gap-2 rounded-lg border border-border bg-canvas px-2.5 py-1.5 focus-within:border-accent">
                <Search className="size-3.5 shrink-0 text-faint" />
                <input
                  className="w-full bg-transparent text-sm text-ink outline-none placeholder:text-faint"
                  onChange={(event) => setFilter(event.target.value)}
                  placeholder="筛选当前目录…"
                  value={filter}
                />
              </label>
            </div>
            <div className="min-h-0 flex-1 overflow-y-auto py-2">
              {!workspaceId && <div className="px-6 py-16 text-center text-sm text-muted">当前会话没有绑定工作区，无法从工作区选择文件。</div>}
              {workspaceId && !directories[root]?.loading && !directories[root]?.error && (directories[root]?.entries?.length ?? 0) === 0 && (
                <div className="px-6 py-16 text-center text-sm text-muted">这个工作区还没有文件。</div>
              )}
              {workspaceId && renderEntries(root)}
            </div>
          </section>
        </div>

        <footer className="flex h-14 shrink-0 items-center justify-between gap-3 border-t border-border px-5">
          <p className="min-w-0 truncate text-xs text-muted">
            {chosen.length === 0 ? "未选择文件" : `已选 ${chosen.length} 个：${chosen.map((entry) => entry.name).join("、")}`}
          </p>
          <div className="flex shrink-0 items-center gap-2">
            <button className="rounded-lg px-3 py-1.5 text-sm text-muted hover:bg-surface-subtle hover:text-ink" onClick={onClose} type="button">取消</button>
            <button
              className="rounded-lg bg-accent px-3 py-1.5 text-sm text-accent-foreground transition-colors hover:bg-accent-hover disabled:cursor-not-allowed disabled:bg-surface-subtle disabled:text-faint"
              disabled={selected.size === 0}
              onClick={confirm}
              type="button"
            >
              确定
            </button>
          </div>
        </footer>
      </div>
    </div>
  );
}
