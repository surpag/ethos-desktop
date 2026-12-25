"""阶段 10 验收测试：工具错误语义分层、熔断、断点续传（纯逻辑，不调外部 API）。

覆盖三块：
1. 错误语义分层（业务错误 command_error / 系统故障 tool_failure）
2. 熔断异常契约
3. 断点续传（task_status / checkpoint / 已读进度 / end_reason）
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import aiosqlite

from edith_backend.internal.agentrun.execution import (
    ToolCircuitBreakerError,
    _digest,
    _estimate_tokens,
    _parse_result_kind,
    _read_progress,
)
from edith_backend.internal.agentrun.tool_result import (
    count_oversized_tool_results,
    materialize_tool_result,
)
from edith_backend.internal.agentstream.types import Event
from edith_backend.internal.permissions.types import (
    APPROVAL_REQUIRED,
    PERMISSION_DENIED,
    kind_counts_toward_breaker,
    kind_status,
)
from edith_backend.internal.session.schema import create_schema
from edith_backend.internal.session.store import SessionStore
from edith_backend.internal.tools import (
    COMMAND_ERROR,
    TOOL_FAILURE,
    command_stderr_hint,
    tool_error_result,
)

# ---- 一、错误语义分层 ----


def test_parse_result_kind() -> None:
    assert _parse_result_kind(json.dumps({"kind": TOOL_FAILURE})) == TOOL_FAILURE
    assert _parse_result_kind(json.dumps({"kind": COMMAND_ERROR})) == COMMAND_ERROR
    assert _parse_result_kind(json.dumps({"exitCode": 0})) is None
    assert _parse_result_kind("not json") is None


def test_failure_kinds_are_not_interchangeable() -> None:
    """三个问题必须由枚举分别回答：谁计熔断、谁能自救、谁显示成失败。"""
    # 只有系统故障计熔断
    assert kind_counts_toward_breaker(TOOL_FAILURE) is True
    assert kind_counts_toward_breaker(PERMISSION_DENIED) is False
    assert kind_counts_toward_breaker(APPROVAL_REQUIRED) is False
    assert kind_counts_toward_breaker(COMMAND_ERROR) is False
    # 权限拒绝显示成失败（用户要看得见），但绝不计熔断
    assert kind_status(PERMISSION_DENIED) == "failed"
    assert kind_status(APPROVAL_REQUIRED) == "failed"
    # 业务错误仍算「执行过」（UI 不报错，错误在结果里给模型看）
    assert kind_status(COMMAND_ERROR) == "completed"
    assert kind_status(None) == "completed"


def test_tool_error_result_business_vs_system() -> None:
    # 业务错误（路径/权限）→ command_error + retryable=True + 带 suggestion
    d = json.loads(tool_error_result("sandbox_read_file", FileNotFoundError("no file")))
    assert d["kind"] == COMMAND_ERROR
    assert d["retryable"] is True
    assert d["suggestion"]
    # 系统故障（SDK 异常/超时）→ tool_failure + retryable=False
    d = json.loads(tool_error_result("sandbox_run_command", TypeError("bad arg")))
    assert d["kind"] == TOOL_FAILURE
    assert d["retryable"] is False


def test_path_parameter_error_is_a_business_error() -> None:
    """回归：路径/参数不合法（ValueError）必须是**可自救的业务错误**。

    真实事故：无工作区会话里模型写 `app.py`，`workspace_path` 抛 ValueError，
    被兜底成 tool_failure，文案还写着「这不是你的命令或参数问题」（于是模型
    不修正参数），同时又计入熔断——连续 3 次后 ToolCircuitBreakerError，
    整个 run 以 error 结束，用户看到的是「什么都没做就失败了」。
    """
    d = json.loads(
        tool_error_result(
            "sandbox_write_file",
            ValueError(
                "top-level directory must be one of: "
                "{'skills', 'artifacts', 'work', 'workspace', 'uploads'}"
            ),
        )
    )
    assert d["kind"] == COMMAND_ERROR
    assert d["retryable"] is True
    assert "work/" in d["suggestion"]
    # 措辞不能再把责任推给"系统"：模型要据此改参数
    assert "参数" in d["suggestion"]


def test_command_stderr_hint_detects_pseudo_success() -> None:
    # exit_code=0 但 stderr 有业务错误（伪成功）
    assert command_stderr_hint("cat: x.py: No such file or directory")
    assert command_stderr_hint("bash: foo: command not found")
    assert command_stderr_hint("Permission denied")
    # 正常输出无命中
    assert command_stderr_hint("") is None
    assert command_stderr_hint("3 files changed, 2 insertions") is None


# ---- 二、熔断 ----


def test_circuit_breaker_error_contract() -> None:
    exc = ToolCircuitBreakerError("sandbox_run_command", 3, "boom")
    assert exc.tool_name == "sandbox_run_command"
    assert exc.failures == 3
    assert exc.last_error == "boom"
    assert "熔断" in str(exc)


# ---- 三、断点续传 ----


def test_digest() -> None:
    assert _digest("short") == "short"
    long = _digest("x" * 500)
    assert "sha256:" in long
    assert "len=500" in long


def test_read_progress() -> None:
    result = json.dumps(
        {"path": "a.py", "startLine": 1, "endLine": 90, "totalLines": 187}
    )
    d = json.loads(_read_progress("sandbox_read_file", result))
    assert d["path"] == "a.py"
    assert d["totalLines"] == 187
    assert d["endLine"] == 90
    # 非 read 工具 / 非 JSON → 空串
    assert _read_progress("sandbox_run_command", result) == ""
    assert _read_progress("sandbox_read_file", "not json") == ""


def test_event_end_reason_serialization() -> None:
    ev = Event(type="run.completed", request_id="r1", end_reason="rounds_exhausted")
    dumped = json.loads(ev.model_dump_json(exclude_none=True, by_alias=True))
    # camelCase 序列化，供前端读取
    assert dumped["endReason"] == "rounds_exhausted"


async def _fresh_store() -> tuple[aiosqlite.Connection, SessionStore]:
    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await create_schema(db)
    return db, SessionStore(db)


def test_task_status_roundtrip() -> None:
    async def run() -> None:
        db, store = await _fresh_store()
        try:
            u, s = "u1", "s1"
            # 未开始 → None（无需恢复）
            assert await store.get_task_status(u, s) is None
            await store.set_task_status(u, s, "in_progress")
            assert await store.get_task_status(u, s) == "in_progress"
            await store.set_task_status(u, s, "canceled")
            assert await store.get_task_status(u, s) == "canceled"
        finally:
            await db.close()

    asyncio.run(run())


def test_checkpoint_wal_and_read_progress() -> None:
    async def run() -> None:
        db, store = await _fresh_store()
        try:
            u, s = "u1", "s1"
            assert await store.load_latest_checkpoint(u, s) is None
            p = json.dumps(
                {"path": "a.py", "startLine": 1, "endLine": 90, "totalLines": 187}
            )
            await store.append_checkpoint(u, s, 1, "sandbox_read_file", "a", "ok", p)
            await store.append_checkpoint(u, s, 2, "sandbox_run_command", "ls", "x", "")
            ck = await store.load_latest_checkpoint(u, s)
            assert ck is not None
            assert ck["step"] == 2
            assert ck["tool"] == "sandbox_run_command"
            # 只有 read_file 的进度被聚合
            reads = await store.load_read_progress(u, s)
            assert len(reads) == 1
            assert reads[0]["path"] == "a.py"
            # 清理
            await store.clear_checkpoints(u, s)
            assert await store.load_latest_checkpoint(u, s) is None
        finally:
            await db.close()

    asyncio.run(run())


# ---- 四、上下文治理（C1 裁剪 / C2 预算估算）----


def test_estimate_tokens_cjk_aware() -> None:
    # 纯英文：约 len/4
    en = _estimate_tokens([{"role": "tool", "content": "a" * 400}])
    assert en == 100
    # 纯中文：约 0.7/字，比英文同字符数高
    zh = _estimate_tokens([{"role": "tool", "content": "中" * 400}])
    assert zh == 280
    # 空内容 / 非字符串不炸
    assert _estimate_tokens([{"role": "tool", "content": ""}]) == 0
    assert _estimate_tokens([{"role": "tool", "content": None}]) == 0


def test_materialize_keeps_head_and_tail(monkeypatch) -> None:
    """超预算的纯文本结果：保头 + 保尾，中间省略，且给出续读指引。"""
    monkeypatch.setenv("EDITH_TOOL_RESULT_MAX_CHARS", "1000")
    raw = "HEAD" + "x" * 5000 + "TAIL"
    m = materialize_tool_result("sandbox_run_command", raw)
    assert m.truncated
    assert m.strategy == "head_tail"
    assert m.original_chars == len(raw)
    assert m.content.startswith("HEAD")
    assert m.content.endswith("TAIL")
    # 定型结果有界：正文 + 标记，不会再把 5000 字符原样塞进历史
    assert len(m.content) < len(raw)
    # 标记必须告诉模型「怎么拿回被省略的部分」，否则它会当成文件就这么多
    assert "工具结果已裁剪" in m.content
    assert "offset" in m.content
    assert "不要假设被省略的部分为空" in m.content

    # 未超预算：原样返回，不填充、不加标记
    small = materialize_tool_result("sandbox_read_file", "hello")
    assert small.strategy == "full"
    assert small.content == "hello"
    assert small.omitted_chars == 0


def test_materialize_json_keeps_head_only(monkeypatch) -> None:
    """JSON 结果只保留开头：尾部是数据末尾 + 闭合括号，拼接后语义反而失真。"""
    monkeypatch.setenv("EDITH_TOOL_RESULT_MAX_CHARS", "500")
    raw = json.dumps({"path": "a.py", "content": "y" * 3000}, ensure_ascii=False)
    m = materialize_tool_result("mcp__fs__read", raw)
    assert m.strategy == "json_head"
    assert m.content.startswith('{"path"')
    assert not m.content.endswith("}")


def test_materialize_error_uses_tighter_budget(monkeypatch) -> None:
    """错误结果预算更小，但同样保头保尾（traceback 的关键结论常在最末行）。"""
    monkeypatch.setenv("EDITH_TOOL_RESULT_MAX_CHARS", "5000")
    monkeypatch.setenv("EDITH_TOOL_RESULT_ERROR_MAX_CHARS", "300")
    raw = "Traceback:\n" + "z" * 2000 + "\nValueError: boom"
    m = materialize_tool_result("sandbox_run_command", raw, is_error=True)
    assert m.truncated
    assert len(m.content) < 1000
    assert m.content.endswith("ValueError: boom")


def test_materialize_is_pure_and_idempotent() -> None:
    """同一输入永远同一输出，且不修改入参。

    这是「历史不可变」的必要条件：定型是纯函数，重复调用（重试、续跑重放、
    缓存命中复用）都不会让同一条消息的内容发生漂移。
    """
    raw = "a" * 30000
    first = materialize_tool_result("sandbox_read_file", raw)
    second = materialize_tool_result("sandbox_read_file", raw)
    assert first == second
    assert raw == "a" * 30000  # 入参未被就地改写
    # 对已定型内容再定型：原样返回，不二次裁剪（否则标记里的「原 N 字符」会漂移）
    again = materialize_tool_result("sandbox_read_file", first.content)
    assert again.strategy == "already_materialized"
    assert again.content == first.content


def test_materialize_json_skeleton_keeps_pagination_fields(monkeypatch) -> None:
    """只保留开头会丢尾部关键字段：骨架必须把顶层标量字段带出来。

    `next_cursor` / `has_more` / `total` 常常出现在 JSON 末尾，裁掉它们模型就
    不知道还有下一页，会直接宣称「已全部读取」。骨架按**值的类型**区分（标量全留、
    容器只报形状），不依赖字段名——换个工具、换套字段依然成立。
    """
    monkeypatch.setenv("EDITH_TOOL_RESULT_MAX_CHARS", "1200")
    raw = json.dumps(
        {
            "records": [{"i": i, "text": "x" * 20} for i in range(200)],
            "next_cursor": "abc123",
            "has_more": True,
            "total": 10000,
        },
        ensure_ascii=False,
    )
    m = materialize_tool_result("mcp__db__query", raw)
    assert m.strategy == "json_head"
    assert m.truncated
    # 尾部标量字段通过骨架保留（原始开头根本到不了这里）
    assert "abc123" in m.content
    assert "has_more" in m.content
    assert "10000" in m.content
    # 必须明确告知「这是片段」，不能让模型当成完整结果
    assert "被截断的 JSON 片段" in m.content
    # 容器只报形状，不搬内容
    assert "200 项，正文已省略" in m.content


def test_materialize_not_fooled_by_mark_in_content(monkeypatch) -> None:
    """读到含定型标记的文件时不能被误判成「已定型」而跳过裁剪。

    最典型的场景就是读这个模块自己的源码。所以幂等判定除了匹配标记，
    还要求长度刚好略超预算（定型输出的固有特征）。
    """
    monkeypatch.setenv("EDITH_TOOL_RESULT_MAX_CHARS", "500")
    raw = "def f():\n    return '工具结果已裁剪 [v1]'\n" + "x" * 5000
    m = materialize_tool_result("sandbox_read_file", raw)
    assert m.truncated
    assert m.strategy == "head_tail"


def test_count_oversized_flags_bypassing_paths(monkeypatch) -> None:
    """只读审计：正常路径恒为 0；有人绕过定型时能被数出来（但不改写）。"""
    monkeypatch.setenv("EDITH_TOOL_RESULT_MAX_CHARS", "100")
    messages = [
        {"role": "tool", "content": materialize_tool_result("x", "q" * 1000).content},
        {"role": "assistant", "content": "z" * 5000},
    ]
    assert count_oversized_tool_results(messages) == 0
    messages.append({"role": "tool", "content": "q" * 1000})  # 假设的绕过路径
    assert count_oversized_tool_results(messages) == 1
    assert len(messages[-1]["content"]) == 1000  # 审计不改写


# ---- 五、读取效率（B3 大文件按行读 / B4 保首保尾）----


def test_read_file_slice_small_vs_large() -> None:
    from edith_backend.internal.sandbox.tools import (
        _LARGE_FILE_BYTES,
        _read_file_slice,
    )

    class FakeFiles:
        def __init__(self, size: int) -> None:
            self._size = size

        async def get_info(self, path: str):
            return SimpleNamespace(size=self._size)

        async def read(self, path: str) -> str:
            return "small content\nline2"

    class FakeCommands:
        def __init__(self) -> None:
            self.calls: list[str] = []
            self.timeouts: list[float | None] = []

        async def run(self, cmd: str, **kwargs):  # noqa: ANN003
            self.calls.append(cmd)
            self.timeouts.append(kwargs.get("timeout"))
            if cmd.startswith("wc"):
                return SimpleNamespace(stdout="1000\n")
            return SimpleNamespace(
                stdout="".join(f"L{i}\n" for i in range(11, 21))
            )

    async def run() -> None:
        # 小文件：直读切片，不走命令
        cmds = FakeCommands()
        sb = SimpleNamespace(files=FakeFiles(100), commands=cmds)
        lines, total, end = await _read_file_slice(sb, "/x.py", 1, 200)
        assert total == 2
        assert lines == ["small content", "line2"]
        assert cmds.calls == []

        # 大文件：sed 按行读 + wc 数行
        cmds = FakeCommands()
        sb = SimpleNamespace(files=FakeFiles(_LARGE_FILE_BYTES + 1), commands=cmds)
        lines, total, end = await _read_file_slice(sb, "/big.log", 11, 10)
        assert total == 1000
        assert len(lines) == 10
        assert end == 20
        assert any("wc -l" in c for c in cmds.calls)
        assert any("sed -n" in c for c in cmds.calls)
        # 内部探测命令也必须带超时上限（不传就是无限等待）
        assert cmds.timeouts and all(t == 30.0 for t in cmds.timeouts)

    asyncio.run(run())


def test_shorten_head_and_tail() -> None:
    from edith_backend.internal.sandbox.tools import _shorten

    assert _shorten("ok") == ("ok", False)
    text = "A" * 100 + "B" * 100000 + "C" * 100
    out, truncated = _shorten(text)
    assert truncated is True
    assert out.startswith("A" * 100)  # 保首
    assert out.endswith("C" * 100)  # 保尾
    assert "中间省略" in out


def test_workspace_path_authorization() -> None:
    """D1：路径校验必须同时是授权校验——一个 session 只能访问自己的工作区。"""
    import pytest

    from edith_backend.internal.sandbox.workspace import workspace_path

    # 跨工作区 → PermissionError
    with pytest.raises(PermissionError):
        workspace_path("workspace/OTHER/x.py", allow_root=True, current_workspace_id="MINE")
    # 本工作区 / 共享目录 → 放行
    assert workspace_path(
        "workspace/MINE/x.py", True, "MINE"
    ).endswith("/workspace/MINE/x.py")
    assert workspace_path("uploads/a.txt", True, "MINE").endswith("/uploads/a.txt")
    # 没有工作区上下文 → 拒绝（这里曾经「不传就跳过校验」= fail-open：
    # 文件面板只拿得到 sessionId，任何一个会话都能拼出别的 workspace/{id}/ 路径）
    with pytest.raises(PermissionError):
        workspace_path("workspace/ANY/x.py", True)
    # 命名空间本身（缺 ID 段）→ 补全为当前工作区，而不是报「必须带 ID」
    assert workspace_path("workspace", True, "MINE").endswith("/workspace/MINE")
    # 格式校验不受影响
    for bad in ("/etc/passwd", "../x", "etc/x"):
        with pytest.raises(ValueError):
            workspace_path(bad, allow_root=False, current_workspace_id="MINE")


def test_path_fields_covers_all_file_tools() -> None:
    """新增文件类工具若忘记登记 _PATH_FIELDS，这里必须失败（防静默放行）。"""
    from edith_backend.internal.sandbox.tools import (
        _FILE_TOOLS,
        _PATH_FIELDS,
        _audit_digest,
        _scope_violation,
    )

    assert _FILE_TOOLS <= set(_PATH_FIELDS), f"漏登记: {_FILE_TOOLS - set(_PATH_FIELDS)}"
    # 越权检测覆盖 path 与 move 的 from/to
    assert _scope_violation("sandbox_read_file", {"path": "workspace/OTHER/x"}, "MINE")
    assert _scope_violation(
        "sandbox_move_path", {"from": "workspace/MINE/a", "to": "workspace/OTHER/b"}, "MINE"
    )
    assert not _scope_violation("sandbox_read_file", {"path": "workspace/MINE/x"}, "MINE")
    # 审计摘要不得包含文件正文
    digest = _audit_digest({"path": "a.py", "content": "x" * 5000})
    assert "<5000 chars>" in digest
    assert "xxxx" not in digest


def test_workspace_lanes_mutual_exclusion() -> None:
    """乙方案：同一工作区同一时刻只允许一个会话；同会话可重入；释放后他人可用。"""
    from edith_backend.internal.agentrun.workspace_lanes import WorkspaceLanes

    lanes = WorkspaceLanes()
    assert lanes.acquire("u1", "w1", "s1") is True
    # 其他会话被拒
    assert lanes.acquire("u1", "w1", "s2") is False
    assert lanes.holder("u1", "w1") == "s1"
    # 同会话可重入（幂等）
    assert lanes.acquire("u1", "w1", "s1") is True
    # 释放后他人可用
    lanes.release("u1", "w1", "s1")
    assert lanes.holder("u1", "w1") is None
    assert lanes.acquire("u1", "w1", "s2") is True
    # 释放别人的租约是 no-op
    lanes.release("u1", "w1", "s1")
    assert lanes.holder("u1", "w1") == "s2"
    # 不同工作区互不影响
    assert lanes.acquire("u1", "w2", "s1") is True


def test_sensitive_path_violation() -> None:
    """P2-6：文件工具对 .git/.env/私钥/凭据文件一律拒绝；普通文件与 .pub 放行。"""

    from edith_backend.internal.sandbox.tools import _sensitive_path_violation

    # 命中敏感段
    for path in (".git", ".git/config", "workspace/w1/.git", "app/.env",
                 "app/.env.local", ".ssh/id_rsa", "credentials.json",
                 "workspace/w1/id_ed25519"):
        assert _sensitive_path_violation("sandbox_read_file", {"path": path}), path
    # move 的 from/to 都覆盖
    assert _sensitive_path_violation(
        "sandbox_move_path", {"from": "a", "to": "b/.env"}
    ) == ".env"
    # 放行：普通文件、公钥、含 git 字样的正常目录名
    for path in ("docs/report.md", "id_rsa.pub", "my-git-project/main.py",
                 "workspace/w1/env.py", "credentials.go"):
        assert _sensitive_path_violation("sandbox_read_file", {"path": path}) == "", path


def test_run_command_rejects_git() -> None:
    """P2-5：run_command 不再直接执行 git，引导模型走 git 工具（防白名单绕过）。"""

    import asyncio
    from types import SimpleNamespace

    from edith_backend.internal.sandbox.tools import SandboxToolSet

    class FakeCommands:
        def __init__(self) -> None:
            self.called: list[str] = []

        async def run(self, cmd: str, **kwargs: object) -> SimpleNamespace:
            self.called.append(cmd)
            return SimpleNamespace(exit_code=0, stdout="", stderr="", error=None)

    async def go() -> None:
        ts = SandboxToolSet(None)
        cmds = FakeCommands()
        sandbox = SimpleNamespace(commands=cmds)
        for cmd in ("git", "git status", "/usr/bin/git"):
            r = await ts._op_sandbox_run_command(sandbox, {"command": cmd})
            assert r["kind"] == "command_error" and r["retryable"] is True, cmd
            assert "git 工具" in r["suggestion"], r
        # git 全部被拦截，未到达执行层
        assert cmds.called == [], cmds.called
        # 非 git 命令正常执行
        await ts._op_sandbox_run_command(sandbox, {"command": "echo", "args": ["hi"]})
        assert cmds.called == ["echo hi"], cmds.called

    asyncio.run(go())


def test_git_credentials_roundtrip() -> None:
    """M3a：Git 凭据存取——混淆落盘（非明文）、可覆盖、可删除、拒绝非法输入。"""

    import asyncio

    import aiosqlite
    import pytest

    from edith_backend.internal.userconfig.gitcredentials import GitCredentials
    from edith_backend.internal.userconfig.schema import create_schema

    async def go() -> None:
        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await create_schema(db)
        creds = GitCredentials(db)

        assert await creds.list_connected("u1") == []
        await creds.save("u1", "github", "ghp_secret123")
        assert await creds.list_connected("u1") == ["github"]
        assert await creds.load_token("u1", "github") == "ghp_secret123"

        # 落盘必须是系统密钥保护的密文（v2），不含明文。
        # v1 是历史异或混淆：只保留读取兼容，新写入不再产生它。
        cursor = await db.execute("SELECT token FROM user_git_credentials")
        row = await cursor.fetchone()
        assert row["token"].startswith("enc:v2:")
        assert "ghp_secret123" not in row["token"]

        # 覆盖与隔离（不同用户互不可见）
        await creds.save("u1", "github", "ghp_new")
        assert await creds.load_token("u1", "github") == "ghp_new"
        assert await creds.load_token("u2", "github") is None

        # 删除
        assert await creds.delete("u1", "github") is True
        assert await creds.list_connected("u1") == []
        assert await creds.load_token("u1", "github") is None

        # 非法输入
        with pytest.raises(ValueError):
            await creds.save("u1", "gitlab", "x")  # 不支持的 provider
        with pytest.raises(ValueError):
            await creds.save("u1", "github", "   ")  # 空 token

        await db.close()

    asyncio.run(go())
