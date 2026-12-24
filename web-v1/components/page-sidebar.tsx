"use client";

import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";

import { AccountMenu } from "@/components/account-menu";
import { AppSidebar } from "@/components/app-sidebar";
import { ConversationList } from "@/components/chat/conversation-list";
import { SettingsDialog } from "@/components/settings/settings-dialog";
import type { ConversationListResponse } from "@/lib/chat/type";
import type { MemoryStats } from "@/lib/memory/type";

type PageSidebarProps = {
  activePage: "tasks" | "extensions" | "memory";
};

// PageSidebar 为非聊天页面提供统一的会话导航、页面入口和设置入口。
export function PageSidebar({ activePage }: PageSidebarProps) {
  const router = useRouter();
  const [isLoading, setIsLoading] = useState(true);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [sessions, setSessions] = useState<{ id: string; title: string }[]>([]);
  const [pendingMemories, setPendingMemories] = useState(0);

  useEffect(() => {
    async function loadConversations() {
      try {
        const response = await fetch("/api/conversations");
        if (!response.ok) return;
        const data = await response.json() as ConversationListResponse;
        setSessions(data.conversations);
      } finally {
        setIsLoading(false);
      }
    }
    void loadConversations();
  }, []);

  // 待确认记忆数的角标。拉不到就保持 0（不显示），不让侧边栏因为一个
  // 辅助信息挂掉——记忆是没有也不影响主流程的功能。
  useEffect(() => {
    async function loadMemoryStats() {
      try {
        const response = await fetch("/api/memories/stats");
        if (!response.ok) return;
        const stats = await response.json() as MemoryStats;
        setPendingMemories(stats.byStatus.candidate ?? 0);
      } catch {
        // 忽略：角标不是必需品
      }
    }
    void loadMemoryStats();
  }, []);

  return (
    <>
      <AppSidebar footer={<AccountMenu onOpenSettings={() => setSettingsOpen(true)} />}>
        <ConversationList
          activePage={activePage}
          activeSessionID=""
          isLoading={isLoading}
          onCreate={() => router.push("/chat")}
          onSelect={(sessionID) => router.push(`/chat?sessionId=${encodeURIComponent(sessionID)}`)}
          pendingMemoryCount={pendingMemories}
          sessions={sessions}
        />
      </AppSidebar>
      <SettingsDialog open={settingsOpen} onClose={() => setSettingsOpen(false)} />
    </>
  );
}
