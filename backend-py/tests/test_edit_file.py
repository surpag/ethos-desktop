"""`sandbox_edit_file`（局部编辑）的语义与边界。

**为什么单独一组**：这个工具的存在理由是「别再让模型用 shell 做局部修改」。
Trace 实测（`50c165b4`，云上花房）：87 次 `bash + python -c replace` 共 1,667s，
占整条 run 的 32%。所以这里的用例不只是测「能改」，还要钉住三件会让模型
退回 shell 的事：

1. 匹配失败必须给**可自救**的结构化错误（NOT_FOUND / MULTIPLE_MATCHES），
   否则它会去猜、去重试、最后绕回 shell；
2. 换行风格不能被一次编辑整体改掉（Windows 上 CRLF，模型手里是 LF）；
3. 返回值只带 diff 片段，不回显整篇——否则省下来的 token 又还回去了。
"""

from __future__ import annotations

import asyncio
import json

import pytest

from edith_backend.internal.permissions import catalog
from edith_backend.internal.permissions.types import Capability
from edith_backend.internal.sandbox.local import EditMatchError, LocalSandbox
from edith_backend.internal.sandbox.tools import (
    _PATH_FIELDS,
    _audit_digest,
    _scope_violation,
)

ENGINE = """const config = {
  powerPreference: 'default',
  antialias: true
};
"""


@pytest.fixture
def sandbox(tmp_path, monkeypatch) -> LocalSandbox:
    monkeypatch.setenv("ETHOS_DATA_DIR", str(tmp_path))
    return LocalSandbox.open("user-1", "session-1")


def _edit(sandbox: LocalSandbox, path: str, old: str, new: str, **kwargs):
    async def body():
        return await sandbox.files.edit(path, old, new, **kwargs)

    return asyncio.run(body())


# ── 一、正常路径 ──────────────────────────────────────────────


def test_unique_match_edits_and_returns_diff(sandbox: LocalSandbox) -> None:
    """唯一匹配才改；返回的 diff 要能让人看出改的是哪一行。"""

    async def body() -> None:
        await sandbox.files.write("/home/user/work/engine.js", ENGINE)
        outcome = await sandbox.files.edit(
            "/home/user/work/engine.js",
            "powerPreference: 'default'",
            "powerPreference: 'high-performance'",
        )
        assert outcome.replacements == 1
        assert outcome.matched_by == "exact"
        assert "-  powerPreference: 'default'," in outcome.diff
        assert "+  powerPreference: 'high-performance'," in outcome.diff
        # 只带 3 行上下文：整篇文件有几十行，diff 不该跟着变长
        assert len(outcome.diff.splitlines()) <= 10

        text = await sandbox.files.read("/home/user/work/engine.js")
        assert "high-performance" in text
        assert text.endswith("};\n")

    asyncio.run(body())


def test_replace_all_rewrites_every_occurrence(sandbox: LocalSandbox) -> None:
    """`replace_all` 是显式选择，不是默认行为。"""

    async def body() -> None:
        await sandbox.files.write("/home/user/work/a.js", "x(1);\nx(2);\ny;\nx(3);\n")
        outcome = await sandbox.files.edit(
            "/home/user/work/a.js", "x(", "call(", replace_all=True
        )
        assert outcome.replacements == 3
        text = await sandbox.files.read("/home/user/work/a.js")
        assert text == "call(1);\ncall(2);\ny;\ncall(3);\n"

    asyncio.run(body())


def test_diff_is_bounded_for_large_files(sandbox: LocalSandbox) -> None:
    """diff 必须有上限：整篇回显等于把 edit 省下的 token 又花掉。"""

    async def body() -> None:
        big = "".join(f"line{i}\n" for i in range(400))
        await sandbox.files.write("/home/user/work/big.js", big)
        outcome = await sandbox.files.edit(
            "/home/user/work/big.js", "line100\n", "LINE100\n"
        )
        assert outcome.replacements == 1
        assert len(outcome.diff) < 4000

    asyncio.run(body())


# ── 二、匹配失败：要能自救 ──────────────────────────────────


def test_not_found_reports_code(sandbox: LocalSandbox) -> None:
    """0 处匹配是**参数没写准**，不是系统故障：带 code 回去让模型改参数。"""

    async def body() -> None:
        await sandbox.files.write("/home/user/work/engine.js", ENGINE)
        with pytest.raises(EditMatchError) as excinfo:
            await sandbox.files.edit(
                "/home/user/work/engine.js", "powerPreference: 'none'", "x"
            )
        assert excinfo.value.code == EditMatchError.NOT_FOUND
        assert "sandbox_read_file" in str(excinfo.value)

    asyncio.run(body())


