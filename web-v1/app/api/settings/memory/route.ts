import { currentUserId } from "@/lib/auth/current-user";

const runtimeURL = process.env.EDITH_RUNTIME_URL ?? "http://127.0.0.1:8080";

// 与后端 `memory.recall` 的取值保持一致。这里再校验一次不是冗余：
// 后端返回的是 400 + 错误码，而设置页需要先把明显不对的输入挡在浏览器侧，
// 免得用户改个数字就看到一条看不懂的服务端错误。
const MEMORY_MODES = ["auto", "manual", "off"] as const;
const BUDGET_MIN = 600;
const BUDGET_MAX = 6000;

type MemoryMode = (typeof MEMORY_MODES)[number];

function parse(body: unknown): { mode: MemoryMode; budgetChars: number } | null {
  if (typeof body !== "object" || body === null) return null;
  const record = body as Record<string, unknown>;
  const mode = typeof record.memoryMode === "string" ? record.memoryMode.trim() : "";
  if (!MEMORY_MODES.includes(mode as MemoryMode)) return null;
  const raw = record.memoryBudgetChars;
  const budget = typeof raw === "number" ? raw : Number.parseInt(String(raw ?? ""), 10);
  if (!Number.isFinite(budget)) return null;
  // 0 = 用内置默认预算；其余必须在区间内
  if (budget !== 0 && (budget < BUDGET_MIN || budget > BUDGET_MAX)) return null;
  return { mode: mode as MemoryMode, budgetChars: Math.trunc(budget) };
}

// PUT /api/settings/memory：只改记忆模式与注入预算。
// 单独一条路由，而不是塞进 /api/settings —— 那个接口要求 personality /
// defaultModelId / providers 全套字段，为了一个开关回写整份设置，等于给了它
// 一次顺手冲掉别的字段的机会（与后端之所以拆开是同一个理由）。
export async function PUT(request: Request) {
  const userId = await currentUserId();
  if (!userId) return Response.json({ error: "Unauthorized" }, { status: 401 });

  let body: unknown;
  try {
    body = await request.json();
  } catch {
    body = null;
  }
  const parsed = parse(body);
  if (!parsed) {
    return Response.json(
      { error: `记忆模式只能是 auto/manual/off，预算为 0 或 ${BUDGET_MIN}-${BUDGET_MAX}` },
      { status: 400 },
    );
  }

  const requestId = request.headers.get("X-Request-ID") ?? crypto.randomUUID();
  try {
    const response = await fetch(new URL("/internal/user-settings/memory", runtimeURL), {
      method: "PUT",
      headers: { "Content-Type": "application/json", "X-Request-ID": requestId },
      body: JSON.stringify({
        userId,
        memoryMode: parsed.mode,
        memoryBudgetChars: parsed.budgetChars,
      }),
      cache: "no-store",
    });
    return new Response(response.body, {
      status: response.status,
      headers: {
        "Content-Type": response.headers.get("Content-Type") ?? "application/json",
        "Cache-Control": "no-store",
      },
    });
  } catch {
    return Response.json({ error: "ETHOS runtime is unavailable" }, { status: 502 });
  }
}
