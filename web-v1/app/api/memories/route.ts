import { currentUserId } from "@/lib/auth/current-user";
import { forwardMemory, runtimeURL } from "@/lib/memory/proxy";

// 透传给后端的查询参数。白名单而不是全量转发：否则前端随便一个 `userId=别人`
// 就能越过 `currentUserId()` 的注入，越权读别人的记忆。
const PASS_THROUGH = ["scope", "scopeId", "category", "status", "q", "limit", "offset"] as const;

// GET /api/memories 列出记忆（默认只列生效中的）
export async function GET(request: Request) {
  const userId = await currentUserId();
  if (!userId) return Response.json({ error: "Unauthorized" }, { status: 401 });

  const incoming = new URL(request.url).searchParams;
  const url = new URL("/internal/memories", runtimeURL);
  url.searchParams.set("userId", userId);
  for (const key of PASS_THROUGH) {
    const value = incoming.get(key);
    if (value !== null) url.searchParams.set(key, value);
  }
  return forwardMemory(url, { method: "GET" }, request);
}

// POST /api/memories 手动新增一条记忆
export async function POST(request: Request) {
  const userId = await currentUserId();
  if (!userId) return Response.json({ error: "Unauthorized" }, { status: 401 });

  const body = await request.json().catch(() => null) as Record<string, unknown> | null;
  if (!body || typeof body.content !== "string" || !body.content.trim()) {
    return Response.json({ error: "content is required" }, { status: 400 });
  }
  return forwardMemory(
    new URL("/internal/memories", runtimeURL),
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...body, userId }),
    },
    request,
  );
}