def test_multiple_matches_refuses_to_guess(sandbox: LocalSandbox) -> None:
    """多处匹配必须拒绝：静默改错一行比报错危险得多。"""

    async def body() -> None:
        await sandbox.files.write("/home/user/work/a.js", "foo();\nbar();\nfoo();\n")
        with pytest.raises(EditMatchError) as excinfo:
            await sandbox.files.edit("/home/user/work/a.js", "foo();", "baz();")
        assert excinfo.value.code == EditMatchError.MULTIPLE
        assert excinfo.value.match_count == 2
        # 被拒绝时文件一个字节都不能动
        assert await sandbox.files.read("/home/user/work/a.js") == "foo();\nbar();\nfoo();\n"

    asyncio.run(body())


# ── 三、换行：Windows 上最容易踩的一格 ──────────────────────


def test_lf_old_string_matches_crlf_file_and_keeps_crlf(sandbox: LocalSandbox) -> None:
    """old_string 是 LF、磁盘上是 CRLF 属同一个内容，但写回必须仍是 CRLF。

    不这么做的话，模型每次编辑都会把整篇 CRLF 变成 LF，diff 里几百行全变——
    下一次 `git diff` 就再也看不出真实改动了。
    """

    async def body() -> None:
        await sandbox.files.write("/home/user/work/a.js", "alpha\r\nbeta\r\ngamma\r\n")
        outcome = await sandbox.files.edit("/home/user/work/a.js", "beta\ngamma", "BETA\nGAMMA")
        assert outcome.replacements == 1
        assert outcome.matched_by == "eol-normalized"

        raw = (sandbox.root / "work" / "a.js").read_bytes()
        assert raw == b"alpha\r\nBETA\r\nGAMMA\r\n"

    asyncio.run(body())


def test_crlf_file_keeps_its_style_even_when_old_is_crlf(sandbox: LocalSandbox) -> None:
    """old_string 本身带 CRLF 时同样不能把文件改成 LF。

    `matchedBy` 是**文件级**事实（这次编辑有没有做换行归一化），不是
    「这条 old_string 怎么匹配上的」。CRLF 文件永远走归一化路径，所以这里
    如实标 eol-normalized —— 模型据此知道「没写错」，而不是去重试。
    """

    async def body() -> None:
        await sandbox.files.write("/home/user/work/a.js", "alpha\r\nbeta\r\n")
        outcome = await sandbox.files.edit(
            "/home/user/work/a.js", "alpha\r\nbeta", "ALPHA\r\nBETA"
        )
        assert outcome.matched_by == "eol-normalized"
        raw = (sandbox.root / "work" / "a.js").read_bytes()
        assert raw == b"ALPHA\r\nBETA\r\n"

    asyncio.run(body())


# ── 四、拒绝非法输入 ────────────────────────────────────────


@pytest.mark.parametrize(
    ("old", "new"),
    [("", "x"), ("same", "same")],
    ids=["empty-old", "no-change"],
)
def test_invalid_arguments_rejected(sandbox: LocalSandbox, old: str, new: str) -> None:
    """空定位串会匹配到每个位置；old==new 是伪装成功的空操作。两者都拒绝。"""

    async def body() -> None:
        await sandbox.files.write("/home/user/work/a.js", "same\n")
        with pytest.raises(ValueError):
            await sandbox.files.edit("/home/user/work/a.js", old, new)

    asyncio.run(body())


def test_binary_file_rejected(sandbox: LocalSandbox) -> None:
    async def body() -> None:
        (sandbox.root / "work").mkdir(parents=True, exist_ok=True)
        (sandbox.root / "work" / "a.bin").write_bytes(b"\x00\x01\x02")
        with pytest.raises(ValueError):
            await sandbox.files.edit("/home/user/work/a.bin", "\x01", "x")

    asyncio.run(body())


def test_non_utf8_file_rejected_instead_of_corrupted(sandbox: LocalSandbox) -> None:
    """读可以用 errors=replace，写绝对不行：会把 U+FFFD 落盘，数据不可逆损坏。"""

    async def body() -> None:
        (sandbox.root / "work").mkdir(parents=True, exist_ok=True)
        (sandbox.root / "work" / "gbk.txt").write_bytes("中文".encode("gbk"))
        with pytest.raises(ValueError):
            await sandbox.files.edit("/home/user/work/gbk.txt", "中", "x")
        # 原字节必须原样保留
        assert (sandbox.root / "work" / "gbk.txt").read_bytes() == "中文".encode("gbk")

    asyncio.run(body())


