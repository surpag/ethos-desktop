"""`sandbox_grep`（按内容定位）的语义与边界。

**为什么单独一组**：Trace 实测（`609ea03c`，云上花房）47 条 shell 命令里
**15 条是 `grep -n`**，累计 1 217.7 秒，占 shell 总耗时 31%——其中单条
`grep -n "DB\\.\\w* = function" src/20_data.js` 就花了 129.5 秒。

模型不是不会用 `sandbox_read_file`：它要的是「这个符号定义在第几行」，
而 read_file 只能按行号读。缺了「按内容定位」这一半，它只能起 shell。
所以这里的用例重点钉住三件会让它退回 shell 的事：

1. 默认范围必须收敛（跳过 node_modules、限制命中数），否则一次搜索就撑爆上下文；
2. `literal=true` 要真的按字面量走，否则 `DB.state` 会匹配到 `DBXstate`；
3. 参数错误（正则不合法）必须可自救，不能被当成工具故障。
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import tempfile
from pathlib import Path

import pytest

from edith_backend.internal.permissions import catalog
from edith_backend.internal.permissions.types import Capability
from edith_backend.internal.sandbox import local as local_mod
from edith_backend.internal.sandbox.local import LocalSandbox
from edith_backend.internal.sandbox.tools import (
    _PATH_FIELDS,
    _scope_violation,
    SandboxToolSet,
)


def _symlink_usable() -> bool:
    """Windows 上创建符号链接需要开发者模式或管理员权限。"""
    try:
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "s.txt"
            dst = Path(d) / "l.txt"
            src.write_text("x", encoding="utf-8")
            os.symlink(src, dst)
        return True
    except (OSError, NotImplementedError):
        return False


SYMLINK_OK = _symlink_usable()


def _make_dir_link(target: Path, link: Path) -> None:
    """在 link 处建立指向 target 的目录链接。

    Windows 上 `os.symlink` 需要开发者模式或管理员权限，但**目录联接不需要**，
    而实现里的 `_is_link()` 对两者一视同仁（都看 reparse point）。用联接建
    目录链接，这条边界在普通 Windows 机器上也能真跑，不会被 skip 掩盖。
    """
    if os.name == "nt":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            check=True,
            capture_output=True,
        )
    else:
        os.symlink(target, link, target_is_directory=True)

FILES = {
    "src/a.js": (
        "const alpha = 1;\n"
        "function beta() {\n"
        "  return alpha;\n"
        "}\n"
    ),
    "src/b.css": ".alpha { color: red; }\n",
    "src/c.js": "DB.state = 1;\nDBXstate = 2;\n",
    "node_modules/pkg/index.js": "const alpha = 999;\n",
    "docs/readme.md": "Alpha is documented here.\n",
}


@pytest.fixture
def sandbox(tmp_path, monkeypatch) -> LocalSandbox:
    monkeypatch.setenv("ETHOS_DATA_DIR", str(tmp_path))
    sb = LocalSandbox.open("user-1", "session-1")

    async def seed() -> None:
        for rel, body in FILES.items():
            await sb.files.write(f"/home/user/work/{rel}", body)

    asyncio.run(seed())
    return sb


def _search(sandbox: LocalSandbox, path: str, pattern: str, **kwargs):
    async def body():
        return await sandbox.files.search(path, pattern, **kwargs)

    return asyncio.run(body())


# ── 一、基本定位 ────────────────────────────────────────────


def test_single_file_returns_lines(sandbox: LocalSandbox) -> None:
    """返回行号是核心价值：模型拿到它就能直接 read_file(offset=…)。"""
    outcome = _search(sandbox, "/home/user/work/src/a.js", "alpha")
    assert [(h.line, h.text) for h in outcome.hits] == [
        (1, "const alpha = 1;"),
        (3, "return alpha;"),
    ]
    assert outcome.files_scanned == 1
    assert outcome.truncated is False


def test_directory_search_skips_dependencies(sandbox: LocalSandbox) -> None:
    """`node_modules` 必须默认跳过：它是 junction 时跟进去就是搜索整块宿主盘。"""
    outcome = _search(sandbox, "/home/user/work", "alpha")
    paths = {h.path for h in outcome.hits}
    assert not any("node_modules" in p for p in paths)
    assert outcome.files_scanned == 4  # a.js / b.css / c.js / readme.md


def test_glob_filters_by_filename(sandbox: LocalSandbox) -> None:
    outcome = _search(sandbox, "/home/user/work", "alpha", glob_pattern="*.js")
    assert {h.path.rsplit("/", 1)[-1] for h in outcome.hits} == {"a.js"}


def test_ignore_case(sandbox: LocalSandbox) -> None:
    assert _search(sandbox, "/home/user/work/docs", "alpha").hits == []
    assert len(_search(sandbox, "/home/user/work/docs", "alpha", ignore_case=True).hits) == 1


# ── 二、literal：最容易让模型踩空的一格 ────────────────────


def test_regex_dot_matches_any_char(sandbox: LocalSandbox) -> None:
    """默认按正则：`DB.state` 里的 `.` 是通配符，两行都命中。"""
    outcome = _search(sandbox, "/home/user/work/src/c.js", "DB.state")
    assert [h.line for h in outcome.hits] == [1, 2]


def test_literal_escapes_regex_metachars(sandbox: LocalSandbox) -> None:
    """literal=true 时必须只命中真正含那个点的行。

    没有这个开关，模型搜 `DB.state` 会得到一堆无关行，然后它会以为是搜索结果
    不准，改用 grep —— 这正是我们要避免的。
    """
    outcome = _search(sandbox, "/home/user/work/src/c.js", "DB.state", literal=True)
    assert [(h.line, h.text) for h in outcome.hits] == [(1, "DB.state = 1;")]


def test_invalid_regex_is_self_recoverable(sandbox: LocalSandbox) -> None:
    """正则写错是参数问题：报清楚原因并指出 literal 选项，而不是抛栈。"""
    with pytest.raises(ValueError) as excinfo:
        _search(sandbox, "/home/user/work", "a[")
    assert "literal=true" in str(excinfo.value)


# ── 三、上限：不设限的搜索会毁掉上下文 ──────────────────────


def test_max_matches_truncates(sandbox: LocalSandbox) -> None:
    outcome = _search(sandbox, "/home/user/work", "alpha", max_matches=1)
    assert len(outcome.hits) == 1
    assert outcome.truncated is True


def test_hard_cap_cannot_be_exceeded_by_arguments(sandbox: LocalSandbox) -> None:
    """传一个巨大的 max_matches 也必须被硬上限压住。"""
    outcome = _search(sandbox, "/home/user/work", "alpha", max_matches=10**9)
    assert len(outcome.hits) <= 200


def test_binary_files_are_skipped(sandbox: LocalSandbox) -> None:
    async def body() -> None:
        (sandbox.root / "work" / "bin.dat").write_bytes(b"\x00\x01alpha")

    asyncio.run(body())
    outcome = _search(sandbox, "/home/user/work", "alpha")
    assert outcome.files_skipped >= 1
    assert all("bin.dat" not in h.path for h in outcome.hits)


def test_no_match_returns_empty_not_error(sandbox: LocalSandbox) -> None:
    outcome = _search(sandbox, "/home/user/work", "nonexistent_symbol")
    assert outcome.hits == []
    assert outcome.truncated is False


def test_missing_path_raises(sandbox: LocalSandbox) -> None:
    with pytest.raises(FileNotFoundError):
        _search(sandbox, "/home/user/work/nope", "x")


# ── 四、工具层：返回值形状与失败语义 ────────────────────────


def test_tool_result_shape(sandbox: LocalSandbox) -> None:
    """命中项返回**工作区相对路径**，模型可以直接喂给 read_file / edit_file。"""

    async def body() -> dict:
        toolset = SandboxToolSet.__new__(SandboxToolSet)
        return await toolset._op_sandbox_grep(
            sandbox, {"path": "work/src", "pattern": "alpha"}, ""
        )

    payload = asyncio.run(body())
    # src 下有 a.js（2 处）和 b.css（1 处）
    assert payload["count"] == 3
    assert payload["filesScanned"] == 3  # a.js / b.css / c.js 都扫了，c.js 只是没命中
    assert {h["path"] for h in payload["hits"]} == {"work/src/a.js", "work/src/b.css"}
    js_hits = [h for h in payload["hits"] if h["path"].endswith("a.js")]
    assert [h["line"] for h in js_hits] == [1, 3]


def test_tool_result_marks_truncation_with_hint(sandbox: LocalSandbox) -> None:
    async def body() -> dict:
        toolset = SandboxToolSet.__new__(SandboxToolSet)
        return await toolset._op_sandbox_grep(
            sandbox, {"path": "work", "pattern": "alpha", "max_matches": 1}, ""
        )

    payload = asyncio.run(body())
    assert payload["truncated"] is True
    assert "hint" in payload


def test_tool_maps_bad_regex_to_retryable_not_failure(sandbox: LocalSandbox) -> None:
    async def body() -> dict:
        toolset = SandboxToolSet.__new__(SandboxToolSet)
        return await toolset._op_sandbox_grep(
            sandbox, {"path": "work", "pattern": "a["}, ""
        )

    payload = asyncio.run(body())
    assert payload["kind"] == "invalid_search"
    assert payload["retryable"] is True
    assert "hits" not in payload  # 失败时不得谎报结果


def test_tool_suggests_when_empty(sandbox: LocalSandbox) -> None:
    async def body() -> dict:
        toolset = SandboxToolSet.__new__(SandboxToolSet)
        return await toolset._op_sandbox_grep(
            sandbox, {"path": "work", "pattern": "zzz_nothing"}, ""
        )

    payload = asyncio.run(body())
    assert payload["count"] == 0
    assert "literal=true" in payload["message"]


# ── 五、与既有机制的接线 ──────────────────────────────────


def test_path_field_registered_for_scope_check() -> None:
    assert _PATH_FIELDS["sandbox_grep"] == ("path",)


def test_declares_read_capability() -> None:
    """只读才能进 run 级缓存；写操作会清缓存，所以缓存不会返回过期内容。"""
    caps = catalog.capabilities_of("sandbox_grep", {"path": "a"})
    assert caps is not None and Capability.READ in caps
    assert catalog.is_readonly("sandbox_grep", {"path": "a"}) is True


def test_tool_definition_points_away_from_shell() -> None:
    definitions = SandboxToolSet.__new__(SandboxToolSet).tool_definitions()
    entry = next(d for d in definitions if d["function"]["name"] == "sandbox_grep")
    params = entry["function"]["parameters"]
    assert set(params["required"]) == {"path", "pattern"}
    assert "run_shell" in entry["function"]["description"]
    assert "literal" in params["properties"]


def test_scope_violation_blocks_other_workspace() -> None:
    """跨工作区搜索必须被拦：和 read/write 走同一套路径授权。"""
    assert _scope_violation("sandbox_grep", {"path": "workspace/OTHER"}, "MINE")
    assert not _scope_violation("sandbox_grep", {"path": "workspace/MINE"}, "MINE")


# ── 六、安全边界：遍历不能把工作区外的东西读进来 ────────────


@pytest.mark.skipif(
    not SYMLINK_OK,
    reason="当前权限配置下无法创建文件符号链接（管理员权限或开发者模式可能改变这一结果）",
)
def test_file_symlink_must_not_leak_outside_content(sandbox: LocalSandbox) -> None:
    """挡目录联接 ≠ 挡文件链接。

    `_sb.resolve()` 只校验入口路径，管不到遍历中途遇到的链接。一个指向
    `%USERPROFILE%\\.ssh\\id_rsa` 的文件链接会把工作区外的内容读进搜索结果。
    """
    outside = sandbox.root.parent / "outside-secret.txt"
    outside.write_text("SECRET_TOKEN_abc123\n", encoding="utf-8")
    os.symlink(outside, sandbox.root / "work" / "leak.txt")

    outcome = _search(sandbox, "/home/user/work", "SECRET_TOKEN")
    assert outcome.hits == [], f"链接被跟随了：{[h.path for h in outcome.hits]}"


def test_directory_link_not_traversed(sandbox: LocalSandbox) -> None:
    """目录链接同样不进入，否则等于搜索工作区之外。

    用目录联接（junction）而不是 symlink：前者在普通 Windows 账号下就能建，
    这样这条边界在任何机器上都被真正执行，而不是被 skip 掉假装通过。
    """
    outside = sandbox.root.parent / "outside-dir"
    outside.mkdir()
    (outside / "secret.js").write_text("SECRET_TOKEN_abc123\n", encoding="utf-8")
    _make_dir_link(outside, sandbox.root / "work" / "linked")

    outcome = _search(sandbox, "/home/user/work", "SECRET_TOKEN")
    assert outcome.hits == []


def test_unreadable_file_does_not_abort_the_whole_search(
    sandbox: LocalSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """单个文件读不了只跳过它，不能让整次搜索抛异常。

    Windows 上 chmod 挡不住读取，所以这里直接让那一个文件的 `read_bytes`
    抛 PermissionError。要钉的是**搜索循环自己**的容错契约：注入一个必然
    失败的读取，断言它被计入 files_skipped 而不是把整次搜索炸掉。
    """
    blocked = sandbox.root / "work" / "blocked.txt"
    blocked.write_text("alpha\n", encoding="utf-8")

    real_read_bytes = Path.read_bytes

    def fake_read_bytes(self: Path) -> bytes:
        if self.name == "blocked.txt":
            raise PermissionError(13, "Permission denied", str(self))
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", fake_read_bytes)

    outcome = _search(sandbox, "/home/user/work", "alpha")
    assert outcome.files_skipped >= 1
    assert outcome.hits  # 其它文件照常命中


def test_filename_link_is_filtered(
    sandbox: LocalSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`filenames` 分支必须单独钉住，不能靠目录联接用例代为验证。

    本机建不出文件符号链接（需要特权），但两个分支的代码位置不同：目录分支
    在 `dirnames[:]` 裁剪里，文件分支在逐个 `yield` 之前。这里只替换
    `_is_link()` 的判定结果，遍历、读取、命中统计全部走真实实现——若文件分支
    的 `_is_link()` 被删掉，被标记的文件就会被读进来，下面的 `touched` 立刻
    暴露它。
    """
    leak = sandbox.root / "work" / "leak.txt"
    leak.write_text("SECRET_TOKEN_abc123\n", encoding="utf-8")

    real_is_link = local_mod._is_link
    monkeypatch.setattr(
        local_mod, "_is_link", lambda p: p.name == "leak.txt" or real_is_link(p)
    )

    touched: list[str] = []
    real_read_bytes = Path.read_bytes

    def spy_read_bytes(self: Path) -> bytes:
        touched.append(self.name)
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", spy_read_bytes)

    outcome = _search(sandbox, "/home/user/work", "SECRET_TOKEN")
    assert outcome.hits == []
    assert "leak.txt" not in touched, "链接文件被打开了，过滤没有生效"


