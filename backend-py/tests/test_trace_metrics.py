"""A/B 指标脚本（`scripts/trace_metrics.py`）的口径回归。

这些断言守的是**统计口径**，不是脚本"能跑"：口径错了会得出反向结论，
而且错得很像真的——比如把 `cmd | grep` 算成"该被 sandbox_grep 替代的检索"，
B 组就会被判成"用了新工具但 grep 没少"。所以每条分类都钉死在这里。

一条硬规则：分母只算**能替代的**动作。管道里的 grep 过滤的是运行时输出，
`sandbox_grep` 搜的是文件，两者不可互换。
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

tm = pytest.importorskip("trace_metrics")


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        # 读文件：新工具能替代
        ('grep -n "DB\\." src/20_data.js', "grep_source"),
        ('grep -rn "ssao" src/ --include=*.js', "grep_source"),
        ('grep -rn "A\\|B" src/', "grep_source"),  # `\|` 是正则转义，不是管道
        ("rg -n TODO src/", "grep_source"),
        # 过滤输出：新工具替代不了，不得计入替代率分母
        ('node cdp.mjs 2>&1 | grep -E "glError"', "grep_pipe"),
        ('node cdp.mjs 2>&1 | tail -2 | grep -q ok', "grep_pipe"),
        # `;` / `&&` 之后是新命令，不是管道下游
        ('grep -n a f.js | head -5; grep -n b g.js', "grep_source"),
        ('grep -n a f.js && grep -n b g.js', "grep_source"),
        # sed：`-n` 取区间算检索；`s///` 是改写，不算
        ("sed -n '240,243p' src/04_renderer.js", "sed_n_source"),
        ("node x.mjs | sed -n '/a/,/b/p'", "sed_n_pipe"),
        ("sed 's/a/b/' src/x.js", "other"),
        # 入参摘要被截断后带 JSON 包装前缀，仍要认出读文件型 grep
        ('{"command": "grep -n \\"window\\" src/22_main.js | head -30', "grep_source"),
    ],
)
def test_command_classification(command: str, expected: str) -> None:
    assert tm._classify(command) == expected


def _make_db(path: Path) -> None:
    """建一份最小库：只含指标用到的列（列名必须与真实表一致）。"""
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE traces (
            request_id TEXT PRIMARY KEY, session_id TEXT, started_at TEXT,
            status TEXT, end_reason TEXT, total_tokens INTEGER,
            tools_called INTEGER, duration_ms INTEGER
        );
        CREATE TABLE trace_steps (
            id INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT, seq INTEGER,
            name TEXT, duration_ms REAL, metadata TEXT, input_digest TEXT
        );
        """
    )
    conn.execute(
        "INSERT INTO traces VALUES ('a1','sess-a','2026-12-12T10:00:00',"
        "'ok','completed',1000,3,60000)"
    )
    conn.execute(
        "INSERT INTO traces VALUES ('b1','sess-b','2026-12-12T11:00:00',"
        "'ok','completed',900,4,30000)"
    )
    steps = [
        # A 组：3 次 shell，其中 2 条读文件型 grep；无 spawn 字段（旧 trace）
        ("a1", 1, "run_shell", 30000.0, None, '{"command": "grep -n a f.js"}'),
        ("a1", 2, "run_shell", 30000.0, None, '{"command": "node x | grep -E b"}'),
        ("a1", 3, "run_shell", 0.0, None, '{"command": "grep -n c g.js"}'),
        # B 组：1 次 shell + 2 次 sandbox_grep；带 spawn 计数
        ("b1", 1, "run_shell", 20000.0, '{"shell_spawns": 1, "isolation_backend": "asrt"}',
         '{"command": "ls"}'),
        ("b1", 2, "sandbox_grep", 10.0, '{"isolation_backend": "asrt"}',
         '{"pattern": "x", "path": "work"}'),
        ("b1", 3, "sandbox_grep", 8.0, '{"isolation_backend": "asrt"}',
         '{"pattern": "y", "path": "work"}'),
    ]
    conn.executemany(
        "INSERT INTO trace_steps (request_id, seq, name, duration_ms, metadata, input_digest)"
        " VALUES (?,?,?,?,?,?)",
        steps,
    )
    conn.commit()
    conn.close()


@pytest.fixture
def metrics(tmp_path: Path) -> tuple[dict, dict]:
    db = tmp_path / "trace.db"
    _make_db(db)
    conn = tm._connect(db)
    try:
        a = tm.collect(conn, sessions=["sess-a"], request_ids=[], since=None)
        b = tm.collect(conn, sessions=["sess-b"], request_ids=[], since=None)
    finally:
        conn.close()
    return a, b


def test_collect_counts_shell_and_classifies(metrics: tuple[dict, dict]) -> None:
    a, _ = metrics
    assert a["shell"]["commands"] == 3
    assert a["search"]["grep_source_calls"] == 2
    assert a["search"]["grep_pipe_calls"] == 1
    # 没有 sandbox_grep：替代率是 0.0（有搜索动作但全是 shell），不是 None
    assert a["search"]["replacement_rate"] == 0.0


def test_replacement_rate_ignores_pipe_greps(metrics: tuple[dict, dict]) -> None:
    _, b = metrics
    # 分母 = 2 次 sandbox_grep + 0 条读文件型 grep；管道 grep 不在分母里
    assert b["search"]["replacement_rate"] == 1.0
    assert b["shell"]["spawns"] == 1
    assert b["backends"] == {"asrt": 3}


def test_markdown_flags_fake_success(metrics: tuple[dict, dict]) -> None:
    a, b = metrics
    text = tm.markdown(a, b)
    assert "| sandbox_grep 次数 | 0 | 2 |" in text
    # B 组启动次数没比 A 组少（1 >= 0 不成立，A 组是 0）——这里验的是另一条：
    # A 组缺 isolation_backend 时必须提示"不可比"，而不是默认通过。
    assert "缺少 `isolation_backend`" in text
    assert "人工填写" in text