def test_missing_file_raises_file_not_found(sandbox: LocalSandbox) -> None:
    """不存在就报缺失，不要顺手创建一个空文件——那是 write 的语义。"""

    async def body() -> None:
        with pytest.raises(FileNotFoundError):
            await sandbox.files.edit("/home/user/work/nope.js", "a", "b")

    asyncio.run(body())


# ── 五、与既有机制的接线：授权 / 审计 / 权限档位 ────────────


def test_path_field_registered_for_scope_check() -> None:
    """新文件工具必须登记路径字段，否则越权检查会静默放行。"""

    assert _PATH_FIELDS["sandbox_edit_file"] == ("path",)
    assert _scope_violation("sandbox_edit_file", {"path": "workspace/OTHER/x"}, "MINE")
    assert not _scope_violation("sandbox_edit_file", {"path": "workspace/MINE/x"}, "MINE")


def test_audit_digest_never_contains_file_body() -> None:
    """审计只记「改了多少字符」，不记改了什么——否则代码内容会散进日志。"""

    digest = _audit_digest(
        {"path": "a.py", "old_string": "x" * 500, "new_string": "y" * 500}
    )
    assert "<500 chars>" in digest
    assert "xxxx" not in digest
    assert "yyyy" not in digest


def test_declares_write_capability() -> None:
    """能力声明必须与 write_file 一致：改文件就是 WRITE，不是 READ。"""

    caps = catalog.capabilities_of("sandbox_edit_file", {"path": "a.js"})
    assert caps is not None and Capability.WRITE in caps
    assert catalog.is_readonly("sandbox_edit_file", {"path": "a.js"}) is False


def test_tool_definition_is_registered() -> None:
    """工具定义要能被模型看见；old_string 与 edits 是二选一，所以只有 path 必填。"""

    from edith_backend.internal.sandbox.tools import SandboxToolSet

    definitions = SandboxToolSet.__new__(SandboxToolSet).tool_definitions()
    entry = next(d for d in definitions if d["function"]["name"] == "sandbox_edit_file")
    params = entry["function"]["parameters"]
    assert set(params["required"]) == {"path"}
    for key in ("old_string", "new_string", "replace_all", "edits"):
        assert key in params["properties"]
    # 描述里必须把「不要用 shell 做局部修改」说清楚，否则模型不会用新工具
    assert "run_shell" in entry["function"]["description"]


def test_write_file_description_points_to_edit() -> None:
    """整篇覆盖的描述要主动把模型引到 edit，否则它仍然会重写整个文件。"""

    from edith_backend.internal.sandbox.tools import SandboxToolSet

    definitions = SandboxToolSet.__new__(SandboxToolSet).tool_definitions()
    entry = next(d for d in definitions if d["function"]["name"] == "sandbox_write_file")
    assert "sandbox_edit_file" in entry["function"]["description"]


def test_tool_result_failure_is_structured_not_tool_failure(sandbox: LocalSandbox) -> None:
    """匹配失败走 `edit_match_failed`，不能走 TOOL_FAILURE（那条路会累计熔断）。

    参数没写准和工具坏了是两件事：前者模型自己能修，后者修不了。
    """

    from edith_backend.internal.sandbox.tools import SandboxToolSet

    async def body() -> dict:
        await sandbox.files.write("/home/user/work/a.js", "foo();\nfoo();\n")
        toolset = SandboxToolSet.__new__(SandboxToolSet)
        return await toolset._op_sandbox_edit_file(
            sandbox,
            {"path": "work/a.js", "old_string": "foo();", "new_string": "bar();"},
            "",
        )

    payload = asyncio.run(body())
    assert payload["kind"] == "edit_match_failed"
    assert payload["errorCode"] == "MULTIPLE_MATCHES"
    assert payload["matchCount"] == 2
    assert payload["retryable"] is True
    # 失败时不得谎报成功字段
    assert "diff" not in payload


def test_success_result_shape(sandbox: LocalSandbox) -> None:
    """成功返回 path / replacements / diff 三件事，够模型核对落点。"""

    from edith_backend.internal.sandbox.tools import SandboxToolSet

    async def body() -> dict:
        await sandbox.files.write("/home/user/work/a.js", "foo();\n")
        toolset = SandboxToolSet.__new__(SandboxToolSet)
        return await toolset._op_sandbox_edit_file(
            sandbox,
            {"path": "work/a.js", "old_string": "foo();", "new_string": "bar();"},
            "",
        )

    payload = asyncio.run(body())
    assert payload["message"] == "file edited"
    assert payload["replacements"] == 1
    assert "-foo();" in payload["diff"]
    assert "+bar();" in payload["diff"]
    assert "matchedBy" not in payload  # 精确命中时不加多余字段


# ── 六、批量编辑（edits 数组）───────────────────────────────


