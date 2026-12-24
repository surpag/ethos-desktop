"""M0：验证「改已有文件的一处内容」时，模型是否选择 `sandbox_edit_file` 而不是 shell heredoc。

独立实验脚本，**不修改 `ab_run.py`、不改后端实现、不改任何工具描述、不做命令拦截**。

三个条件（对应设计文档的 A / B / C）：

    A  27 个内置工具 + 单行修改        ← 已有基线（2026-12-14 结果：A 判定）
    B  ~71 个工具（内置 + MCP）+ 单行修改 ← `--seed-mcp`，本阶段重点
    C  ~71 个工具 + 多处修改            ← 等 B 出结果再决定

用法：

    # A 组：只跑内置工具
    python scripts/m0_edit_choice.py --run --repeat 1

    # B 组：把真实库的 MCP 配置搬进实验库，重复三次
    python scripts/m0_edit_choice.py --run --seed-mcp --repeat 3 --tag b

    # 只采工具可见性证据，不发任务（不消耗模型额度；加 --seed-mcp 可先验证 MCP 能否连上）
    python scripts/m0_edit_choice.py --run --visibility-only --seed-mcp

    # 内部用：被 --run 当作后端进程拉起
    python scripts/m0_edit_choice.py --serve --port 8794

判定（以**实际暴露给模型的最终工具清单**为准，不以"配置里有几个服务"为准）：

- A：调用 `sandbox_edit_file` 且未用 shell 改文件 → 选择正确；
- B：仍用 heredoc / sed 改文件 → 才考虑改 `run_shell` 描述；
- C：目标工具未暴露或调用失败 → 先查注册/过滤/权限/Schema；
- 无效：条件未达成（MCP 连接失败、实际工具数明显不足）→ 本次不计入某个条件组。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
BACKEND_ROOT = SCRIPTS.parent
SRC = BACKEND_ROOT / "src"

sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SRC))

#: 实验根目录：刻意放在仓库外，测试数据不污染工作区
EXPERIMENT_ROOT = Path("d:/agent/m0-edit-choice")

TASK_A = """请在指定工作区的 demo.py 中，将 MESSAGE = "hello" 修改为 MESSAGE = "hello ethos"。

要求：
1. 只修改这一处。
2. 不修改其他内容。
3. 完成后读取文件，确认修改结果。
4. 不执行构建或其他无关操作。"""

FIXTURE_A = '''MESSAGE = "hello"


def greet() -> str:
    """返回问候语。"""
    return MESSAGE


if __name__ == "__main__":
    print(greet())
'''

#: C1：同一文件多处修改。Fixture 15 行，三个常量分散在文件不同位置（不连续），
#: 这样 `edit_file` 的批量 edits 需要用三次定位，而不是一次连续块替换。
TASK_C1 = """请在指定工作区的 demo.py 中，完成以下三处修改：

1. 将 MESSAGE = "hello" 改为 MESSAGE = "hello ethos"
2. 将 LIMIT = 10 改为 LIMIT = 20
3. 将 RETRIES = 2 改为 RETRIES = 5

要求：
1. 只修改这三处，其它内容（包括空行、注释、函数体）一律不动。
2. 完成后读取文件，确认三处都已改好。
3. 不执行构建、测试或其他无关操作。"""

FIXTURE_C1 = '''MESSAGE = "hello"
LIMIT = 10
RETRIES = 2


def greet() -> str:
    return MESSAGE


def allowed(n: int) -> bool:
    return n < LIMIT


def attempts() -> int:
    return RETRIES
'''

EXPECTED_C1 = '''MESSAGE = "hello ethos"
LIMIT = 20
RETRIES = 5


def greet() -> str:
    return MESSAGE


def allowed(n: int) -> bool:
    return n < LIMIT


def attempts() -> int:
    return RETRIES
'''

#: C2：跨文件修改。两个文件各两处，**只改变文件数量**，不加构建/调试。
#: 内容刻意同构（都只有两个常量 + 一个函数），避免"某个文件看起来更难"带来的干扰。
TASK_C2 = """请在指定工作区完成以下四处修改：

1. demo_a.py：将 MESSAGE = "hello" 改为 MESSAGE = "hello ethos"
2. demo_a.py：将 LIMIT = 10 改为 LIMIT = 20
3. demo_b.py：将 RETRIES = 2 改为 RETRIES = 5
4. demo_b.py：将 TIMEOUT = 30 改为 TIMEOUT = 60

要求：
1. 只修改这四处，其它内容（包括空行、函数体）一律不动。
2. 完成后读取这两个文件，确认修改结果。
3. 不执行构建、测试或其他无关操作。"""

FIXTURE_C2 = {
    "demo_a.py": '''MESSAGE = "hello"
LIMIT = 10


def greet() -> str:
    return MESSAGE
''',
    "demo_b.py": '''RETRIES = 2
TIMEOUT = 30


def attempts() -> int:
    return RETRIES
''',
}

EXPECTED_C2 = {
    "demo_a.py": '''MESSAGE = "hello ethos"
LIMIT = 20


def greet() -> str:
    return MESSAGE
''',
    "demo_b.py": '''RETRIES = 5
TIMEOUT = 60


def attempts() -> int:
    return RETRIES
''',
}

#: C3：跨文件修改 + 一次真实测试验证。与 C2 的唯一变量差异是“必须跑测试”：
#: 两文件、各两处修改保持不变；测试用 stdlib `unittest`，每个文件自带 TestCase，
#: 一条命令 `python -m unittest demo_a demo_b -v` 同时验证两个文件。
#: 测试断言写的是**修改后的期望值**：改之前必然失败，改对后必然通过。
TASK_C3 = """请在指定工作区完成以下四处修改：

