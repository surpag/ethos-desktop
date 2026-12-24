"use client";

import { Check, ChevronDown, Folder, FolderPlus, LoaderCircle, Trash2 } from "lucide-react";
import { forwardRef, useEffect, useImperativeHandle, useRef, useState } from "react";

import { pickLocalDirectory } from "@/lib/browser/bridge";
import { uploadWorkspaceFiles, filterWorkspaceFiles, type WorkspaceUploadFile } from "@/lib/sandbox/files";

const STORAGE_KEY = "ethos.workspaceId";

type Workspace = {
  workspaceId: string;
  name: string;
  metadata?: {
    folderName?: string;
    fileCount?: number;
    /** 引用型工作区：被引用的宿主目录（不复制文件）。 */
    localRoot?: string;
  };
};

/** 取路径最后一段：Windows 上带 `\`，两种分隔符都要认。 */
function baseName(path: string): string {
  const text = path.replace(/[\\/]+$/, "");
  const index = Math.max(text.lastIndexOf("/"), text.lastIndexOf("\\"));
  return index >= 0 ? text.slice(index + 1) || text : text;
}

type Props = {
  workspaceId: string | null;
  onSelect: (workspaceId: string | null) => void;
  onWorkspacesChanged?: () => void; // 创建/删除工作区后通知上层刷新侧边栏列表
};

type CreateState = {
  name: string;
  files: File[];
  workspaceId?: string; // 已创建但上传失败时保留，供重试
  /** 引用型：宿主绝对路径。有值时跳过上传，由后端建目录联接。 */
  sourcePath?: string;
};

// 本次新增：暴露 handle 让 chat-page 触发文件选择（侧边栏"+ 添加工作区"按钮复用此能力）
export type WorkspaceSwitcherHandle = {
  triggerFilePicker: () => void;
};

