"""MCP 运行时的 header 构造与凭据占位符契约测试。

只测「库里的配置怎么变成 HTTP 头」和「失败怎么被记下来」，不连真实 MCP 服务：
真实连接与工具发现属于集成验证，由手工探针覆盖（这里不重复起服务）。

这两个点以前都出过真实事故：

1. 一条非 ASCII header 让整个服务在构造 httpx 客户端时就 `UnicodeEncodeError`，
   表现为「配置页显示已启用、Agent 却一个工具都看不到」，trace 里只有编码错误。
2. 同一份 GitHub PAT 要在「设置 → Git 仓库」和 MCP header 里各填一次，两处都填错过。
"""

from __future__ import annotations

import asyncio

import pytest

from edith_backend.internal.userconfig.mcp import MCPHeader, MCPServer
from edith_backend.internal.userconfig.mcp_runtime import (
    TOKEN_PLACEHOLDER,
    MCPConfigError,
    MCPRuntime,
    _build_headers,
)


def _server(*headers: tuple[str, str], name: str = "GitHub MCP") -> MCPServer:
    return MCPServer(
        id="11111111-2222-3333-4444-555555555555",
        name=name,
        url="https://api.githubcopilot.com/mcp/",
        transport="streamable",
        enabled=True,
        headers=[MCPHeader(name=name_, value=value) for name_, value in headers],
    )


# ── header 构造 ────────────────────────────────────────────────────────────


def test_plain_headers_pass_through() -> None:
    assert _build_headers(_server(("Authorization", "Bearer ghp_x")), None) == {
        "Authorization": "Bearer ghp_x"
    }


def test_placeholder_is_replaced_with_git_token() -> None:
    headers = _build_headers(_server(("Authorization", f"Bearer {TOKEN_PLACEHOLDER}")), "ghp_real")
    assert headers == {"Authorization": "Bearer ghp_real"}


def test_placeholder_without_credential_is_actionable_error() -> None:
    with pytest.raises(MCPConfigError) as excinfo:
        _build_headers(_server(("Authorization", f"Bearer {TOKEN_PLACEHOLDER}")), None)
    # 报错必须指向用户能动手的地方，而不是一句 Unicode/401。
    assert "设置 → Git 仓库" in str(excinfo.value)


def test_non_ascii_header_is_dropped_not_fatal() -> None:
    """一条脏 header 只丢自己；同一条 Authorization 仍然要能发出去。"""
    headers = _build_headers(
        _server(("Auth", "git令牌：ghp_x"), ("Authorization", "Bearer ghp_ok")), None
    )
    assert headers == {"Authorization": "Bearer ghp_ok"}


def test_header_with_newline_is_dropped() -> None:
    assert _build_headers(_server(("X-Trace", "a\r\nb"), ("X-Ok", "1")), None) == {"X-Ok": "1"}


def test_invalid_header_name_is_dropped() -> None:
    assert _build_headers(_server(("Bad Name", "1"), ("X-Ok", "2")), None) == {"X-Ok": "2"}


def test_placeholder_outside_authorization_is_left_untouched() -> None:
    """占位符只在 Authorization 上解析：别的 header 里出现就按字面量发出去。"""
    assert _build_headers(_server(("X-Token", TOKEN_PLACEHOLDER)), "ghp_real") == {
        "X-Token": TOKEN_PLACEHOLDER
    }


# ── 运行时：占位符解析与失败记录 ────────────────────────────────────────────


class _FakeMCP:
    def __init__(self, servers: list[MCPServer]) -> None:
        self._servers = servers

    async def list(self, user_id: str, enabled_only: bool = False) -> list[MCPServer]:
        return list(self._servers)


class _StubConnection:
    def __init__(self) -> None:
        self.tools: dict[str, str] = {}
        self.definitions: list[dict] = []

    async def close(self) -> None:
        return None


def _patch_connect(monkeypatch, captured: list[tuple[str, str | None]]) -> None:
    async def fake_connect(server, toolset_name, token=None):
        captured.append((server.name, token))
        return _StubConnection()

    monkeypatch.setattr(
        "edith_backend.internal.userconfig.mcp_runtime._connect_server", fake_connect
    )


def test_runtime_resolves_token_once_per_run(monkeypatch) -> None:
    servers = [
        _server(("Authorization", f"Bearer {TOKEN_PLACEHOLDER}")),
        _server(name="Other"),
    ]
    captured: list[tuple[str, str | None]] = []
    reads: list[str] = []
    _patch_connect(monkeypatch, captured)

    async def resolver(user_id: str) -> str:
        reads.append(user_id)
        return "ghp_real"

    context = asyncio.run(MCPRuntime(_FakeMCP(servers), resolver).open_tools("local-user"))
    assert reads == ["local-user"], "一个 run 只读一次凭据"
    assert captured == [("GitHub MCP", "ghp_real"), ("Other", "ghp_real")]
    assert context.failures == []


def test_runtime_skips_credential_read_without_placeholder(monkeypatch) -> None:
    captured: list[tuple[str, str | None]] = []
    reads: list[str] = []
    _patch_connect(monkeypatch, captured)

    async def resolver(user_id: str) -> str:
        reads.append(user_id)
        return "ghp_real"

    asyncio.run(MCPRuntime(_FakeMCP([_server(("Authorization", "Bearer ghp_x"))]), resolver).open_tools("u"))
    assert reads == [], "没有占位符就不该白读一次凭据"


def test_runtime_records_readable_failure_when_credential_missing() -> None:
    """解析不到凭据时：服务跳过，但失败原因必须是人能看懂的。"""
    context = asyncio.run(MCPRuntime(_FakeMCP([_server(("Authorization", f"Bearer {TOKEN_PLACEHOLDER}"))])).open_tools("u"))
    assert len(context.failures) == 1
    assert context.failures[0]["server"] == "GitHub MCP"
    assert "设置 → Git 仓库" in context.failures[0]["error"]
    assert not context.has_tools


def test_runtime_survives_credential_read_error(monkeypatch) -> None:
    """凭据读取抛异常不该拖垮整个 run：退化成「拿不到 token」，由 header 校验报可读错误。"""
    captured: list[tuple[str, str | None]] = []
    _patch_connect(monkeypatch, captured)

    async def resolver(user_id: str) -> str:
        raise RuntimeError("db locked")

    asyncio.run(
        MCPRuntime(_FakeMCP([_server(("Authorization", f"Bearer {TOKEN_PLACEHOLDER}"))]), resolver).open_tools("u")
    )
    # 读到异常时按「没有凭据」处理，而不是把异常抛给调用方中断整个 run。
    assert captured == [("GitHub MCP", None)]
