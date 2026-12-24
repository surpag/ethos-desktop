"""MCP 运行时：连接用户启用的 MCP 服务并暴露其工具。

对应 Go 版 internal/userconfig/mcp_runtime.go。
"""

from __future__ import annotations

import json
import logging
import re

import httpx
from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client

from .mcp import MCP, MCPServer

logger = logging.getLogger(__name__)

_UNSAFE_CHARS = re.compile(r"[^a-z0-9]+")

# header 名必须是 HTTP token（RFC 7230）；旧数据里可能有非法名。
_HEADER_NAME = re.compile(r"^[A-Za-z0-9!#$%&'*+\-.^_`|~]+$")

# header 值里可写的占位符：连接时替换成「设置 → Git 仓库」里那条 PAT。
# 这样同一份凭据只存一处，用户不需要在 MCP 配置里再粘一次。
TOKEN_PLACEHOLDER = "{{ETHOS_GITHUB_TOKEN}}"


class MCPConfigError(Exception):
    """MCP 配置本身有问题（可读原因，会被记入 `failures` 展示给用户）。"""


def _toolset_name(server: MCPServer) -> str:
    """生成该 MCP 服务的工具集名称，用于给工具加前缀避免冲突。"""
    name = server.name.lower()
    prefix = _UNSAFE_CHARS.sub("_", name).strip("_") or "mcp"
    short_id = server.id.replace("-", "")[:8]
    return f"{prefix}_{short_id}"


class _ServerConnection:
    """一次 AgentRun 内对一个 MCP 服务的连接与工具映射。"""

    def __init__(self, session: ClientSession, transport_cm) -> None:
        self.session = session
        self._transport_cm = transport_cm
        self.tools: dict[str, str] = {}  # prefixed_name -> original_name
        self.definitions: list[dict] = []  # OpenAI function calling 格式

    async def close(self) -> None:
        try:
            await self.session.__aexit__(None, None, None)
        except Exception:  # noqa: BLE001, S110 - 关闭失败不影响其他连接
            pass
        try:
            await self._transport_cm.__aexit__(None, None, None)
        except Exception:  # noqa: BLE001, S110
            pass


class MCPToolContext:
    """一次 AgentRun 内所有已连接 MCP 服务的工具集合。

    `failures` 记录**没能连上的**服务。它有独立存在的必要：连接失败以前只是
    一行 warning 就被 `continue` 掉了，链路追踪里这一步仍然是绿的——于是
    「MCP 全挂了」在系统里表现为「这个用户没配 MCP 工具」，两种完全不同的
    处境被压成了同一个现象，用户只能自己去猜为什么工具不见了。
    """

    def __init__(self) -> None:
        self._connections: list[_ServerConnection] = []
        self.failures: list[dict[str, str]] = []

    @property
    def failed_count(self) -> int:
        return len(self.failures)

    @property
    def has_tools(self) -> bool:
        return any(connection.definitions for connection in self._connections)

    def has(self, name: str) -> bool:
        return any(name in connection.tools for connection in self._connections)

    def tool_definitions(self) -> list[dict]:
        return [d for connection in self._connections for d in connection.definitions]

    async def execute(self, name: str, arguments: dict) -> str:
        for connection in self._connections:
            original = connection.tools.get(name)
            if original is None:
                continue
            result = await connection.session.call_tool(original, arguments)
            text = _call_result_text(result)
            if getattr(result, "is_error", False):
                return json.dumps({"error": text}, ensure_ascii=False)
            return text
        return json.dumps({"error": f"unknown MCP tool: {name}"}, ensure_ascii=False)

    async def close(self) -> None:
        for connection in self._connections:
            await connection.close()
        self._connections.clear()


def _uses_token_placeholder(server: MCPServer) -> bool:
    return any(TOKEN_PLACEHOLDER in header.value for header in server.headers)


def _build_headers(server: MCPServer, token: str | None) -> dict[str, str]:
    """把库里的 header 配置变成真正能发出去的 HTTP 头。

    两条以前会互相放大的坑，在这里一起修掉：

    1. **一条脏 header 拖垮整个服务**。之前是 `{h.name: h.value for ...}` 直接塞给
       httpx，任何一条非 ASCII 值（例如用户把「令牌：ghp_...」整段粘进值里）都会让
       `httpx.AsyncClient(headers=...)` 抛 `UnicodeEncodeError`，连接在发出请求之前就
       失败，而 trace 里只剩一行看不出原因的编码错误。现在逐条校验、丢弃并记录名字。
    2. **同一份凭据要在两处填**。值里写 `{{ETHOS_GITHUB_TOKEN}}` 时用「设置 → Git 仓库」
       的 PAT 替换，MCP 侧不再存第二份密钥。
    """
    headers: dict[str, str] = {}
    for header in server.headers:
        name = header.name.strip()
        value = header.value

        if not _HEADER_NAME.fullmatch(name):
            logger.warning("MCP server %s: 忽略非法 header 名 %r", server.name, name)
            continue

        if name.lower() == "authorization" and TOKEN_PLACEHOLDER in value:
            if not token:
                raise MCPConfigError(
                    f"{server.name} 的 {name} 使用了 {TOKEN_PLACEHOLDER}，"
                    "但还没有连接 GitHub：请先在「设置 → Git 仓库」填入 Personal Access Token"
                )
            value = value.replace(TOKEN_PLACEHOLDER, token)

        if not value.isascii() or "\r" in value or "\n" in value:
            # 非 ASCII / 换行不可能成为合法 HTTP 头。丢弃它，让剩下的头仍能工作。
            logger.warning(
                "MCP server %s: 忽略 header %r（含非 ASCII 或换行，无法作为 HTTP 头发送）",
                server.name,
                name,
            )
            continue

        headers[name] = value
    return headers


