import { currentUserId } from "@/lib/auth/current-user";
import { forwardMemory, runtimeURL } from "@/lib/memory/proxy";

// GET /api/memories/stats 各状态/作用域/分类的计数
//
// 与 `[memoryId]` 同层但它是静态段，Next 会优先匹配到这里，不会把 "stats"
// 当成 id。这条依赖顺序是框架保证的，但改目录结构时仍要留意。
export async function GET(request: Request) {
  const userId = await currentUserId();
  if (!userId) return Response.json({ error: "Unauthorized" }, { status: 401 });

  const url = new URL("/internal/memories/stats", runtimeURL);
  url.searchParams.set("userId", userId);
  return forwardMemory(url, { method: "GET" }, request);
}
