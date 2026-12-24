import { currentUserId } from "@/lib/auth/current-user";
import { forwardMemory, runtimeURL } from "@/lib/memory/proxy";

// POST /api/memories/{id}/confirm 确认一条待确认记忆（candidate → active）
//
// 重复确认不会报错：后端在「已经不是候选」时原样返回当前状态。
// 这一点很重要——用户连点两下不该看到「不存在」。
export async function POST(
  request: Request,
  context: { params: Promise<{ memoryId: string }> },
) {
  const userId = await currentUserId();
  if (!userId) return Response.json({ error: "Unauthorized" }, { status: 401 });

  const { memoryId } = await context.params;
  const url = new URL(
    `/internal/memories/${encodeURIComponent(memoryId)}/confirm`,
    runtimeURL,
  );
  return forwardMemory(
    url,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ userId }),
    },
    request,
  );
}
