"""工具追踪元数据与脱敏（阶段 8）。

这些断言守的是「trace 能还原操作链，但不复制页面内容」这条边界：
- 入参：`browser_fill.value` 可能是密码，不能原样进 trace；
- 结果：快照元素名称可能是用户刚填进去的内容，trace 只保留元信息；
- 收集器：ContextVar 只在工具执行期间有效，不能把上一轮的字段漏到下一轮。
"""

from __future__ import annotations

import json

from edith_backend.internal.tools import (
    record_tool_trace,
    redact_tool_input,
    redact_tool_output,
    tool_trace_scope,
)


def test_fill_value_is_redacted_in_trace_input() -> None:
    raw = json.dumps(
        {"observation_id": "obs_1", "ref": "el_003", "value": "hunter2"}
    )
    redacted = redact_tool_input("browser_fill", raw)
    assert "hunter2" not in redacted
    assert "<redacted: 7 chars>" in redacted
    assert json.loads(redacted)["ref"] == "el_003"


def test_other_inputs_are_untouched() -> None:
    raw = json.dumps({"url": "https://example.com"})
    assert redact_tool_input("browser_open_url", raw) == raw


def test_snapshot_output_drops_element_details() -> None:
    payload = {
        "observationId": "obs_1",
        "tabId": "tab_1",
        "pageVersion": 2,
        "url": "https://example.com/search",
        "elements": [
            {"ref": "el_001", "role": "textbox", "name": "alice@example.com", "tag": "input"}
        ],
        "truncated": False,
        "omitted": 0,
        "nextCursor": None,
        "page": {"offset": 0, "returned": 1, "total": 1},
        "budget": {"maxElements": 120, "maxChars": 10000, "usedChars": 100},
    }
    out = json.loads(redact_tool_output("browser_get_page_snapshot", json.dumps(payload)))
    assert out["observationId"] == "obs_1"
    assert out["tabId"] == "tab_1"
    assert out["elements_count"] == 1
    assert "elements" not in out
    assert "alice@example.com" not in json.dumps(out)


def test_error_output_keeps_diagnostic_fields() -> None:
    payload = {
        "error": "页面上找不到这个元素",
        "kind": "command_error",
        "retryable": True,
        "code": "element_missing",
        "suggestion": "重新取快照",
    }
    out = json.loads(redact_tool_output("browser_click", json.dumps(payload)))
    assert out["code"] == "element_missing"
    assert out["retryable"] is True


def test_non_browser_output_is_untouched() -> None:
    raw = '{"ok": true}'
    assert redact_tool_output("sandbox_read_file", raw) == raw


def test_scope_collects_fields_and_ignores_writes_after_exit() -> None:
    with tool_trace_scope() as meta:
        record_tool_trace(action="snapshot", tab_id="tab_1")
    assert meta == {"action": "snapshot", "tab_id": "tab_1"}

    # 退出后写入必须被忽略：否则上一轮 run 的字段会污染下一轮。
    record_tool_trace(action="leak")
    assert meta == {"action": "snapshot", "tab_id": "tab_1"}


def test_bump_tool_trace_accumulates() -> None:
    """次数类字段必须累加：`record_tool_trace` 是覆盖语义，用它计次会漏计。"""
    from edith_backend.internal.tools import bump_tool_trace

    with tool_trace_scope() as meta:
        bump_tool_trace("shell_spawns")
        bump_tool_trace("shell_spawns")
        bump_tool_trace("shell_spawns", 3)
    assert meta["shell_spawns"] == 5

    # 不在 scope 内时静默忽略，不能抛（单元测试常直接调底层实现）。
    bump_tool_trace("shell_spawns")


def test_run_shell_records_spawn_count_and_backend(tmp_path, monkeypatch) -> None:
    """`run_shell` 要留下「起了几个子进程、走的是哪个隔离后端」。

    A/B 对比的核心指标是 **SRT 子进程启动次数**，不是 `run_shell` 调用次数：
    模型可能调用了工具但走的本机后端，那种情况下拿 65 分钟去论证收益是错的。
    所以后端名必须和次数一起进 trace，两个字段缺一不可。
    """
    import asyncio

    from edith_backend.internal import isolation
    from edith_backend.internal.sandbox.local import LocalSandbox

    monkeypatch.setenv("ETHOS_DATA_DIR", str(tmp_path))
    # 固定走 host 后端：这条用例验证的是"计次 + 记后端名"，不需要真的起一次 srt。
    # 不固定的话，装了 ASRT 的机器会在这里真跑一次冷启动（本机实测 82 秒），
    # 用例变成"取决于这台机器装了什么"。
    monkeypatch.setenv(isolation.BACKEND_ENV, "host")
    monkeypatch.setenv(isolation.UNSAFE_HOST_ENV, "1")
    isolation.reset()
    sandbox = LocalSandbox.open("user-1", "session-1")

    async def body() -> dict:
        with tool_trace_scope() as meta:
            await sandbox.commands.run("echo hi")
        return dict(meta)

    try:
        meta = asyncio.run(body())
    finally:
        # 后端选择是**进程级缓存**：不还回去，后面的用例会全部跑在 host 后端上。
        isolation.reset()

    assert meta["shell_spawns"] == 1
    assert meta["isolation_backend"] == "host"


def test_spawn_failure_is_counted_separately(tmp_path, monkeypatch) -> None:
    """创建失败要与创建成功分开计数。

    B 组 `shell_spawns` 下降有两种可能：shell 依赖真的变少，或者起进程本身就
    失败了。只看成功数时两者无法区分，而它们指向相反的结论。
    """
    import asyncio

    import pytest as _pytest

    from edith_backend.internal import isolation
    from edith_backend.internal.sandbox.local import LocalSandbox

    monkeypatch.setenv("ETHOS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv(isolation.BACKEND_ENV, "host")
    monkeypatch.setenv(isolation.UNSAFE_HOST_ENV, "1")
    isolation.reset()

    async def boom(*_args, **_kwargs):
        raise OSError(2, "spawn failed")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", boom)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", boom)

    sandbox = LocalSandbox.open("user-1", "session-1")
    meta: dict = {}

    async def body() -> None:
        nonlocal meta
        with tool_trace_scope() as scope:
            # 持有同一个 dict（而不是退出时再复制）：异常路径下 `with` 后面的
            # 赋值根本不执行，复制写法会拿到空字典，把"没记到"误判成"没计数"。
            meta = scope
            await sandbox.commands.run("echo hi")

    try:
        with _pytest.raises(OSError):
            asyncio.run(body())
    finally:
        isolation.reset()

    assert meta["shell_spawn_failures"] == 1
    assert meta.get("shell_spawns", 0) == 0
