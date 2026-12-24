// Browser-facing MCP configuration contract.
// Header values are write-only and are never included in MCPServer responses.

export type MCPTransport = "streamable" | "sse";

/**
 * Header 值里的凭据占位符：连接时由后端替换成「设置 → Git 仓库」里的 PAT。
 *
 * 存在的意义是**凭据单点**——同一条 GitHub 令牌只存一处，不需要在 MCP 配置里
 * 再粘一次（那是上一次两处都填错的直接原因）。字符串本身不是密钥，可以明文保存。
 */
export const ETHOS_GIT_TOKEN_PLACEHOLDER = "{{ETHOS_GITHUB_TOKEN}}";

export type MCPHeaderState = {
  name: string;
  hasValue: boolean;
};

export type MCPServer = {
  id: string;
  name: string;
  url: string;
  transport: MCPTransport;
  enabled: boolean;
  headers: MCPHeaderState[];
};

export type MCPServerListResponse = {
  servers: MCPServer[];
};

export type CreateMCPHeaderInput = {
  name: string;
  value: string;
};

export type UpdateMCPHeaderInput = {
  name: string;
  value?: string;
};

export type CreateMCPServerRequest = {
  name: string;
  url: string;
  transport: MCPTransport;
  enabled: boolean;
  headers: CreateMCPHeaderInput[];
};

export type UpdateMCPServerRequest = {
  name: string;
  url: string;
  transport: MCPTransport;
  enabled: boolean;
  headers: UpdateMCPHeaderInput[];
};
