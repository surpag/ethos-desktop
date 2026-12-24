"""把一组 run 的 trace 折算成 A/B 可对照的指标（JSON + Markdown）。

## 为什么单独一个脚本

A/B 要回答的问题不是"模型有没有调 `sandbox_grep`"，而是"shell 依赖有没有真的下降"。
这个问题不能靠肉眼翻 trace：一次任务几十个步骤，`run_shell` 的前台与后台混在一起，
`grep` 还可能藏在 `cmd1 && grep x` 里。所以指标必须由**同一份代码**算出来，A 组和
B 组走完全相同的口径，结果才可复算、可复核。

## 两个口径（容易搞错，先写在这）

1. `shell_spawns` 是**创建成功**的子进程数，不是"命令跑完"的次数。它与
   `shell_spawn_failures` 必须分开看：只盯成功数时，"启动次数下降"可能是启动
   失败变多了，而这两件事指向完全相反的结论。
2. `isolation_backend` 是**每次执行**的事实（同一次任务里可能混着后端），所以这里
   按出现次数汇总，不取"任务级唯一值"。后端是 `host` 的 run 不能用来论证 srt 的
   性能收益——它根本没走那条链路。

## 数据来源

- `trace_steps`：工具调用次数、耗时、工具自报的 `shell_spawns` / `isolation_backend`；
- `traces`：token、status、end_reason（任务是否正常结束）；
- `trace_steps.input_digest`：命令原文。截断阈值是 200 字符（`_DIGEST_LIMIT`），
  超过时保留前 200 字符 + 摘要后缀——足够判断命令里有没有 `grep` / `sed -n`，
  但**不足以还原完整命令**，所以命令分类只能做到"是不是这一类"，做不到逐条比对。

## 用法

    python scripts/trace_metrics.py --list
    python scripts/trace_metrics.py --session <sid> --label A -o a.json
    python scripts/trace_metrics.py --session <sid> --label B -o b.json
    python scripts/trace_metrics.py --compare a.json b.json -o ab.md

`--session` 可重复；`--since 2026-12-12` 限定起始日期（ISO 前缀比较）。
默认只读：脚本从不写数据库。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]

#: 走 shell 的工具名。加入新入口时只改这一处，避免两处口径分叉。
SHELL_TOOLS = ("run_shell", "sandbox_run_command", "sandbox_start_process")

#: `grep` 作为独立命令词出现：行首、或跟在管道/串接/子 shell 之后。
_GREP_RE = re.compile(r"(?:^|[\s|;&(`])grep\s")
_RG_RE = re.compile(r"(?:^|[\s|;&(`])rg\s")
#: `sed -n` 是"按行取区间"的读法，等价于 grep 的定位用途；`sed s/…/…/` 是改写，不算。
_SED_N_RE = re.compile(r"(?:^|[\s|;&(`])sed\s+(?:-[a-zA-Z]*n|--quiet|--silent)\b")
#: 段落开头就是 grep / rg / sed -n（判断"它是不是管道下游"用）。
_SEG_GREP_RE = re.compile(r"^(?:grep|rg)\b")
_SEG_SED_N_RE = re.compile(r"^sed\s+(?:-[a-zA-Z]*n|--quiet|--silent)\b")
#: 真管道符。`grep -n "A\|B"` 里的 `\|` 是正则转义，不是管道——按普通 `|` 切
#: 会把一条读文件的 grep 误判成"过滤输出"，替代率随之算错。
_PIPE_RE = re.compile(r"(?<!\\)\|")
#: 命令分隔符：`||` 与 `&&` 必须先匹配，否则会被拆成两个单字符。
_SEP_RE = re.compile(r"(?<!\\)(\|\||&&|[;|&])")
#: 入参摘要没解析成 JSON 时带的包装前缀（截断过的 `{"command": "grep …`）。
_JSON_PREFIX_RE = re.compile(r'^\{\s*"command"\s*:\s*')


def _strip_json_prefix(text: str) -> str:
    """去掉包装前缀，让段首判断能看见 `grep` 这个词。"""
    stripped = _JSON_PREFIX_RE.sub("", text)
    return stripped.lstrip('"\\').strip()


def database_path() -> Path:
    """与 `scripts/export_trace.py` 同一套解析顺序，避免两个脚本指向不同库。"""
    explicit = os.getenv("EDITH_DB_PATH")
    if explicit:
        return Path(explicit)
    data = os.getenv("ETHOS_DATA_DIR")
    if data:
        return Path(data) / "edith-v2.db"
    appdata = os.getenv("APPDATA")
    if appdata:
        candidate = Path(appdata) / "ETHOS" / "edith-v2.db"
        if candidate.is_file():
            return candidate
    return Path.cwd() / "edith-v2.db"


def _connect(db_path: Path) -> sqlite3.Connection:
    if not db_path.is_file():
        raise SystemExit(f"找不到数据库：{db_path}")
    # 只读打开：这个脚本的职责是看，不是改。
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _load_metadata(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _command_text(input_digest: Any) -> str:
    """从工具入参摘要里取出命令原文。

    入参本身是一段 JSON 字符串（`{"command": "grep -n x a.js", ...}`），
    `summarize()` 对短于 200 字符的串存原文，长串存"前 200 字符 + 摘要后缀"。
    被截断时也能判类：命令词一定出现在开头附近。
    """
    if not isinstance(input_digest, str) or not input_digest.startswith("{"):
        return ""
    try:
        args = json.loads(input_digest)
    except ValueError:
        # 截断后的 JSON 解析不了，退回按原文找命令词。
        return input_digest
    if not isinstance(args, dict):
        return ""
    command = str(args.get("command") or "")
    extra = args.get("args")
    if isinstance(extra, list) and extra:
        command = " ".join([command, *(str(a) for a in extra)])
    return command


def _classify(command: str) -> str:
    """命令归类。**必须区分「读文件」与「过滤运行时输出」**。

    这两种 grep 长得一样，但替代关系完全不同：

    - `grep -n "DB\\." src/20_data.js` —— 读源码定位，`sandbox_grep` 能替代；
    - `node cdp-run.mjs ... | grep -E "glError"` —— 过滤一条命令的输出，
      `sandbox_grep` 替代不了（它搜的是文件，不是管道里的字节）。

    混在一起算，"B 组 grep 没减少"可能只是因为这些管道过滤还在，而代码检索
    其实已经全部走新工具了——那会把成功读成失败。

    判定看"它前面那个分隔符是什么"：只有 `|` 才是管道（stdin 来自上一条命令），
    `;` / `&&` / `||` 之后是一条新的、读文件的命令。按 `|` 硬切会把
    `grep -n x a.js | head -5; grep -n y b.js` 里第二条误判成管道下游。
    """
    parts = _SEP_RE.split(command)  # [命令, 分隔符, 命令, 分隔符, …]
    previous_separator = ""
    for index in range(0, len(parts), 2):
        head = _strip_json_prefix(parts[index].strip())
        if _SEG_GREP_RE.match(head):
            return "grep_pipe" if previous_separator == "|" else "grep_source"
        if _SEG_SED_N_RE.match(head):
            return "sed_n_pipe" if previous_separator == "|" else "sed_n_source"
        previous_separator = parts[index + 1] if index + 1 < len(parts) else ""
    # 段首没认出来（`sudo grep`、`time grep` 之类）：退回按管道位置判断。
    for regex, source, pipe in (
        (_GREP_RE, "grep_source", "grep_pipe"),
        (_RG_RE, "grep_source", "grep_pipe"),
        (_SED_N_RE, "sed_n_source", "sed_n_pipe"),
    ):
        match = regex.search(command)
        if match:
            before = command[: match.start()]
            return pipe if _PIPE_RE.search(before) else source
    return "other"


def collect(
    conn: sqlite3.Connection,
    *,
    sessions: list[str],
    request_ids: list[str],
    since: str | None,
    dump_shell: bool = False,
) -> dict[str, Any]:
    """算出指标。返回结构即 JSON 输出，同时也是对比时的输入。

    `dump_shell=True` 时把每条 shell 命令与它的归类打到 stderr：归类是启发式，
    必须能逐条核对，否则"grep 少了"到底是模型改了用法，还是分类器漏认，分不清。
    """
    where: list[str] = []
    params: list[Any] = []
    if sessions:
        where.append(f"session_id IN ({','.join('?' * len(sessions))})")
        params.extend(sessions)
    if request_ids:
        where.append(f"request_id IN ({','.join('?' * len(request_ids))})")
        params.extend(request_ids)
    if since:
        where.append("started_at >= ?")
        params.append(since)
    clause = f"WHERE {' AND '.join(where)}" if where else ""

    runs = [dict(r) for r in conn.execute(f"SELECT * FROM traces {clause}", params)]
    if not runs:
        raise SystemExit("这个筛选条件下没有 run（检查 --session / --since）")

    ids = [r["request_id"] for r in runs]
    marks = ",".join("?" * len(ids))
    steps = [
        dict(r)
        for r in conn.execute(
            f"SELECT * FROM trace_steps WHERE request_id IN ({marks}) ORDER BY seq",
            ids,
        )
    ]

    tool_calls: Counter[str] = Counter()
    tool_ms: Counter[str] = Counter()
    spawns = spawn_failures = 0
    backends: Counter[str] = Counter()
    command_classes: Counter[str] = Counter()
    shell_commands = 0

    for step in steps:
        name = str(step["name"])
        meta = _load_metadata(step["metadata"])
        # 只统计工具调用步：llm_call 里也有 name，混进来会让"调用次数"虚高。
        if name in SHELL_TOOLS or name.startswith("sandbox_") or name.startswith("browser_"):
            tool_calls[name] += 1
            tool_ms[name] += float(step["duration_ms"] or 0)
        spawns += int(meta.get("shell_spawns") or 0)
        spawn_failures += int(meta.get("shell_spawn_failures") or 0)
        backend = meta.get("isolation_backend")
        if backend:
            backends[str(backend)] += 1
        if name in SHELL_TOOLS:
            shell_commands += 1
            command = _command_text(step["input_digest"])
            kind = _classify(command)
            command_classes[kind] += 1
            if dump_shell:
                print(f"[{kind:6}] {command[:160]}", file=sys.stderr)

    grep_calls = tool_calls.get("sandbox_grep", 0)
    # 分母只算**可替代**的那部分：管道里的 grep 过滤运行时输出，新工具做不到。
    replaceable = command_classes["grep_source"]
    total_search = grep_calls + replaceable
    tokens = sum(int(r["total_tokens"] or 0) for r in runs)

    return {
        "label": "",
        "source": {"runs": len(runs), "steps": len(steps), "filter": clause_echo(sessions, request_ids, since)},
        "runs": [
            {
                "request_id": r["request_id"],
                "session_id": r["session_id"],
                "status": r["status"],
                "end_reason": r["end_reason"],
                "total_tokens": r["total_tokens"],
                "tools_called": r["tools_called"],
                "duration_ms": r["duration_ms"],
                "started_at": r["started_at"],
            }
            for r in runs
        ],
        "tools": {
            "calls": dict(tool_calls),
            "duration_ms": {k: round(v, 1) for k, v in tool_ms.items()},
        },
        "shell": {
            "commands": shell_commands,
            "spawns": spawns,
            "spawn_failures": spawn_failures,
            "spans_ms": round(sum(tool_ms[n] for n in SHELL_TOOLS), 1),
            "classification": dict(command_classes),
        },
        "search": {
            "sandbox_grep_calls": grep_calls,
            # 读文件型的 grep / sed -n：这是新工具本该取代的部分。
            "grep_source_calls": replaceable,
            "sed_n_source_calls": command_classes["sed_n_source"],
            # 管道过滤型：替代不了，单列出来免得被算成"没替代成功"。
            "grep_pipe_calls": command_classes["grep_pipe"],
            "sed_n_pipe_calls": command_classes["sed_n_pipe"],
            # 替代率 = 原生搜索 / (原生搜索 + 可替代的 shell 检索)。分母为 0 时记
            # null，不记 0："没有搜索动作"和"搜索全走 shell"是两件事。
            "replacement_rate": round(grep_calls / total_search, 4) if total_search else None,
        },
        "backends": dict(backends),
        "tokens": {"total": tokens, "per_run": round(tokens / len(runs), 1)},
        "status": {
            "by_status": dict(Counter(str(r["status"]) for r in runs)),
            "by_end_reason": dict(Counter(str(r["end_reason"]) for r in runs)),
        },
    }


def clause_echo(sessions: list[str], request_ids: list[str], since: str | None) -> dict:
    return {"sessions": sessions, "request_ids": request_ids, "since": since}


_LABELS = [
    ("run_shell 次数", lambda m: m["tools"]["calls"].get("run_shell", 0)),
    ("sandbox_grep 次数", lambda m: m["search"]["sandbox_grep_calls"]),
    ("SRT 子进程启动（成功）", lambda m: m["shell"]["spawns"]),
    ("SRT 子进程启动（失败）", lambda m: m["shell"]["spawn_failures"]),
    ("grep 读文件（可替代）", lambda m: m["search"]["grep_source_calls"]),
    ("sed -n 读文件（可替代）", lambda m: m["search"]["sed_n_source_calls"]),
    ("grep 过滤输出（不可替代）", lambda m: m["search"]["grep_pipe_calls"]),
    ("sed -n 过滤输出（不可替代）", lambda m: m["search"]["sed_n_pipe_calls"]),
    ("shell 累计耗时 (s)", lambda m: round(m["shell"]["spans_ms"] / 1000, 1)),
    ("搜索替代率", lambda m: m["search"]["replacement_rate"]),
    ("Token 合计", lambda m: m["tokens"]["total"]),
    ("run 数", lambda m: m["source"]["runs"]),
]


def markdown(a: dict, b: dict) -> str:
    """A/B 对照表 + 结论提示。

    结论提示只写**能从数据直接推出的事**：不达标就明说不达标，避免"数据平平
    但报告写成成功"。真正的任务验收要人填，脚本不替它下判断。
    """
    lines = [
        f"# A/B 对照：{a.get('label') or 'A'} vs {b.get('label') or 'B'}",
        "",
        "| 指标 | A | B | 差异 |",
        "| --- | --- | --- | --- |",
    ]
    for label, getter in _LABELS:
        try:
            va, vb = getter(a), getter(b)
        except (KeyError, TypeError):
            continue
        if isinstance(va, float) or isinstance(vb, float):
            delta = f"{(vb or 0) - (va or 0):+.1f}"
        elif isinstance(va, int) and isinstance(vb, int):
            delta = f"{vb - va:+d}"
        else:
            delta = "—"
        lines.append(f"| {label} | {va} | {vb} | {delta} |")

    back_a = a.get("backends") or {}
    back_b = b.get("backends") or {}
    lines += ["", f"后端分布：A={back_a or '未记录'}，B={back_b or '未记录'}", ""]

    notes: list[str] = []
    if back_a and "asrt" not in back_a and "asrt" in back_b:
        notes.append("- A 组没走 srt、B 组走了 srt：耗时差异里混着隔离层实现差异，不可比。")
    if not back_a or not back_b:
        notes.append("- 有组缺少 `isolation_backend`：说明该组 trace 早于埋点，或跑在未记录后端的路径上。")
    if b["shell"]["spawn_failures"] > a["shell"]["spawn_failures"]:
        notes.append("- B 组启动失败变多：`spawns` 的下降可能来自失败，而不是 shell 依赖下降。")
    grep_b = b["tools"]["calls"].get("sandbox_grep", 0)
    if grep_b and b["search"]["grep_source_calls"] >= a["search"]["grep_source_calls"]:
        notes.append(
            "- B 组用了 `sandbox_grep`，但**读文件型** grep 没有减少：疑似"
            "「调了新工具又用 shell 复核」，这是假成功，需看单条 trace 确认。"
        )
    if b["search"]["replacement_rate"] == 1.0:
        notes.append("- B 组可替代的检索全部走 `sandbox_grep`：工具选择成立。")
    if b["shell"]["spawns"] and a["shell"]["spawns"] and b["shell"]["spawns"] >= a["shell"]["spawns"]:
        notes.append("- B 组子进程启动次数没有下降：'多了一种工具'，但没有减少 shell 依赖。")
    lines += ["## 提示", *(notes or ["- 无明显异常，仍需人工确认任务验收结果。"]), ""]
    lines += [
        "## 人工填写",
        "",
        "| 项 | A | B |",
        "| --- | --- | --- |",
        "| 任务是否完成 | | |",
        "| 代码定位是否正确 | | |",
        "| 备注 | | |",
    ]
    return "\n".join(lines)


def _list(conn: sqlite3.Connection, limit: int) -> None:
    rows = conn.execute(
        """SELECT request_id, session_id, started_at, status, end_reason,
                  total_tokens, tools_called
           FROM traces ORDER BY started_at DESC LIMIT ?""",
        (limit,),
    )
    print(f"{'started_at':26} {'status':9} {'tools':5} {'tokens':7} session / request_id")
    for r in rows:
        print(
            f"{r['started_at'][:26]:26} {str(r['status']):9} "
            f"{str(r['tools_called'] or '-'):5} {str(r['total_tokens'] or '-'):7} "
            f"{r['session_id']} / {r['request_id']}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="trace → A/B 指标")
    parser.add_argument("--db", help="默认按 EDITH_DB_PATH / ETHOS_DATA_DIR / %APPDATA% 解析")
    parser.add_argument("--session", action="append", default=[], help="按会话过滤（可重复）")
    parser.add_argument("--request-id", action="append", default=[], help="按 run 过滤（可重复）")
    parser.add_argument("--since", help="起始时间前缀，如 2026-12-12")
    parser.add_argument("--label", default="", help="给这份指标起个名字（A / B）")
    parser.add_argument("--compare", nargs=2, metavar=("A_JSON", "B_JSON"), help="对比两份指标")
    parser.add_argument("-o", "--output", help="输出文件；省略则打印到 stdout")
    parser.add_argument("--list", action="store_true", help="列出最近的 run")
    parser.add_argument("--limit", type=int, default=20, help="--list 的条数")
    parser.add_argument(
        "--dump-shell", action="store_true", help="把每条 shell 命令与归类打到 stderr（核口径用）"
    )
    args = parser.parse_args(argv)

    if args.compare:
        a = json.loads(Path(args.compare[0]).read_text(encoding="utf-8"))
        b = json.loads(Path(args.compare[1]).read_text(encoding="utf-8"))
        text = markdown(a, b)
        if args.output:
            Path(args.output).write_text(text, encoding="utf-8")
            print(f"已写入 {args.output}")
        else:
            print(text)
        return 0

    db_path = Path(args.db) if args.db else database_path()
    conn = _connect(db_path)
    try:
        if args.list:
            _list(conn, args.limit)
            return 0
        metrics = collect(
            conn,
            sessions=args.session,
            request_ids=args.request_id,
            since=args.since,
            dump_shell=args.dump_shell,
        )
    finally:
        conn.close()

    metrics["label"] = args.label
    payload = json.dumps(metrics, ensure_ascii=False, indent=2)
    if args.output:
        Path(args.output).write_text(payload, encoding="utf-8")
        print(f"已写入 {args.output}（{metrics['source']['runs']} 个 run）")
    else:
        print(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
