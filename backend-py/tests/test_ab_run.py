"""A/B 运行器（`scripts/ab_run.py`）的判定逻辑。

只钉两件会直接影响"要不要重跑"的事：

1. **trace 终态轮询**：SSE 的结束方式（收到终态事件 / 被对端关掉 / 本地超时）都
   不等于任务结束，结论必须以库里的 `traces.status` 为准。轮询不到终态时要如实
   报告 `timeout:<状态>`，不能当成成功。
2. **失败归类**：配额用尽和任务逻辑出错都会让 `status=error`，但处置完全相反——
   前者重跑一百次也一样，后者值得看 trace。`traces.end_reason` 在模型调用阶段
   失败时是 NULL，所以只能从日志原文归类。
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

ab = pytest.importorskip("ab_run")


@pytest.mark.parametrize(
    ("status", "event", "log", "expected"),
    [
        ("ok", "run.completed", "", "ok"),
        # 配额用尽：日志里同时有 403 和 quota，必须归到配额（可执行结论不同）
        (
            "error",
            "no-terminal-event",
            "PermissionDeniedError: Error code: 403 - Free quota exhausted",
            "provider_quota_exhausted",
        ),
        ("error", "run.error", "Error code: 401 invalid_api_key", "provider_auth_failed"),
        (
            "error",
            "run.error",
            "invalid_request: provider key not found: local-user/minimax",
            "provider_key_missing",
        ),
        ("error", "run.error", "PermissionDeniedError: Error code: 403", "provider_forbidden"),
        # 本地止损：这是"客户端不看了"，不是任务失败
        ("running", "client-timeout", "", "run_timeout"),
        ("error", "run.error", "boom", "run_error"),
        # 没到终态：既不能说成功，也不能当普通失败
        ("running", "no-terminal-event", "", "trace_not_final"),
    ],
)
def test_outcome_classification(
    status: str, event: str, log: str, expected: str, tmp_path: Path
) -> None:
    log_path = tmp_path / "backend.log"
    log_path.write_text(log, encoding="utf-8")
    assert ab._classify_outcome(status, event, log_path) == expected


def _make_trace_db(path: Path, status: str) -> None:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE traces (request_id TEXT PRIMARY KEY, status TEXT)")
    conn.execute("INSERT INTO traces VALUES ('r1', ?)", (status,))
    conn.commit()
    conn.close()


def test_wait_trace_final_returns_terminal_status(tmp_path: Path) -> None:
    db = tmp_path / "edith-v2.db"
    _make_trace_db(db, "ok")
    assert ab._wait_trace_final(db, "r1", timeout=1.0) == "ok"


def test_wait_trace_final_reports_timeout_instead_of_pretending(tmp_path: Path) -> None:
    """卡在 running 时必须返回 timeout:running——假装成功会把僵尸行算成结果。"""
    db = tmp_path / "edith-v2.db"
    _make_trace_db(db, "running")
    assert ab._wait_trace_final(db, "r1", timeout=0.3) == "timeout:running"


def test_wait_trace_final_handles_missing_row(tmp_path: Path) -> None:
    """请求被网关拒掉时没有 trace 行；不能抛，也不能当成功。"""
    db = tmp_path / "edith-v2.db"
    _make_trace_db(db, "ok")
    assert ab._wait_trace_final(db, "nope", timeout=0.2) == "timeout:unknown"


# ── 启动前条件校验 ──────────────────────────────────────────────


def _tree(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def test_manifest_detects_content_change(tmp_path: Path) -> None:
    """SHA256 清单必须对内容敏感——只比文件名/大小，改一个字符就看不出来。"""
    a = _tree(tmp_path / "a", {"x.py": "alpha", "sub/y.py": "beta"})
    b = _tree(tmp_path / "b", {"x.py": "alpha", "sub/y.py": "beta"})
    assert ab._manifest(a) == ab._manifest(b)

    (b / "sub" / "y.py").write_text("betA", encoding="utf-8")  # 同一长度，只改大小写
    assert ab._manifest(a) != ab._manifest(b)


def test_preflight_accepts_valid_pair(tmp_path: Path, capsys) -> None:
    a = _tree(tmp_path / "a", {"x.py": "same"})
    b = _tree(tmp_path / "b", {"x.py": "same"})
    conditions = ab._preflight(
        [("A", a, ["sandbox_grep"]), ("B", b, [])], tmp_path / "data", "m1"
    )
    assert conditions["snapshots"]["A"]["digest"] == conditions["snapshots"]["B"]["digest"]
    assert conditions["tools_disabled"] == {"A": ["sandbox_grep"], "B": []}
    assert conditions["memory"]["EDITH_MEMORY_INJECT_ENABLED"] == "0"


def test_preflight_rejects_snapshot_mismatch(tmp_path: Path) -> None:
    a = _tree(tmp_path / "a", {"x.py": "same"})
    b = _tree(tmp_path / "b", {"x.py": "different"})
    with pytest.raises(SystemExit, match="快照内容不一致"):
        ab._preflight([("A", a, ["sandbox_grep"]), ("B", b, [])], tmp_path / "d", "")


def test_preflight_rejects_extra_disabled_tool(tmp_path: Path) -> None:
    """A 组多摘一个工具，就不止"是否提供 sandbox_grep"这一个变量了。"""
    a = _tree(tmp_path / "a", {"x.py": "same"})
    b = _tree(tmp_path / "b", {"x.py": "same"})
    with pytest.raises(SystemExit, match="sandbox_grep"):
        ab._preflight(
            [("A", a, ["sandbox_grep", "run_shell"]), ("B", b, [])], tmp_path / "d", ""
        )


def test_preflight_rejects_missing_snapshot(tmp_path: Path) -> None:
    b = _tree(tmp_path / "b", {"x.py": "same"})
    with pytest.raises(SystemExit, match="不存在"):
        ab._preflight([("A", tmp_path / "a", ["sandbox_grep"]), ("B", b, [])], tmp_path / "d", "")


def test_outcome_prefers_db_error_text(tmp_path: Path) -> None:
    """日志轮转/丢失时，库里的 error_message 仍能归类——它是异常原文的正式副本。"""
    missing = tmp_path / "no-such.log"
    assert (
        ab._classify_outcome(
            "error", "run.error", missing,
            "PermissionDeniedError Error code: 403 - Free quota exhausted",
        )
        == "provider_quota_exhausted"
    )


def test_failed_models_reads_fallback_evidence(tmp_path: Path) -> None:
    """`traces.model_id` 只记请求模型；是否 fallback 只能从这行日志看出来。"""
    log = tmp_path / "backend.log"
    log.write_text(
        "WARNING model call failed model=custom.model:aaa attempt=1/2 error=403\n"
        "WARNING model call failed model=custom.model:aaa attempt=2/2 error=403\n",
        encoding="utf-8",
    )
    assert ab._failed_models(log) == ["custom.model:aaa"]
    assert ab._failed_models(tmp_path / "none.log") == []


def test_trace_row_missing_db_is_empty(tmp_path: Path) -> None:
    assert ab._trace_row(tmp_path / "none.db", "r1") == {}


def test_recheck_snapshots_accepts_unchanged(tmp_path: Path, capsys) -> None:
    root = _tree(tmp_path / "a", {"x.py": "same"})
    files, digest = ab._manifest(root)
    snapshots = {"A": {"path": str(root), "files": files, "digest": digest}}
    ab._recheck_snapshots(snapshots)  # 不抛即可
    assert "复核通过" in capsys.readouterr().out


def test_recheck_snapshots_refuses_after_change(tmp_path: Path) -> None:
    """A 组跑完到 B 组启动之间快照被改：必须在 B 启动前拦下。"""
    root = _tree(tmp_path / "a", {"x.py": "same"})
    files, digest = ab._manifest(root)
    snapshots = {"A": {"path": str(root), "files": files, "digest": digest}}
    (root / "x.py").write_text("changed", encoding="utf-8")
    with pytest.raises(SystemExit, match="快照已变化"):
        ab._recheck_snapshots(snapshots)


def test_sse_parser_handles_data_only_frames() -> None:
    """本项目的 SSE 只有 `data: {json}`，没有 `event:` 行——按标准 SSE 解析会全落空。"""
    assert ab._parse_sse_event('data: {"type": "run.completed", "seq": 3}') == "run.completed"
    assert ab._parse_sse_event('data: {"type":"token"}') == "token"
    # 标准写法也认，便于以后换实现
    assert ab._parse_sse_event("event: run.error") == "run.error"
    assert ab._parse_sse_event("") == ""
    assert ab._parse_sse_event(": heartbeat") == ""
    assert ab._parse_sse_event("data: not-json") == ""
    assert ab._parse_sse_event('data: {"seq": 1}') == ""