# ── 七、遍历过程中的上限与竞态 ──────────────────────────────


def test_scan_cap_marks_truncation(
    sandbox: LocalSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """扫到文件数上限必须显式标 truncated，不能静默返回半个结果。

    模型拿到没有标记的不完整结果会当成"只有这些"，然后去 shell 复核——
    这正好抵消了工具存在的意义。
    """
    monkeypatch.setattr(local_mod, "MAX_SEARCH_FILES", 2)

    outcome = _search(sandbox, "/home/user/work", "alpha")
    assert outcome.files_scanned == 2
    assert outcome.truncated is True


def test_file_deleted_between_walk_and_read(
    sandbox: LocalSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """遍历列出文件之后、读取之前文件被删：只跳过它，不炸整次搜索。

    `os.walk` 产出路径和 `read_bytes` 之间隔着一次 stat，这中间编辑器保存、
    git checkout、清理脚本都可能删掉文件。这是真实竞态，不是理论情形。
    """
    victim = sandbox.root / "work" / "src" / "vanishing.js"
    victim.write_text("alpha\n", encoding="utf-8")

    real_read_bytes = Path.read_bytes

    def racing_read_bytes(self: Path) -> bytes:
        if self.name == "vanishing.js":
            self.unlink(missing_ok=True)
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", racing_read_bytes)

    outcome = _search(sandbox, "/home/user/work", "alpha")
    assert outcome.files_skipped >= 1
    assert outcome.hits  # 其余文件照常出结果