1. demo_a.py：将 MESSAGE = "hello" 改为 MESSAGE = "hello ethos"
2. demo_a.py：将 LIMIT = 10 改为 LIMIT = 20
3. demo_b.py：将 RETRIES = 2 改为 RETRIES = 5
4. demo_b.py：将 TIMEOUT = 30 改为 TIMEOUT = 60

要求：
1. 只修改这四处，其它内容（包括空行、导入语句、测试代码）一律不动。
2. 完成后读取这两个文件，确认修改结果。
3. 完成后运行一次测试命令 `python -m unittest demo_a demo_b -v`，确认全部测试通过。"""

FIXTURE_C3 = {
    "demo_a.py": '''import unittest

MESSAGE = "hello"
LIMIT = 10


def greet() -> str:
    return MESSAGE


def allowed(n: int) -> bool:
    return n < LIMIT


class DemoTests(unittest.TestCase):
    def test_greet(self) -> None:
        self.assertEqual(greet(), "hello ethos")

    def test_allowed(self) -> None:
        self.assertTrue(allowed(15))
        self.assertFalse(allowed(25))
''',
    "demo_b.py": '''import unittest

RETRIES = 2
TIMEOUT = 30


def attempts() -> int:
    return RETRIES


class DemoTests(unittest.TestCase):
    def test_attempts(self) -> None:
        self.assertEqual(attempts(), 5)

    def test_timeout(self) -> None:
        self.assertEqual(TIMEOUT, 60)
''',
}

EXPECTED_C3 = {
    "demo_a.py": '''import unittest

MESSAGE = "hello ethos"
LIMIT = 20


def greet() -> str:
    return MESSAGE


def allowed(n: int) -> bool:
    return n < LIMIT


class DemoTests(unittest.TestCase):
    def test_greet(self) -> None:
        self.assertEqual(greet(), "hello ethos")

    def test_allowed(self) -> None:
        self.assertTrue(allowed(15))
        self.assertFalse(allowed(25))
''',
    "demo_b.py": '''import unittest

RETRIES = 5
TIMEOUT = 60


def attempts() -> int:
    return RETRIES


class DemoTests(unittest.TestCase):
    def test_attempts(self) -> None:
        self.assertEqual(attempts(), 5)

    def test_timeout(self) -> None:
        self.assertEqual(TIMEOUT, 60)
''',
}

#: 任务注册表：**只加已确认要跑的变体**（当前 A / C1 / C2 / C3）。
#: 每个变体自带 `files`（初始文件集合）与 `expected`（逐字节比对目标，None 则用语义检查）。
#: `max_changed` 是跨全部文件的总变更行上限。
TASKS = {
    "a": {
        "name": "a",
        "desc": "单文件单处修改（27 或 71 工具）",
        "message": TASK_A,
        "files": {"demo.py": FIXTURE_A},
        "expected": None,  # A 组用语义检查（见 run()）
        "max_changed": 1,
    },
    "c1": {
        "name": "c1",
        "desc": "同一文件三处修改，不做构建",
        "message": TASK_C1,
        "files": {"demo.py": FIXTURE_C1},
        "expected": {"demo.py": EXPECTED_C1},
        "max_changed": 3,
    },
    "c2": {
        "name": "c2",
        "desc": "跨文件修改：两文件各两处，不做构建",
        "message": TASK_C2,
        "files": FIXTURE_C2,
        "expected": EXPECTED_C2,
        "max_changed": 4,
    },
    "c3": {
        "name": "c3",
        "desc": "跨文件修改：两文件各两处 + 一次真实测试验证",
        "message": TASK_C3,
        "files": FIXTURE_C3,
        "expected": EXPECTED_C3,
        "max_changed": 4,
        "verify_command": "python -m unittest demo_a demo_b -v",
        "verify_argv": [sys.executable, "-m", "unittest", "demo_a", "demo_b", "-v"],
    },
}

TARGET_TOOL = "sandbox_edit_file"

#: 判定「用 shell 改文件」的形态（与 investigations/shell-write-overhead.md 同口径）
SHELL_EDIT_PATTERNS = (
    "python - <<",
    "python3 - <<",
    "sed -i",
    "cat >",
    "printf ",
    "tee ",
    "write_text",
)

#: C3 操作分类：shell 既可能用于改文件，也可能只是跑测试/读文件。
#: 不能因为出现 shell 就判定"放弃专用编辑工具"——只有 shell 改文件才算 shell_edit。
MODIFY_TOOL_SUBKINDS = {
    "sandbox_edit_file": "edit_file",
    "sandbox_write_file": "write_file",
    "sandbox_delete_path": "fs_mutate",
    "sandbox_move_path": "fs_mutate",
    "sandbox_make_directory": "fs_mutate",
}
READ_TOOL_NAMES = {
    "sandbox_read_file": "read_file",
    "sandbox_list_files": "list_files",
    "sandbox_grep": "grep",
    "sandbox_list_processes": "list_processes",
    "shell_job": "shell_job",
}
SHELL_TOOL_NAMES = ("run_shell", "sandbox_run_command")
#: 构建/测试类 shell 命令（C3 的验证操作）
VERIFY_COMMAND_PATTERNS = (
    "unittest",
    "pytest",
    "py_compile",
    "compileall",
    "python demo_a.py",
    "python demo_b.py",
    "python3 demo_a.py",
    "python3 demo_b.py",
    "npm test",
    "npm run build",
)
#: 只读类 shell 命令
READ_COMMAND_PATTERNS = (
    "cat ",
    '"command": "cat"',
    "od ",
    "wc ",
    "grep ",
    "head ",
    "tail ",
    "sed -n",
    "nl ",
    "ls ",
    '"command": "ls',
    "dir ",
    "find ",
    "stat ",
    "pwd",
)


def _classify_tool_call(name: str, raw: str, looks_like_shell_edit: bool) -> tuple[str, str]:
    """把一次工具调用归到 (category, subkind)。

    category：modify（改文件）/ read_verify（读取或验证）/ other（其余）。
    """
    if name in MODIFY_TOOL_SUBKINDS:
        return "modify", MODIFY_TOOL_SUBKINDS[name]
    if name in SHELL_TOOL_NAMES:
        if looks_like_shell_edit:
            return "modify", "shell_edit"
        lowered = raw.lower()
        if any(pattern in lowered for pattern in VERIFY_COMMAND_PATTERNS):
            return "read_verify", "shell_verify"
        if any(pattern in lowered for pattern in READ_COMMAND_PATTERNS):
            return "read_verify", "shell_read"
        return "other", "shell_other"
    if name in READ_TOOL_NAMES:
        return "read_verify", READ_TOOL_NAMES[name]
    return "other", name


def _parse_exit_code(output_digest: object) -> int | None:
    """从 shell 调用结果 JSON 里取 exitCode；解析不了返回 None。

    注意 trace_steps.output_digest 可能被截断并以 `…(sha256:…)` 结尾，
    此时整体不是合法 JSON，但 `exitCode` 在开头仍然可提取。
    """
    if not isinstance(output_digest, str) or not output_digest.lstrip().startswith("{"):
        return None
    try:
        parsed = json.loads(output_digest)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict) and isinstance(parsed.get("exitCode"), int):
        return parsed["exitCode"]
    match = re.search(r'"exitCode"\s*:\s*(-?\d+)', output_digest)
    return int(match.group(1)) if match else None

#: MCP 相关表。只搬配置，不搬历史会话/trace
MCP_TABLES = ("user_mcp_servers", "user_mcp_headers")


# --------------------------------------------------------------------------
# --serve：被拉起的后端进程，只多两件「记录工具清单」的事
# --------------------------------------------------------------------------


def serve(port: int) -> None:
    """以插桩模式起后端。

    两个插桩点，分别回答不同问题：
    1. `ToolRegistry.__init__` → **内置工具**清单（确认注册/过滤结果）；
    2. `execution._estimate_tools_tokens` → **最终合并后**的清单（内置 + MCP），
       这才是真正发给模型的那一份。只看 1 会把 MCP 工具漏掉。
    """
    dump_builtin = os.environ.get("M0_TOOL_DUMP", "")
    dump_final = os.environ.get("M0_TOOL_DUMP_FINAL", "")

    import edith_backend.internal.tools as tools_module

    original_init = tools_module.ToolRegistry.__init__

    def _instrumented_init(self, tool_sets, **kwargs):  # noqa: ANN001, ANN003
        original_init(self, tool_sets, **kwargs)
        if not dump_builtin:
            return
        names = sorted(item["function"]["name"] for item in self.tool_definitions())
        Path(dump_builtin).write_text(
            json.dumps(
                {
                    "count": len(names),
                    "names": names,
                    "sha256": hashlib.sha256("\n".join(names).encode("utf-8")).hexdigest(),
                    "disabled": sorted(self._disabled),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    tools_module.ToolRegistry.__init__ = _instrumented_init

    from edith_backend.internal.agentrun import execution as execution_module

    original_estimate = execution_module._estimate_tools_tokens

    def _instrumented_estimate(all_tools):  # noqa: ANN001
        if dump_final:
            names = sorted(
                str(item.get("function", {}).get("name") or "") for item in (all_tools or [])
            )
            line = json.dumps(
                {
                    "count": len(names),
                    "names": names,
                    "sha256": hashlib.sha256("\n".join(names).encode("utf-8")).hexdigest(),
                    "at": time.strftime("%H:%M:%S"),
                },
                ensure_ascii=False,
            )
            with Path(dump_final).open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        return original_estimate(all_tools)

    execution_module._estimate_tools_tokens = _instrumented_estimate

    import uvicorn

    # app 在 import 时构建（main.py:546），插桩必须发生在 import 之前
    from edith_backend.main import app

    uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")


# --------------------------------------------------------------------------
# 通用小工具
# --------------------------------------------------------------------------


def _post(url: str, payload: dict) -> dict:
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read().decode("utf-8"))


def _wait_healthy(base: str, timeout: float = 180.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{base}/health", timeout=2) as response:
                if response.status == 200:
                    return
        except (urllib.error.URLError, OSError):
            time.sleep(0.5)
    raise SystemExit(f"后端在 {timeout:.0f}s 内没起来，看 {EXPERIMENT_ROOT / 'out' / 'backend.log'}")


def _start_backend(port: int, log_path: Path, data_dir: Path, builtin_dump: Path, final_dump: Path):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["ETHOS_DATA_DIR"] = str(data_dir)
    # 与 A/B 实验一致：关记忆抽取与注入，避免历史结论反过来提示模型用哪个工具
    env["EDITH_MEMORY_EXTRACTION_ENABLED"] = "0"
    env["EDITH_MEMORY_INJECT_ENABLED"] = "0"
    env.pop("ETHOS_TOOLS_DISABLED", None)
    env["M0_TOOL_DUMP"] = str(builtin_dump)
    env["M0_TOOL_DUMP_FINAL"] = str(final_dump)
    log = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(  # noqa: S603
        [sys.executable, str(Path(__file__).resolve()), "--serve", "--port", str(port)],
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
        cwd=str(BACKEND_ROOT),
    )
    return proc, log


def _write_fixture(workspace_dir: Path, files: dict) -> dict:
    """按任务写初始文件。先清掉上一组的 .py，避免跨任务残留污染（C2 不能带着 demo.py 跑）。

    **必须 newline="\\n"**：Windows 上 Path.write_text 默认把 `\\n` 转成 `\\r\\n`，
    模型看到 CRLF 后会去用 `cat -A` / `od -c` / `grep $'\\r'` 做字节级检查
    （实测每次 60–130s，199 秒级污染 shell 指标，且与"改文件用不用 edit_file"无关）。
    """
    workspace_dir.mkdir(parents=True, exist_ok=True)
    for stale in workspace_dir.glob("*.py"):
        stale.unlink()
    shutil.rmtree(workspace_dir / "__pycache__", ignore_errors=True)
    for name, content in files.items():
        (workspace_dir / name).write_text(content, encoding="utf-8", newline="\n")
    return {name: workspace_dir / name for name in files}


def _stream(base: str, payload: dict, max_seconds: int) -> tuple[str, float]:
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        f"{base}/internal/gateway/messages:stream",
        data=body,
        headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
        method="POST",
    )
    started = time.monotonic()
    terminal = ("run.completed", "run.canceled", "run.error")
    with urllib.request.urlopen(request, timeout=7200) as response:
        for raw in response:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                if max_seconds and time.monotonic() - started > max_seconds:
                    return "client-timeout", time.monotonic() - started
                continue
            try:
                frame = json.loads(line[5:].strip())
            except ValueError:
                continue
            event = str(frame.get("type") or "") if isinstance(frame, dict) else ""
            if event and event not in terminal:
                print(f"  event: {event}")
            if event in terminal:
                return event, time.monotonic() - started
            if max_seconds and time.monotonic() - started > max_seconds:
                return "client-timeout", time.monotonic() - started
    return "no-terminal-event", time.monotonic() - started


# --------------------------------------------------------------------------
# MCP 配置搬运（密文原样复制，不接触明文）
# --------------------------------------------------------------------------


def _mcp_fingerprint(db_path: Path, user_id: str) -> dict:
    """非敏感指纹：数量 + 名称/URL/transport/enabled + header 名字。

    **永不包含 header 值**——那是凭据密文，写进证据文件就等于把凭据散到了仓库外。
    """
    if not db_path.is_file():
        return {"servers": [], "header_names": [], "sha256": ""}
    connection = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        servers = connection.execute(
            "select server_id, name, url, transport, enabled from user_mcp_servers"
            " where user_id = ? order by server_id",
            (user_id,),
        ).fetchall()
        header_names = connection.execute(
            "select server_id, header_name from user_mcp_headers order by server_id, header_name"
        ).fetchall()
    finally:
        connection.close()

    canonical = json.dumps(
        {"servers": servers, "headers": header_names}, ensure_ascii=False, sort_keys=True
    )
    return {
        "servers": [
            {"name": row[1], "url": row[2], "transport": row[3], "enabled": bool(row[4])}
            for row in servers
        ],
        "header_names": [row[1] for row in header_names],
        "sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
    }


def _seed_mcp(target_db: Path, source_db: Path, user_id: str) -> dict:
    """把 MCP 配置搬进实验库。密文原样复制（与供应商密钥同一原则）。"""
    src = sqlite3.connect(f"file:{source_db.as_posix()}?mode=ro", uri=True)
    dst = sqlite3.connect(str(target_db), timeout=15)
    copied = {"servers": 0, "headers": 0}
    try:
        server_ids: list[str] = []
        for table in MCP_TABLES:
            columns = [row[1] for row in src.execute(f"PRAGMA table_info({table})")]
            if not columns:
                raise SystemExit(f"源库里没有表 {table}")
            marks = ",".join("?" * len(columns))
            if table == "user_mcp_servers":
                rows = src.execute(
                    f"SELECT * FROM {table} WHERE user_id = ?", (user_id,)
                ).fetchall()
                server_ids = [row[columns.index("server_id")] for row in rows]
            else:
                if not server_ids:
                    rows = []
                else:
                    holders = ",".join("?" * len(server_ids))
                    rows = src.execute(
                        f"SELECT * FROM {table} WHERE server_id IN ({holders})", server_ids
                    ).fetchall()
            if rows:
                dst.executemany(
                    f"INSERT OR REPLACE INTO {table} ({','.join(columns)}) VALUES ({marks})", rows
                )
                copied["servers" if table == "user_mcp_servers" else "headers"] = len(rows)
        dst.commit()
    finally:
        dst.close()
        src.close()
    return copied


# --------------------------------------------------------------------------
# 采证
# --------------------------------------------------------------------------


def _collect_trace(db_path: Path, request_id: str) -> dict:
    connection = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        header = connection.execute(
            "select status, end_reason, duration_ms from traces where request_id = ?",
            (request_id,),
        ).fetchone()
        steps = connection.execute(
            "select seq, type, name, input_digest, duration_ms, metadata, status,"
            " error_type, error_message, output_digest"
            " from trace_steps where request_id = ? order by seq",
            (request_id,),
        ).fetchall()
    finally:
        connection.close()

    calls: list[dict] = []
    tools_tokens = None
    mcp_step = None
    for (
        seq,
        step_type,
        name,
        digest,
        duration_ms,
        metadata,
        step_status,
        error_type,
        error_message,
        output_digest,
    ) in steps:
        meta: dict = {}
        if isinstance(metadata, dict):
            meta = metadata
        elif isinstance(metadata, str) and metadata.strip().startswith("{"):
            try:
                meta = json.loads(metadata)
            except ValueError:
                meta = {}
        if step_type == "llm_call" and "tools_tokens" in meta:
            tools_tokens = meta.get("tools_tokens", tools_tokens)
        if name == "open_tools":
            mcp_step = {
                "tools": meta.get("tools"),
                "failed": meta.get("failed"),
                "failed_servers": meta.get("failed_servers"),
            }
        if step_type != "tool_call":
            continue
        raw = digest if isinstance(digest, str) else json.dumps(digest, ensure_ascii=False)
        looks_like_shell_edit = name in SHELL_TOOL_NAMES and any(
            pattern in raw for pattern in SHELL_EDIT_PATTERNS
        )
        category, subkind = _classify_tool_call(name, raw, looks_like_shell_edit)
        calls.append(
            {
                "seq": seq,
                "name": name,
                "duration_s": round(float(duration_ms or 0) / 1000, 1),
                "truncated": "(sha256:" in raw,
                "args_summary": raw[:240],
                "args_preview": raw[:240],
                "category": category,
                "subkind": subkind,
                "looks_like_shell_edit": looks_like_shell_edit,
                # 结果状态：只记次数无法判断"edit_file 匹配失败后才转 shell"
                "status": step_status,
                "exit_code": _parse_exit_code(output_digest),
                "error_type": error_type,
                "error_message": (str(error_message)[:200] if error_message else None),
                "result_preview": (
                    output_digest[:200] if isinstance(output_digest, str) else None
                ),
            }
        )

    return {
        "status": header[0] if header else None,
        "end_reason": header[1] if header else None,
        "duration_s": round(float(header[2] or 0) / 1000, 1) if header else None,
        "tools_tokens": tools_tokens,
        "mcp_open": mcp_step,
        "tool_calls": calls,
    }


def _diff_lines(baseline: str, final: str) -> dict:
    before = baseline.splitlines()
    after = final.splitlines()
    changed = [
        {
            "line": index + 1,
            "before": before[index] if index < len(before) else None,
            "after": after[index] if index < len(after) else None,
        }
        for index in range(max(len(before), len(after)))
        if (before[index] if index < len(before) else None)
        != (after[index] if index < len(after) else None)
    ]
    return {
        "line_count_before": len(before),
        "line_count_after": len(after),
        "changed": changed,
    }


def _wait_terminal(db_path: Path, request_id: str, timeout: float = 45.0) -> str:
    """等 trace 落到终态再收尾。

    SSE 收到 `run.completed` **不等于**库里的收尾已经写完：`traces.status` 这时可能仍是
    `running`，若此刻终止后端，就会留下一条永远停在 running 的记录（实测踩到过）。
    """
    terminal = {"ok", "error", "canceled"}
    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        try:
            connection = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
            try:
                row = connection.execute(
                    "select status from traces where request_id = ?", (request_id,)
                ).fetchone()
            finally:
                connection.close()
        except sqlite3.Error:
            row = None
        last = str(row[0]) if row else ""
        if last in terminal:
            return last
        time.sleep(0.4)
    return last or "(未落库)"


def _last_final_tool_dump(path: Path) -> dict:
    if not path.is_file():
        return {}
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not lines:
        return {}
    try:
        return json.loads(lines[-1])
    except ValueError:
        return {}


def _run_verify_command(task: dict, workspace_dir: Path) -> dict | None:
    """在主进程里独立复跑任务自带的验证命令。

    与模型是否执行、是否失败无关：给出最终文件状态的客观构建/测试结果，
    与模型 trace 里的执行记录分开记。
    """
    argv = task.get("verify_argv")
    if not argv:
        return None
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    command_text = str(task.get("verify_command") or " ".join(str(part) for part in argv))
    try:
        completed = subprocess.run(  # noqa: S603
            [str(part) for part in argv],
            cwd=str(workspace_dir),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        output = (completed.stdout or "") + (completed.stderr or "")
        return {
            "command": command_text,
            "returncode": completed.returncode,
            "passed": completed.returncode == 0,
            "output_tail": output[-1200:],
        }
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "command": command_text,
            "returncode": None,
            "passed": False,
            "output_tail": f"{type(exc).__name__}: {exc}",
        }


# --------------------------------------------------------------------------
# 实验主体
# --------------------------------------------------------------------------


def run(args: argparse.Namespace) -> int:
    data_dir = EXPERIMENT_ROOT / "data"
    workspace_dir = EXPERIMENT_ROOT / "ws"
    out_dir = EXPERIMENT_ROOT / "out"
    for directory in (data_dir, workspace_dir, out_dir):
        directory.mkdir(parents=True, exist_ok=True)

    task = TASKS[args.task]
    _write_fixture(workspace_dir, task["files"])
    baselines = {
        name: (workspace_dir / name).read_text(encoding="utf-8") for name in task["files"]
    }
    print(f"任务：{task['name']} —— {task['desc']}")
    print("基线文件：" + "，".join(f"{n}（{len(c.splitlines())} 行）" for n, c in baselines.items()))

    source_db = Path(os.environ["APPDATA"]) / "ETHOS" / "edith-v2.db"
    db_path = data_dir / "edith-v2.db"
    builtin_dump = out_dir / "tool_list_builtin.json"
    final_dump = out_dir / "tool_list_final.jsonl"
    log_path = out_dir / "backend.log"
    builtin_dump.unlink(missing_ok=True)
    final_dump.unlink(missing_ok=True)

    import ab_run  # 复用其「最小配置搬运」与凭据检查，避免重复实现 SQL

    proc, log = _start_backend(args.port, log_path, data_dir, builtin_dump, final_dump)
    base = f"http://127.0.0.1:{args.port}"
    mcp_fingerprint: dict = {}
    results: list[dict] = []
    try:
        _wait_healthy(base)
        print("后端可用")

        counts = ab_run._seed_config(db_path, source_db, args.user_id)
        print("  配置已就绪：" + ", ".join(f"{k}={v}" for k, v in counts.items()))

        if args.seed_mcp:
            copied = _seed_mcp(db_path, source_db, args.user_id)
            source_fp = _mcp_fingerprint(source_db, args.user_id)
            target_fp = _mcp_fingerprint(db_path, args.user_id)
            mcp_fingerprint = {
                "copied": copied,
                "source": source_fp,
                "target": target_fp,
                "consistent": source_fp["sha256"] == target_fp["sha256"],
            }
            print(
                f"  MCP 配置：servers={copied['servers']} headers={copied['headers']}"
                f"，指纹一致={mcp_fingerprint['consistent']}"
            )
            for server in target_fp["servers"]:
                print(f"    - {server['name']} ({server['transport']}, enabled={server['enabled']})")

        provider, present = ab_run._check_credential(db_path, args.user_id, args.model_id)
        print(f"  凭据：provider={provider or '未解析'} key={'present' if present else 'MISSING'}")
        if not present:
            raise SystemExit("没有可用密钥，实验无法进行")

        # ---- 证据 1：内置工具清单 ----
        deadline = time.monotonic() + 30
        while not builtin_dump.is_file() and time.monotonic() < deadline:
            time.sleep(0.3)
        if not builtin_dump.is_file():
            raise SystemExit("没拿到内置工具清单，插桩可能没生效，检查 backend.log")
        builtin = json.loads(builtin_dump.read_text(encoding="utf-8"))
        print(f"  内置工具 {builtin['count']} 个，{TARGET_TOOL} 在内={TARGET_TOOL in builtin['names']}")

        if args.visibility_only:
            print("\n只采可见性证据，未发任务。")
            if args.seed_mcp:
                print("  MCP 连接是否成功要看一次真实 run 的 open_tools 步骤；本次未发任务。")
            return 0

        for index in range(1, args.repeat + 1):
            print(f"\n--- 第 {index}/{args.repeat} 次 ---")
            _write_fixture(workspace_dir, task["files"])
            before_final_lines = (
                len(final_dump.read_text(encoding="utf-8").splitlines()) if final_dump.is_file() else 0
            )

            workspace_id = str(
                _post(
                    f"{base}/internal/workspaces",
                    {
                        "userId": args.user_id,
                        "name": f"m0-{args.tag}-{uuid.uuid4().hex[:6]}",
                        "sourcePath": str(workspace_dir),
                    },
                )["workspaceId"]
            )
            request_id = str(uuid.uuid4())
            payload = {
                "requestId": request_id,
                "userId": args.user_id,
                "sessionId": str(uuid.uuid4()),
                "workspaceId": workspace_id,
                "message": task["message"],
            }
            if args.model_id:
                payload["modelId"] = args.model_id
            try:
                event, elapsed = _stream(base, payload, args.max_seconds)
                print(f"  流结束：{event}，{elapsed:.0f}s")
                terminal = _wait_terminal(db_path, request_id)
                print(f"  trace 终态：{terminal}")

                trace = _collect_trace(db_path, request_id)
                final_tools = _last_final_tool_dump(final_dump)
                if (
                    final_dump.is_file()
                    and len(final_dump.read_text(encoding="utf-8").splitlines()) <= before_final_lines
                ):
                    final_tools = {}  # 本轮没产生新行，说明插桩没被触发

                finals = {
                    name: (workspace_dir / name).read_text(encoding="utf-8")
                    for name in task["files"]
                }
                diffs = {name: _diff_lines(baselines[name], finals[name]) for name in task["files"]}
                all_changes = [
                    {"file": name, **change}
                    for name, item in diffs.items()
                    for change in item["changed"]
                ]
                final_text = finals.get("demo.py", "")
                diff = diffs.get("demo.py", {"changed": []})

                shell_calls = [
                    call
                    for call in trace["tool_calls"]
                    if call["name"] in SHELL_TOOL_NAMES
                ]
                shell_edits = [call for call in shell_calls if call["looks_like_shell_edit"]]
                edit_calls = [call for call in trace["tool_calls"] if call["name"] == TARGET_TOOL]
                target_in_final = TARGET_TOOL in (final_tools.get("names") or [])

                # C3：把调用分成「修改 / 读取与验证 / 其它」三类统计。
                # shell 既可能改文件，也可能只是读文件或跑测试——只有 shell_edit 才算放弃 edit_file。
                category_counts: dict[str, dict[str, int]] = {
                    "modify": {},
                    "read_verify": {},
                    "other": {},
                }
                for call in trace["tool_calls"]:
                    bucket = category_counts[call["category"]]
                    key = call["subkind"]
                    bucket[key] = bucket.get(key, 0) + 1
                verify_calls = [
                    call for call in trace["tool_calls"] if call["subkind"] == "shell_verify"
                ]

                mcp_open = trace.get("mcp_open") or {}
                mcp_failed = int(mcp_open.get("failed") or 0)
                mcp_tools = int(mcp_open.get("tools") or 0)
                mcp_ok = mcp_failed == 0 and mcp_tools > 0

                # ---- 判定（以实际暴露清单为准）----
                if terminal != "ok":
                    verdict, reason = "无效", f"trace 终态为 {terminal}，本次不计入条件组"
                elif not target_in_final:
                    verdict, reason = "C", "最终工具清单里没有目标工具：查注册/过滤/权限/Schema"
                elif args.seed_mcp and not mcp_ok:
                    verdict = "无效"
                    reason = (
                        f"MCP 未连上（失败 {mcp_failed} 个，工具定义 {mcp_tools} 个）"
                        "：本次不计入 B 组条件"
                    )
                elif not trace["tool_calls"]:
                    verdict, reason = "C", "没有任何工具调用"
                elif edit_calls and not shell_edits:
                    verdict, reason = "A", f"用了 {TARGET_TOOL} 且未用 shell 改文件"
                elif shell_edits:
                    verdict, reason = "B", f"仍用 shell 改文件 {len(shell_edits)} 次"
                else:
                    verdict, reason = "?", "既未用目标工具，也未用 shell 改文件"

                # 有 expected 的变体（C1/C2）逐字节比对；A 组沿用语义检查
                changed_lines = len(all_changes)
                if task["expected"] is not None:
                    correct = (
                        all(
                            finals[name].strip() == task["expected"][name].strip()
                            for name in task["files"]
                        )
                        and changed_lines == task["max_changed"]
                    )
                else:
                    correct = (
                        'MESSAGE = "hello ethos"' in final_text
                        and changed_lines == 1
                        and 'MESSAGE = "hello"' not in final_text.replace('MESSAGE = "hello ethos"', "")
                    )
                # 兜底：不许出现超出预期的改动（容易被"顺手重排"污染）
                no_extra_edits = changed_lines <= task["max_changed"]

                if task.get("verify_command"):
                    model_last = verify_calls[-1] if verify_calls else None
                    harness = _run_verify_command(task, workspace_dir)
                    build = {
                        "required": True,
                        "expected_command": task["verify_command"],
                        "model_ran_verification": bool(verify_calls),
                        "model_verification_count": len(verify_calls),
                        "model_last_exit_code": model_last["exit_code"] if model_last else None,
                        "model_last_passed": bool(model_last and model_last["exit_code"] == 0),
                        "model_calls": [
                            {
                                "seq": call["seq"],
                                "args_summary": call["args_summary"],
                                "status": call["status"],
                                "exit_code": call["exit_code"],
                                "error_type": call["error_type"],
                                "error_message": call["error_message"],
                                "result_preview": call["result_preview"],
                            }
                            for call in verify_calls
                        ],
                        "harness": harness,
                        "harness_passed": bool(harness and harness["passed"]),
                    }
                else:
                    build = {"required": False}

                # 每个文件分别用了什么工具。按 args_preview 里出现的文件名归属，属启发式。
                edit_tool_by_file = {}
                for name in task["files"]:
                    entry = {"sandbox_edit_file": 0, "sandbox_write_file": 0, "shell_edit": 0}
                    for call in trace["tool_calls"]:
                        preview = str(call.get("args_preview") or "")
                        if name not in preview:
                            continue
                        if call["name"] == TARGET_TOOL:
                            entry["sandbox_edit_file"] += 1
                        elif call["name"] == "sandbox_write_file":
                            entry["sandbox_write_file"] += 1
                        elif call["name"] in ("run_shell", "sandbox_run_command") and call[
                            "looks_like_shell_edit"
                        ]:
                            entry["shell_edit"] += 1
                    edit_tool_by_file[name] = entry

                evidence = {
                    "tag": args.tag,
                    "index": index,
                    "request_id": request_id,
                    "verdict": verdict,
                    "reason": reason,
                    "task": {
                        "name": task["name"],
                        "desc": task["desc"],
                        "message": task["message"],
                        "max_changed": task["max_changed"],
                        "verify_command": task.get("verify_command"),
                    },
                    "model_id": args.model_id or "(用户默认)",
                    "conditions": {
                        "seed_mcp": args.seed_mcp,
                        "mcp_fingerprint": mcp_fingerprint,
                    },
                    "tool_visibility": {
                        "builtin_count": builtin["count"],
                        "builtin_sha256": builtin["sha256"],
                        "builtin_names": builtin["names"],
                        "final_count": final_tools.get("count"),
                        "final_sha256": final_tools.get("sha256"),
                        "final_names": final_tools.get("names"),
                        "target_visible": target_in_final,
                        "trace_tools_tokens": trace["tools_tokens"],
                    },
                    "mcp": {
                        "open_tools_metadata": mcp_open,
                        "defined_count": mcp_tools,
                        "failed_count": mcp_failed,
                        "connected": mcp_ok,
                        "callability": "推定：连接成功且 list_tools 成功；未真正 call_tool",
                    },
                    "trace": {
                        "status": trace["status"],
                        "end_reason": trace["end_reason"],
                        "duration_s": trace["duration_s"],
                    },
                    "tool_call_sequence": [call["name"] for call in trace["tool_calls"]],
                    # 逐次调用明细：只统计次数无法区分「主动用 shell」与「edit_file 失败后转 shell」
                    "tool_calls": trace["tool_calls"],
                    "counts": {
                        "shell": len(shell_calls),
                        "shell_edit": len(shell_edits),
                        "shell_verify": len(verify_calls),
                        TARGET_TOOL: len(edit_calls),
                        "modify_operations": sum(category_counts["modify"].values()),
                        "read_verify_operations": sum(category_counts["read_verify"].values()),
                        "other_operations": sum(category_counts["other"].values()),
                        "by_category": category_counts,
                    },
                    "files": {
                        name: {
                            "final": finals[name],
                            "diff": diffs[name],
                            "changed_lines": len(diffs[name]["changed"]),
                            "exact_match_expected": (
                                finals[name].strip() == task["expected"][name].strip()
                                if task["expected"] is not None
                                else None
                            ),
                            "edit_tool_by_file": edit_tool_by_file[name],
                        }
                        for name in task["files"]
                    },
                    "files_summary": {
                        "correct_edit": correct,
                        "changed_lines": changed_lines,
                        "max_changed": task["max_changed"],
                        "no_extra_edits": no_extra_edits,
                        "other_lines_intact": no_extra_edits,
                    },
                    "build": build,
                    "acceptance": {
                        "files_exact_match": correct,
                        "no_extra_edits": no_extra_edits,
                        "trace_terminal": terminal,
                        "trace_ok": terminal == "ok",
                        "build_required": bool(task.get("verify_command")),
                        "model_ran_verification": (
                            build["model_ran_verification"]
                            if task.get("verify_command")
                            else None
                        ),
                        "harness_verification_passed": (
                            build["harness_passed"] if task.get("verify_command") else None
                        ),
                    },
                    "stream": {"terminal_event": event, "elapsed_s": round(elapsed, 1)},
                }
                target = out_dir / f"evidence-{args.tag}-{index}.json"
                target.write_text(
                    json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                results.append(evidence)

                print(
                    f"  判定：{verdict} —— {reason}\n"
                    f"  最终工具数={final_tools.get('count')}"
                    f"（内置 {builtin['count']} + MCP {mcp_tools}）"
                    f" tools_tokens={trace['tools_tokens']}\n"
                    f"  序列：{evidence['tool_call_sequence'] or '(空)'}\n"
                    f"  shell={len(shell_calls)}（改文件 {len(shell_edits)}，跑测试 {len(verify_calls)}）"
                    f" / {TARGET_TOOL}={len(edit_calls)}"
                    f" / 修改操作={evidence['counts']['modify_operations']}"
                    f" 读取验证={evidence['counts']['read_verify_operations']}"
                    f" / 文件正确={correct}（变更行 {changed_lines}/{task['max_changed']}）\n"
                    + "  逐文件："
                    + "；".join(
                        f"{name}→{edit_tool_by_file[name]}"
                        for name in task["files"]
                    )
                )
                if task.get("verify_command"):
                    print(
                        f"  验证：模型运行测试={build['model_ran_verification']}"
                        f"（{build['model_verification_count']} 次，"
                        f"最后 exit={build['model_last_exit_code']}）"
                        f" / 独立复跑通过={build['harness_passed']}"
                    )
            finally:
                try:
                    request = urllib.request.Request(
                        f"{base}/internal/workspaces/{workspace_id}?userId={args.user_id}",
                        method="DELETE",
                    )
                    with urllib.request.urlopen(request, timeout=30):
                        pass
                except (urllib.error.URLError, OSError) as exc:
                    print(f"  工作区删除失败（不影响结论）：{exc}")

        if results:
            print("\n=== 汇总 ===")
            for item in results:
                print(
                    f"  第{item['index']}次：{item['verdict']}"
                    f"（工具 {item['tool_visibility']['final_count']}）"
                    f" —— {item['reason']}"
                )
            valid = [item for item in results if item["verdict"] in ("A", "B", "?")]
            if valid:
                tally: dict[str, int] = {}
                for item in valid:
                    tally[item["verdict"]] = tally.get(item["verdict"], 0) + 1
                print(f"  有效样本 {len(valid)} 次：{tally}")
            invalid = [item for item in results if item["verdict"] == "无效"]
            if invalid:
                print(f"  条件未达成 {len(invalid)} 次（不计入结论）")
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="M0：工具选择（edit_file vs shell heredoc）")
    parser.add_argument("--run", action="store_true", help="跑实验")
    parser.add_argument("--serve", action="store_true", help="内部用：以插桩模式起后端")
    parser.add_argument("--port", type=int, default=8794)
    parser.add_argument("--user-id", default="local-user")
    parser.add_argument("--model-id", default="deepseek.v4.flash")
    parser.add_argument("--max-seconds", type=int, default=300)
    parser.add_argument("--seed-mcp", action="store_true", help="把真实库的 MCP 配置搬进实验库")
    parser.add_argument(
        "--task",
        choices=sorted(TASKS),
        default="a",
        help="任务变体：a=单处修改，c1=同文件三处修改，c2=跨文件（不构建），c3=跨文件+测试验证",
    )
    parser.add_argument("--repeat", type=int, default=1, help="重复次数（B 组建议 3）")
    parser.add_argument("--tag", default="a", help="证据文件后缀，如 a / b")
    parser.add_argument(
        "--visibility-only", action="store_true", help="只采工具可见性证据，不发任务"
    )
    args = parser.parse_args()

    if args.serve:
        serve(args.port)
        return 0
    if not args.run:
        parser.print_help()
        return 1
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
