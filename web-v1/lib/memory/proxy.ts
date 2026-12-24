// 记忆管理的一组代理请求共用的转发逻辑。
//
// 其它路由各自内联这个 forward（`skills/route.ts` 等），是因为它们都只有一两条。
// 记忆这组有 4 条路由、6 个方法，复制 4 份会让「加一个 header」变成改 4 处，
// 所以在这里抽一次。既有路由不动。

export const runtimeURL = process.env.EDITH_RUNTIME_URL ?? "http://127.0.0.1:8080";

export async function forwardMemory(
  url: string | URL,
  init: RequestInit | undefined,
  request: Request,
) {
  const requestId = request.headers.get("X-Request-ID") ?? crypto.randomUUID();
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
