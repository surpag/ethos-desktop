import { currentUserId } from "@/lib/auth/current-user";

const runtimeURL = process.env.EDITH_RUNTIME_URL ?? "http://127.0.0.1:8080";

// GET /api/workspaces 列出当前用户的工作区
export async function GET(request: Request) {
  const userId = await currentUserId();
  if (!userId) return Response.json({ error: "Unauthorized" }, { status: 401 });

  const url = new URL("/internal/workspaces", runtimeURL);
  url.searchParams.set("userId", userId);
  return forward(url, { method: "GET" }, request);
}

// POST /api/workspaces 创建工作区 { name, metadata?, sourcePath? }
// sourcePath 非空 = **引用本机已有目录**（零拷贝：工作区目录做成联接指向它，
// 文件一个都不复制）；空 = 托管目录，文件靠上传写进去。
// 路径是否合法（绝对路径、真实目录）由后端判定——BFF 只做「是字符串」这一层
// 形状检查，多判一次就会分裂出第二套规则。
export async function POST(request: Request) {
  const userId = await currentUserId();
  if (!userId) return Response.json({ error: "Unauthorized" }, { status: 401 });

  let value: unknown;
  try {
    value = await request.json();
  } catch {
    return Response.json({ error: "Invalid body" }, { status: 400 });
  }
  const body = value as { name?: unknown; metadata?: unknown; sourcePath?: unknown };
  if (typeof body.name !== "string" || !body.name.trim()) {
    return Response.json({ error: "name is required" }, { status: 400 });
  }
  const metadata =
    body.metadata && typeof body.metadata === "object"
      ? (body.metadata as Record<string, unknown>)
      : undefined;
  const sourcePath = typeof body.sourcePath === "string" ? body.sourcePath.trim() : "";
  return forward(
    `${runtimeURL}/internal/workspaces`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        userId,
        name: body.name.trim(),
        metadata,
        ...(sourcePath ? { sourcePath } : {}),
      }),
    },
    request,
  );
}

async function forward(url: string | URL, init?: RequestInit, request?: Request) {
  const requestId =
    request?.headers.get("X-Request-ID") ?? crypto.randomUUID();
  try {
    const response = await fetch(url, {
      ...init,
      headers: { ...init?.headers, "X-Request-ID": requestId },
      cache: "no-store",
    });
    return new Response(response.body, {
      status: response.status,
      headers: {
        "Content-Type": response.headers.get("Content-Type") ?? "application/json",
        "Cache-Control": "no-store",
        "X-Request-ID": response.headers.get("X-Request-ID") ?? requestId,
      },
    });
  } catch {
    return Response.json({ error: "ETHOS runtime is unavailable" }, { status: 502 });
  }
}
