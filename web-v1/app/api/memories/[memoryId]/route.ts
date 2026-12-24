import { currentUserId } from "@/lib/auth/current-user";
import { forwardMemory, runtimeURL } from "@/lib/memory/proxy";

// 形参用显式类型而不是 `RouteContext<"/api/memories/[memoryId]">`：
// 后者来自 Next 生成的 `.next/types`，新增路由要在 dev/build 之后才存在，
// 会让 `tsc --noEmit` 在干净检出上误报。参数形状由框架保证，写死更稳。
type MemoryRouteContext = { params: Promise<{ memoryId: string }> };

// GET /api/memories/{id} 读一条记忆（含证据）
export async function GET(request: Request, context: MemoryRouteContext) {
  const userId = await currentUserId();
  if (!userId) return Response.json({ error: "Unauthorized" }, { status: 401 });

  const { memoryId } = await context.params;
  const url = new URL(`/internal/memories/${encodeURIComponent(memoryId)}`, runtimeURL);
  url.searchParams.set("userId", userId);
  return forwardMemory(url, { method: "GET" }, request);
}

// PATCH /api/memories/{id} 编辑内容/分类
export async function PATCH(request: Request, context: MemoryRouteContext) {
  const userId = await currentUserId();
  if (!userId) return Response.json({ error: "Unauthorized" }, { status: 401 });

  const { memoryId } = await context.params;
  const body = await request.json().catch(() => null) as Record<string, unknown> | null;
  if (!body) return Response.json({ error: "invalid body" }, { status: 400 });

  const url = new URL(`/internal/memories/${encodeURIComponent(memoryId)}`, runtimeURL);
  return forwardMemory(
    url,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...body, userId }),
    },
    request,
  );
}

// DELETE /api/memories/{id} 撤销（软删除，行与证据都保留）
export async function DELETE(request: Request, context: MemoryRouteContext) {
  const userId = await currentUserId();
  if (!userId) return Response.json({ error: "Unauthorized" }, { status: 401 });

  const { memoryId } = await context.params;
  const url = new URL(`/internal/memories/${encodeURIComponent(memoryId)}`, runtimeURL);
  url.searchParams.set("userId", userId);
  return forwardMemory(url, { method: "DELETE" }, request);
}
