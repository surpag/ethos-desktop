"""`ETHOS_TOOLS_DISABLED`：A/B 实验用的工具摘除开关。

它存在的唯一目的是做对照实验：比较「有 `sandbox_grep`」与「没有」时模型的行为差异，
前提是**只有这一个变量不同**。静态工具此前没有任何过滤机制（权限档位只影响执行时
裁决，不影响工具是否出现），所以只能加这个开关。

这个开关一旦静默失效，实验就作废而结果看上去完全正常——A 组其实带着工具跑，
数据一样漂亮，结论却是假的。所以这里钉四件事：

1. 摘掉的工具**从定义里消失**（模型看不到，不会去调）；
2. 摘掉的工具**调用被拒**，且按"不存在"处理（模型幻觉走同一条路，不该放行）；
3. 名字拼错时**告警**，而不是悄悄什么都不做；
4. 不设置时**行为完全不变**（生产默认路径不能有分叉）。
"""

from __future__ import annotations

import asyncio
import json
import logging

import pytest

from edith_backend.internal.sandbox.tools import SandboxToolSet
from edith_backend.internal.systemtools.tools import SystemToolSet
from edith_backend.internal.tools import DENY_ENV, ToolRegistry


class _FakeToolSet:
    """最小工具集：只提供 `echo`，用来验证执行路径的分发与拒绝。"""

    def __init__(self) -> None:
        self.calls = 0

    def tool_definitions(self) -> list[dict]:
        return [
            {
                "type": "function",
                "function": {
                    "name": "echo",
                    "description": "echo back",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ]

    async def execute(self, name, arguments, user_id, session_id, workspace_id="", **kwargs):  # noqa: ANN001
        self.calls += 1
        return json.dumps({"ok": True})


def _names(registry: ToolRegistry) -> set[str]:
    return {d["function"]["name"] for d in registry.tool_definitions()}


def _execute(registry: ToolRegistry, name: str) -> dict:
    return json.loads(
        asyncio.run(registry.execute(name, {}, "u1", "s1"))
    )


def test_sandbox_grep_can_be_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 组的形态：定义里没有 sandbox_grep，其余工具一个不少。"""
    monkeypatch.delenv(DENY_ENV, raising=False)
    tool_set = SandboxToolSet.__new__(SandboxToolSet)
    full = ToolRegistry([tool_set])
    assert "sandbox_grep" in _names(full)

    reduced = ToolRegistry([tool_set], disabled={"sandbox_grep"})
    names = _names(reduced)
    assert "sandbox_grep" not in names
    # 只少了这一个：少一批就等于换了实验条件
    assert names == _names(full) - {"sandbox_grep"}


def test_disabled_tool_call_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(DENY_ENV, raising=False)
    tool_set = _FakeToolSet()
    registry = ToolRegistry([tool_set], disabled={"echo"})

    assert registry.has("echo") is False
    payload = _execute(registry, "echo")
    assert payload["kind"] == "command_error"
    assert payload["retryable"] is True
    assert tool_set.calls == 0, "被摘掉的工具不该真的被执行"


def test_unknown_name_warns_instead_of_silent_noop(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """拼错名字必须出声：静默失效会让 A 组带着工具跑，结论却是假的。"""
    monkeypatch.setenv(DENY_ENV, "sandbox_grpe")
    with caplog.at_level(logging.WARNING, logger="edith_backend.internal.tools"):
        registry = ToolRegistry([_FakeToolSet()])

    assert _names(registry) == {"echo"}, "拼错的名字不该摘掉任何工具"
    assert "sandbox_grpe" in caplog.text


def test_env_var_drives_the_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(DENY_ENV, " sandbox_grep , run_shell ")
    registry = ToolRegistry([SandboxToolSet.__new__(SandboxToolSet)])

    assert registry.disabled == {"sandbox_grep", "run_shell"}
    names = _names(registry)
    assert "sandbox_grep" not in names
    assert "run_shell" not in names
    assert "sandbox_read_file" in names


def test_default_is_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    """不设开关时注册表与以前完全一致——生产路径不能因为实验开关分叉。"""
    monkeypatch.delenv(DENY_ENV, raising=False)
    registry = ToolRegistry([SystemToolSet()])

    assert registry.disabled == set()
    assert "get_current_time" in _names(registry)