async def _connect_server(
    server: MCPServer, toolset_name: str, token: str | None = None
) -> _ServerConnection:
    """连接一个 MCP 服务并列出工具，注册到连接对象。"""
    headers = _build_headers(server, token)

    transport_cm = None
    http_client = None
    session = None

    try:
        if server.transport == "sse":
            transport_cm = sse_client(server.url, headers=headers or None)
            streams = await transport_cm.__aenter__()
            read_stream, write_stream = streams
        else:  # streamable
            http_client = httpx.AsyncClient(headers=headers or None)
            transport_cm = streamable_http_client(server.url, http_client=http_client)
            streams = await transport_cm.__aenter__()
            read_stream, write_stream = streams[0], streams[1]

        session = ClientSession(read_stream, write_stream)
        await session.__aenter__()

        await session.initialize()
        tools_result = await session.list_tools()
    except Exception:
        # 失败路径：按 session → transport → http_client 顺序清理，每一步独立兜底，
        # 避免前一步抛异常导致后续资源泄漏（async generator 泄漏会在 GC 时跨 task 报错）。
        if session is not None:
            try:
                await session.__aexit__(None, None, None)
            except Exception:  # noqa: BLE001, S110 - 清理失败不影响后续资源释放
                pass
        if transport_cm is not None:
            try:
                await transport_cm.__aexit__(None, None, None)
            except Exception:  # noqa: BLE001, S110
                pass
        if http_client is not None:
            try:
                await http_client.aclose()
            except Exception:  # noqa: BLE001, S110
                pass
        raise

    connection = _ServerConnection(session, transport_cm)
    logger.info(
        "mcp connected server=%s transport=%s tools=%d",
        server.name,
        server.transport,
        len(tools_result.tools),
    )
    for tool in tools_result.tools:
        prefixed = f"{toolset_name}__{tool.name}"
        connection.tools[prefixed] = tool.name
        connection.definitions.append(
            {
                "type": "function",
                "function": {
                    "name": prefixed,
                    "description": tool.description or tool.title or tool.name,
                    "parameters": tool.input_schema or {},
                },
            }
        )

    return connection


def _call_result_text(result) -> str:
    """提取 CallToolResult 的文本内容。"""
    parts: list[str] = []
    for item in getattr(result, "content", []) or []:
        text = getattr(item, "text", None)
        if text:
            parts.append(text)
    return "\n".join(parts)


class MCPRuntime:
    """连接用户启用的 MCP 服务，返回本次运行的工具上下文。"""

    def __init__(self, mcp: MCP, resolve_git_token=None) -> None:
        self._mcp = mcp
        # 只有服务里真的写了占位符才去读凭据，避免每个 run 都多一次无谓的查询。
        self._resolve_git_token = resolve_git_token

    async def _git_token(self, user_id: str, servers: list[MCPServer]) -> str | None:
        if self._resolve_git_token is None:
            return None
        if not any(_uses_token_placeholder(server) for server in servers):
            return None
        try:
            return await self._resolve_git_token(user_id)
        except Exception as exc:  # noqa: BLE001 - 凭据读取失败不该拖垮整个 run
            logger.warning("read git credential for MCP: %s", exc)
            return None

    async def open_tools(self, user_id: str) -> MCPToolContext:
        context = MCPToolContext()
        servers = await self._mcp.list(user_id, enabled_only=True)
        token = await self._git_token(user_id, servers)
        for server in servers:
            try:
                connection = await _connect_server(server, _toolset_name(server), token)
            except Exception as exc:  # noqa: BLE001 - 单个服务连接失败跳过并记录
                # 截断错误文本：鉴权失败（401）和网络超时的原文都可能很长，
                # 但「哪个服务、什么类型、什么状态码」才是有用的那部分。
                context.failures.append(
                    {
                        "server": server.name,
                        "error": f"{type(exc).__name__}: {exc}"[:200],
                    }
                )
                logger.warning("open MCP server %s: %s", server.name, exc)
                continue
            context._connections.append(connection)
        return context
