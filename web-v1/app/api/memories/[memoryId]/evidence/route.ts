import { currentUserId } from "@/lib/auth/current-user";
import { forwardMemory, runtimeURL } from "@/lib/memory/proxy";

// GET /api/memories/{id}/evidence 读一条记忆的全部来源原文
//
// 详情接口已经内联了 evidence，这条路由留给「只想知道为什么记了这条」的场景，
// 避免为了几段原文把整个记忆对象再拉一遍。
export async function GET(
  request: Request,
  context: { params: Promise<{ memoryId: string }> },
) {
  const userId = await currentUserId();
  if (!userId) return Response.json({ error: "Unauthorized" }, { status: 401 });

  const { memoryId } = await context.params;
  const url = new URL(
    `/internal/memories/${encodeURIComponent(memoryId)}/evidence`,
    runtimeURL,
  );
  url.searchParams.set("userId", userId);
  return forwardMemory(url, { method: "GET" }, request);
}