// 聊天页左下角对话框上方的工作区切换器：
// 选择/新建（选文件夹 → 自动命名 → 真实上传到 Volume）/删除（二次确认，级联清指令）。
export const WorkspaceSwitcher = forwardRef<WorkspaceSwitcherHandle, Props>(function WorkspaceSwitcher(
  { workspaceId, onSelect, onWorkspacesChanged },
  ref,
) {
  const [workspaces, setWorkspaces] = useState<Workspace[]>([]);
  const [open, setOpen] = useState(false);
  const [create, setCreate] = useState<CreateState | null>(null);
  const [uploading, setUploading] = useState(false);
  const [message, setMessage] = useState("");
  const inputRef = useRef<HTMLInputElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    async function load() {
      const response = await fetch("/api/workspaces");
      if (!response.ok) return;
      const value = (await response.json()) as { workspaces: Workspace[] };
      setWorkspaces(value.workspaces);
    }
    void load();
  }, [workspaceId]);

  useEffect(() => {
    function onDocClick(event: MouseEvent) {
      if (menuRef.current && !menuRef.current.contains(event.target as Node)) {
        setOpen(false);
      }
    }
    document.addEventListener("mousedown", onDocClick);
    return () => document.removeEventListener("mousedown", onDocClick);
  }, []);

  const active = workspaces.find((w) => w.workspaceId === workspaceId) ?? null;

  async function triggerFilePicker() {
    setMessage("");
    // 桌面端：系统对话框直接给目录绝对路径，零拷贝引用，不用枚举也不上传。
    // 浏览器里拿不到目录路径，只能退回 webkitdirectory 枚举 —— 那个流程慢是
    // 结构性的（每个文件都得走一次 multipart），不是可优化项。
    const picked = await pickLocalDirectory();
    if (picked) {
      setCreate({ name: baseName(picked), files: [], sourcePath: picked });
      return;
    }
    inputRef.current?.click();
  }

  // 本次新增：暴露 triggerFilePicker 给父组件（侧边栏"+ 添加工作区"按钮复用此能力）
  useImperativeHandle(ref, () => ({ triggerFilePicker }), []);

  function onFilesPicked(event: React.ChangeEvent<HTMLInputElement>) {
    const files = Array.from(event.target.files ?? []);
    // 本次新增（2026-09-01）：诊断日志——确认浏览器 FileList 是否被枚举截断（曾出现选 3 万文件只收到 100 个）
    console.log(
      "[workspace-upload] picked files:",
      files.length,
      "first:",
      files[0]?.webkitRelativePath ?? "(none)",
    );
    event.target.value = ""; // 允许重复选择同一文件夹
    if (files.length === 0) return;
    // webkitRelativePath 形如 "har_agents/src/main.py" → 顶层目录即文件夹名
    const folderName = files[0].webkitRelativePath?.split("/")[0] ?? "";
    if (!folderName) {
      setMessage("请选择文件夹（当前浏览器可能不支持文件夹上传）。");
      return;
    }
    setCreate({ name: folderName, files });
  }

  async function createWorkspace() {
    if (!create || uploading) return;
    const name = create.name.trim();

    if (!name) return;

    // 引用型：创建记录 + 目录联接由后端一次完成，前端不碰任何文件字节。
    // 8 万个文件在这里也只是一次 POST。
    if (create.sourcePath) {
      setUploading(true);
      setMessage("");
      try {
        const response = await fetch("/api/workspaces", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            name,
            metadata: { folderName: name, localRoot: create.sourcePath },
            sourcePath: create.sourcePath,
          }),
        });
        if (!response.ok) {
          const body = (await response.json().catch(() => null)) as { message?: string } | null;
          setMessage(body?.message ?? "创建工作区失败。");
          return;
        }
        const workspace = (await response.json()) as Workspace;
        setWorkspaces((current) => [...current, workspace]);
        setCreate(null);
        setOpen(false);
        localStorage.setItem(STORAGE_KEY, workspace.workspaceId);
        onSelect(workspace.workspaceId);
        onWorkspacesChanged?.();
      } catch {
        setMessage("创建工作区失败（无法连接本地服务）。");
      } finally {
        setUploading(false);
      }
      return;
    }

    // 1. 创建空工作区（metadata 只记文件夹名，文件数由后端上传后更新）
    let workspaceId = create.workspaceId;
    if (!workspaceId) {
      const response = await fetch("/api/workspaces", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name, metadata: { folderName: name } }),
      });
      if (!response.ok) {
        const body = (await response.json().catch(() => null)) as { message?: string } | null;
        setMessage(body?.message ?? "创建工作区失败。");
        return;
      }
      const workspace = (await response.json()) as Workspace;
      workspaceId = workspace.workspaceId;
      setWorkspaces((current) => [...current, workspace]);
    }

    // 2. 真实上传文件到 Volume（P1）
    setUploading(true);
    setMessage("");
    try {
      const items: WorkspaceUploadFile[] = create.files.map((file) => ({
        relPath: file.webkitRelativePath ?? file.name,
        blob: file,
      }));
      const filtered = filterWorkspaceFiles(items);
      if (filtered.length === 0) {
        setMessage("所选文件夹里没有可上传的文件（node_modules 等目录已跳过）。");
        return;
      }
      const result = await uploadWorkspaceFiles(workspaceId, items);
      setWorkspaces((current) =>
        current.map((w) =>
          w.workspaceId === workspaceId
            ? { ...w, metadata: { folderName: name, fileCount: result.fileCount } }
            : w,
        ),
      );
      setCreate(null);
      setOpen(false);
      localStorage.setItem(STORAGE_KEY, workspaceId);
      onSelect(workspaceId);
      onWorkspacesChanged?.();
    } catch (error) {
      // 上传失败：保留空工作区 + 文件列表，供重试
      const reason = error instanceof Error ? error.message : "上传失败";
      setCreate({ name, files: create.files, workspaceId });
      setMessage(`工作区已创建，但文件上传失败（${reason}）。可重试上传或稍后在聊天中使用。`);
    } finally {
      setUploading(false);
    }
  }

  function cancelCreate() {
    if (uploading) return;
    setCreate(null);
  }

  function select(workspaceId: string) {
    localStorage.setItem(STORAGE_KEY, workspaceId);
    onSelect(workspaceId);
    setOpen(false);
  }

  async function deleteWorkspace() {
    if (!workspaceId) return;
    const workspace = workspaces.find((w) => w.workspaceId === workspaceId);
    const name = workspace?.name ?? "该工作区";
    const confirmed = window.confirm(
      `删除工作区「${name}」？\n\n将同时删除该项目指令、自动记忆与云端项目文件，且无法恢复。`,
    );
    if (!confirmed) return;
    const response = await fetch(`/api/workspaces/${encodeURIComponent(workspaceId)}`, {
      method: "DELETE",
    });
    if (!response.ok) {
      setMessage("删除失败。");
      return;
    }
    setWorkspaces((current) => current.filter((w) => w.workspaceId !== workspaceId));
    localStorage.removeItem(STORAGE_KEY);
    onSelect(null);
    onWorkspacesChanged?.();
  }

  return (
    <div className="relative inline-block" ref={menuRef}>
      <input
        ref={inputRef}
        className="hidden"
        type="file"
        multiple
        // @ts-expect-error webkitdirectory 是 Chromium 专有属性，非标准
        webkitdirectory=""
        onChange={onFilesPicked}
      />

      <button
        className="flex h-8 items-center gap-1.5 rounded-lg border border-border bg-surface px-2.5 text-xs font-medium text-ink transition-colors hover:bg-surface-subtle"
        type="button"
        onClick={() => setOpen((current) => !current)}
      >
        <Folder className="size-3.5 text-accent" />
        <span className="max-w-32 truncate">{active?.name ?? "选择工作区"}</span>
        <ChevronDown className="size-3.5 text-muted" />
      </button>

      {open && (
        <div className="absolute bottom-9 left-0 z-20 min-w-56 rounded-xl border border-border bg-surface p-1.5 shadow-lg">
          {workspaces.length === 0 && (
            <p className="px-2.5 py-2 text-xs leading-5 text-muted">还没有工作区。</p>
          )}
          {workspaces.map((workspace) => (
            <button
              className="flex w-full items-center justify-between gap-2 rounded-lg px-2.5 py-2 text-left text-xs text-ink transition-colors hover:bg-surface-subtle"
              key={workspace.workspaceId}
              type="button"
              onClick={() => select(workspace.workspaceId)}
            >
              <span className="flex min-w-0 items-center gap-2">
                <Folder className="size-3.5 shrink-0 text-muted" />
                <span className="flex min-w-0 flex-col">
                  <span className="truncate">{workspace.name}</span>
                </span>
              </span>
              <span className="flex shrink-0 items-center gap-1.5">
                {typeof workspace.metadata?.fileCount === "number" ? (
                  <span className="text-[11px] text-faint">{workspace.metadata.fileCount} 文件</span>
                ) : workspace.metadata?.localRoot ? (
                  <span className="text-[11px] text-faint">本地目录</span>
                ) : null}
                {workspace.workspaceId === workspaceId && (
                  <Check className="size-3.5 text-accent" />
                )}
              </span>
            </button>
          ))}
          <div className="my-1 border-t border-border" />
          <button
            className="flex w-full items-center gap-2 rounded-lg px-2.5 py-2 text-left text-xs font-medium text-accent transition-colors hover:bg-surface-subtle"
            type="button"
            onClick={triggerFilePicker}
          >
            <FolderPlus className="size-3.5" />
            添加工作区…
          </button>
          {workspaceId && (
            <button
              className="flex w-full items-center gap-2 rounded-lg px-2.5 py-2 text-left text-xs text-danger transition-colors hover:bg-surface-subtle"
              type="button"
              onClick={() => void deleteWorkspace()}
            >
              <Trash2 className="size-3.5" />
              删除当前工作区
            </button>
          )}
        </div>
      )}

      {create && (
        <div className="absolute bottom-12 left-0 z-30 min-w-64 rounded-xl border border-border bg-surface p-3 shadow-lg">
          <p className="text-xs font-medium text-ink">创建工作区</p>
          {create.sourcePath ? (
            <p className="mt-1 text-[11px] leading-5 text-muted">
              将引用本地目录 <span className="break-all text-ink">{create.sourcePath}</span>
              ，<span className="font-medium text-ink">不会复制任何文件</span>。模型会直接读写这个目录，删除工作区只解除引用。
            </p>
          ) : (
            <p className="mt-1 text-[11px] leading-5 text-muted">
              检测到文件夹 {create.name}，包含 {create.files.length} 个文件（文件将上传到工作区目录）。
            </p>
          )}
          <input
            className="ui-field mt-2 h-8 w-full px-2.5 text-xs"
            placeholder="工作区名称"
            value={create.name}
            disabled={uploading}
            autoFocus
            onChange={(event) => setCreate({ ...create, name: event.target.value })}
            onKeyDown={(event) => {
              if (event.key === "Enter") {
                event.preventDefault();
                void createWorkspace();
              }
            }}
          />
          <div className="mt-2 flex justify-end gap-2">
            <button
              className="ui-button-secondary h-7 px-2.5 text-xs"
              type="button"
              disabled={uploading}
              onClick={cancelCreate}
            >
              取消
            </button>
            <button
              className="ui-button-primary flex h-7 items-center gap-1.5 px-2.5 text-xs"
              type="button"
              disabled={uploading}
              onClick={() => void createWorkspace()}
            >
              {uploading ? (
                <>
                  <LoaderCircle className="size-3.5 animate-spin" />
                  {create.sourcePath ? "创建中…" : "上传中…"}
                </>
              ) : create.sourcePath ? (
                "引用并创建"
              ) : create.workspaceId ? (
                "重试上传"
              ) : (
                "创建并上传"
              )}
            </button>
          </div>
        </div>
      )}

      {message && (
        <div className="absolute bottom-9 left-0 z-20 max-w-72 whitespace-normal rounded-lg border border-border bg-surface px-2.5 py-1.5 text-[11px] leading-4 text-muted shadow-sm">
          {message}
        </div>
      )}
    </div>
  );
});
