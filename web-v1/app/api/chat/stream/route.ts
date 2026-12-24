import { currentUserId } from "@/lib/auth/current-user";

import type { ChatRequest, GatewayMessageRequest } from "@/lib/chat/type";

const runtimeURL = process.env.EDITH_RUNTIME_URL ?? "http://127.0.0.1:8080";

// POST /api/chat/stream is ETHOS's browser-facing BFF endpoint.
// It intentionally derives userId from the server side instead of accepting it from JSON.
export async function POST(request: Request) {
  const userId = await currentUserId();
  if (!userId) {
    return Response.json({ error: "Unauthorized" }, { status: 401 });
  }

  const chatRequest = await parseChatRequest(request);
  if (!chatRequest) {
    return Response.json(
      { error: "sessionId, modelId, and a message, image, or attached file are required" },
      { status: 400 },
    );
  }

  const agentRequest: GatewayMessageRequest = {
    ...chatRequest,
    userId,
  };

  let response: Response;
  try {
    response = await fetch(`${runtimeURL}/internal/gateway/messages:stream`, {
      method: "POST",
      headers: { "Content-Type": "application/json","X-Request-ID": agentRequest.requestId},
      body: JSON.stringify(agentRequest),
      cache: "no-store",
    });
  } catch {
    return Response.json(
      { error: "ETHOS runtime is unavailable" },
      { status: 502 },
    );
  }

  return new Response(response.body, {
    status: response.status,
    headers: {
      "Content-Type":
        response.headers.get("Content-Type") ?? "text/event-stream",
      "Cache-Control": "no-cache, no-transform",
      "X-Accel-Buffering": "no",
    },
  });
}

async function parseChatRequest(request: Request): Promise<ChatRequest | null> {
  let value: unknown;
  try {
    value = await request.json();
  } catch {
    return null;
  }

  if (
    typeof value !== "object" || value === null ||
    !("requestId" in value) || !("sessionId" in value) || !("message" in value) || !("modelId" in value) ||
    typeof value.requestId !== "string" || typeof value.sessionId !== "string" || typeof value.message !== "string" ||
    typeof value.modelId !== "string"
  ) return null;

  const imageIds = "imageIds" in value ? value.imageIds : [];
  const reasoningOptionId = "reasoningOptionId" in value ? value.reasoningOptionId : undefined;
  const uploadPaths = "uploadPaths" in value ? value.uploadPaths : [];
  // 本机绝对路径（零拷贝附件）。BFF 只做「是字符串数组」这一层形状校验：
  // 路径是否真的存在、是不是普通文件、用户有没有授权，全由后端按 run 判定——
  // 这里多判一次只会分裂出第二套规则。
  const attachmentPaths = "attachmentPaths" in value ? value.attachmentPaths : [];
  // 工作区文件（沙箱内虚拟路径）。归属与存在性同样由后端按会话工作区判定。
  const workspacePaths = "workspacePaths" in value ? value.workspacePaths : [];
  // 本次修改：透传 workspaceId（此前 BFF 白名单漏掉该字段，导致后端
  // workspace_id 恒为空，工具层无法自动补全工作区路径、system prompt 也不注入工作区上下文）
  const workspaceId = "workspaceId" in value ? value.workspaceId : undefined;
  if (
    !Array.isArray(imageIds) ||
    !Array.isArray(uploadPaths) || uploadPaths.some((path) => typeof path !== "string" || !path.trim()) ||
    !Array.isArray(attachmentPaths) || attachmentPaths.some((path) => typeof path !== "string" || !path.trim()) ||
    !Array.isArray(workspacePaths) || workspacePaths.some((path) => typeof path !== "string" || !path.trim()) ||
    imageIds.some((id) => typeof id !== "string" || !id.trim()) ||
    (workspaceId !== undefined && typeof workspaceId !== "string") ||
    (reasoningOptionId !== undefined && typeof reasoningOptionId !== "string") ||
    !isUUID(value.requestId) || !value.sessionId.trim() || !value.modelId.trim() ||
    (!value.message.trim() && imageIds.length === 0 && uploadPaths.length === 0 && attachmentPaths.length === 0 && workspacePaths.length === 0)
  ) return null;

  const chatRequest: ChatRequest = {
	requestId: value.requestId,
    sessionId: value.sessionId.trim(),
    message: value.message.trim(),
    imageIds: imageIds.map((id) => id.trim()),
    uploadPaths: uploadPaths.map((path) => path.trim()),
    modelId: value.modelId.trim(),
  };
  if (workspaceId?.trim()) chatRequest.workspaceId = workspaceId.trim();
  if (reasoningOptionId?.trim()) chatRequest.reasoningOptionId = reasoningOptionId.trim();
  // 空数组不落字段：历史与测试里的请求体保持原样，少一个恒为空的键。
  if (attachmentPaths.length > 0) {
    chatRequest.attachmentPaths = attachmentPaths.map((path) => path.trim());
  }
  if (workspacePaths.length > 0) {
    chatRequest.workspacePaths = workspacePaths.map((path) => path.trim());
  }
  return chatRequest;
}

function isUUID(value: string) {
  return /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(value);
}