def test_batch_applies_all_blocks_in_one_write(sandbox: LocalSandbox) -> None:
    """一个文件的多处改动走一次调用：省的是 N-1 次 LOOP，不是 N-1 次写盘。"""

    async def body() -> None:
        await sandbox.files.write(
            "/home/user/work/engine.js",
            "const a = 1;\nconst b = 2;\nconst c = 3;\n",
        )
        outcome = await sandbox.files.edit_many(
            "/home/user/work/engine.js",
            [
                {"old_string": "const a = 1;", "new_string": "const a = 10;"},
                {"old_string": "const c = 3;", "new_string": "const c = 30;"},
            ],
        )
        assert outcome.replacements == 2
        text = await sandbox.files.read("/home/user/work/engine.js")
        assert text == "const a = 10;\nconst b = 2;\nconst c = 30;\n"

    asyncio.run(body())


def test_batch_is_atomic_when_one_block_fails(sandbox: LocalSandbox) -> None:
    """第 2 块定位失败 → 文件一个字节都不动，并指出是第几块。

    不原子的话模型拿到的是「半成品文件」，后续所有定位都会错位——
    它得先猜当前文件长什么样，那一步又要把整个文件读回来。
    """

    from edith_backend.internal.sandbox.tools import SandboxToolSet

    async def body() -> dict:
        await sandbox.files.write("/home/user/work/a.js", "one();\ntwo();\n")
        toolset = SandboxToolSet.__new__(SandboxToolSet)
        return await toolset._op_sandbox_edit_file(
            sandbox,
            {
                "path": "work/a.js",
                "edits": [
                    {"old_string": "one();", "new_string": "ONE();"},
                    {"old_string": "nope();", "new_string": "NOPE();"},
                ],
            },
            "",
        )

    payload = asyncio.run(body())
    assert payload["kind"] == "edit_match_failed"
    assert payload["errorCode"] == "OLD_STRING_NOT_FOUND"
    assert payload["editIndex"] == 1
    # 第一块虽然能匹配，也必须没落盘
    assert (sandbox.root / "work" / "a.js").read_text(encoding="utf-8") == "one();\ntwo();\n"


def test_batch_later_block_can_target_earlier_result(sandbox: LocalSandbox) -> None:
    """顺序应用：后一块可以定位前一块产生的新内容。

    「先改签名、再改所有调用点」在真实重构里很常见，若全部基于原文匹配，
    第二块就永远找不到刚被改出来的那行。
    """

    async def body() -> None:
        await sandbox.files.write("/home/user/work/a.js", "const a = 1;\n")
        outcome = await sandbox.files.edit_many(
            "/home/user/work/a.js",
            [
                {"old_string": "const a = 1;", "new_string": "const alpha = 1;"},
                {"old_string": "const alpha = 1;", "new_string": "const alpha = 2;"},
            ],
        )
        assert outcome.replacements == 2
        assert await sandbox.files.read("/home/user/work/a.js") == "const alpha = 2;\n"

    asyncio.run(body())


def test_batch_keeps_crlf(sandbox: LocalSandbox) -> None:
    """批量编辑同样不能把 CRLF 整体改成 LF。"""

    async def body() -> None:
        await sandbox.files.write("/home/user/work/a.js", "one();\r\ntwo();\r\n")
        await sandbox.files.edit_many(
            "/home/user/work/a.js",
            [
                {"old_string": "one();", "new_string": "ONE();"},
                {"old_string": "two();", "new_string": "TWO();"},
            ],
        )
        assert (sandbox.root / "work" / "a.js").read_bytes() == b"ONE();\r\nTWO();\r\n"

    asyncio.run(body())


@pytest.mark.parametrize(
    "arguments",
    [
        {"edits": []},
        {"edits": "not-a-list"},
        {"edits": [{"old_string": "a"}]},
        {"edits": [{"old_string": "a", "new_string": "b"}], "old_string": "a"},
        {"edits": [{"old_string": "a", "new_string": "b"}] * 51},
    ],
    ids=["empty", "not-list", "missing-field", "mixed-with-single", "over-limit"],
)
def test_batch_argument_validation(arguments: dict) -> None:
    """参数形状错误必须在动文件之前就拒绝，而不是改到一半才发现。"""

    from edith_backend.internal.sandbox.tools import _edit_batch

    with pytest.raises(ValueError):
        _edit_batch(arguments)


def test_single_path_still_parses_as_none() -> None:
    """不传 edits 时 `_edit_batch` 返回 None，走单条路径——两条路径不能互相污染。"""

    from edith_backend.internal.sandbox.tools import _edit_batch

    assert _edit_batch({"path": "a.js", "old_string": "x", "new_string": "y"}) is None
