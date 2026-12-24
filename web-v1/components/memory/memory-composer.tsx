"use client";

import { useState } from "react";

import {
  CATEGORY_LABEL,
  CATEGORY_ORDER,
  type MemoryCategory,
  type MemoryCreateResponse,
} from "@/lib/memory/type";

type MemoryComposerProps = {
  onClose: () => void;
  onCreated: () => void;
};

// 手动新增记忆。
//
// 只提供「所有项目」这一种作用域：项目级记忆由抽取链路自动产生（它知道
// workspace_id），让用户在弹窗里再选一个工作区，等于把「记在哪」这个
// 判断推给一个没有上下文的人。
export function MemoryComposer({ onClose, onCreated }: MemoryComposerProps) {
  const [content, setContent] = useState("");
  const [category, setCategory] = useState<MemoryCategory>("preference");
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState("");

  async function submit() {
    const text = content.trim();
    if (!text) {
      setMessage("请填写要记住的内容。");
      return;
    }
    setSaving(true);
    const response = await fetch("/api/memories", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ scope: "user", category, content: text, status: "active" }),
    });
    setSaving(false);
    if (!response.ok) {
      setMessage(response.status === 409 ? "已经有一条相同内容的记忆了。" : "保存失败。");
      return;
    }
    const body = await response.json() as MemoryCreateResponse;
    // created=false 表示幂等命中：内容早就记得，不算错，但值得说一句。
    if (!body.created) setMessage("");
    onCreated();
    onClose();
  }

  return (
    <div
      className="fixed inset-0 z-40 flex items-center justify-center bg-black/40 p-4"
      onClick={() => !saving && onClose()}
    >
      <div
        className="w-full max-w-md rounded-xl border border-border bg-surface p-4 shadow-xl"
        onClick={(event) => event.stopPropagation()}
      >
        <p className="text-sm font-semibold text-ink">新增记忆</p>
        <p className="mt-1 text-xs leading-5 text-muted">
          写一句要在以后对话里一直生效的话。它会立即生效并参与上下文注入。
        </p>

        <textarea
          autoFocus
          className="ui-field mt-3 min-h-24 w-full resize-y px-2.5 py-2 text-sm leading-6"
          disabled={saving}
          maxLength={200}
          onChange={(event) => setContent(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Escape") onClose();
            if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) void submit();
          }}
          placeholder="例如：回答尽量用中文，代码注释也写中文"
          value={content}
        />
        <div className="mt-1 flex items-center justify-between text-[11px] text-faint">
          <span>Ctrl/⌘ + Enter 保存</span>
          <span>{content.trim().length} / 200 字</span>
        </div>

        <label className="mt-3 block">
          <span className="mb-1.5 block text-xs font-medium text-faint">分类</span>
          <select
            className="ui-field h-9 px-2 text-sm"
            disabled={saving}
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

        {message && <p className="mt-2 text-xs text-danger">{message}</p>}

        <div className="mt-4 flex justify-end gap-2">
          <button
            className="ui-button-secondary h-8 px-3 text-xs"
            disabled={saving}
            onClick={onClose}
            type="button"
          >
            取消
          </button>
          <button
            className="ui-button-primary h-8 px-3 text-xs"
            disabled={saving || !content.trim()}
            onClick={() => void submit()}
            type="button"
          >
            {saving ? "保存中…" : "保存"}
          </button>
        </div>
      </div>
    </div>
  );
}
