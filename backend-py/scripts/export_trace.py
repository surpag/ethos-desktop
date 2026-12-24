"""把一条 trace 从 SQLite 导出成原始 JSON（含全部步骤与完整 metadata）。

trace 不是文件，是两张表：`traces`（一次 run 一行）+ `trace_steps`（一步一行）。
"原始 trace 文件"指的是这两张表里属于某个 request_id 的行，按 seq 排序、metadata
保持原样（不裁剪、不重排 JSON 键）。本脚本只做"取出来"，不做任何推断。

用法
  python scripts/export_trace.py                     # 导出最近一条 run
  python scripts/export_trace.py <request_id>
  python scripts/export_trace.py <request_id> -o out.json

默认输出到 <repo>/docs/traces/<request_id>.json。
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def database_path() -> Path:
    explicit = os.getenv("EDITH_DB_PATH")
    if explicit:
        return Path(explicit)
    data = os.getenv("ETHOS_DATA_DIR")
    if data:
        return Path(data) / "edith-v2.db"
    if os.getenv("ETHOS_DESKTOP") == "1" or os.name == "nt":
        appdata = os.getenv("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        candidate = Path(appdata) / "ETHOS" / "edith-v2.db"
        if candidate.is_file():
            return candidate
    return Path.cwd() / "edith-v2.db"


def export(request_id: str, db_path: Path) -> dict:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        run = conn.execute(
            "SELECT * FROM traces WHERE request_id = ?", (request_id,)
        ).fetchone()
        if run is None:
            raise SystemExit(f"没有这个 request_id：{request_id}（库：{db_path}）")
        steps = conn.execute(
            "SELECT * FROM trace_steps WHERE request_id = ? ORDER BY seq", (request_id,)
        ).fetchall()
    finally:
        conn.close()

    payload_steps = []
    for row in steps:
        item = dict(row)
        # metadata 原样解析成对象；解析失败保留字符串，绝不丢数据
        raw = item.get("metadata")
        if raw:
            try:
                item["metadata"] = json.loads(raw)
            except json.JSONDecodeError:
                item["metadata"] = {"_raw": raw}
        for key in ("input_digest", "output_digest"):
            value = item.get(key)
            if value:
                try:
                    item[key] = json.loads(value)
                except json.JSONDecodeError:
                    pass
        payload_steps.append(item)

    summary: dict[str, int] = {}
    for step in payload_steps:
        summary[step["type"]] = summary.get(step["type"], 0) + 1

    return {
        "request_id": request_id,
        "database": str(db_path),
        "run": dict(run),
        "step_count": len(payload_steps),
        "step_types": summary,
        "steps": payload_steps,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("request_id", nargs="?", help="缺省 = 最近一条")
    parser.add_argument("-o", "--output", help="输出路径")
    parser.add_argument("--db", help="数据库路径")
    args = parser.parse_args()

    db_path = Path(args.db) if args.db else database_path()
    if not db_path.is_file():
        print(f"数据库不存在：{db_path}")
        return 1

    request_id = args.request_id
    if not request_id:
        conn = sqlite3.connect(db_path)
        row = conn.execute(
            "SELECT request_id FROM traces ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
        conn.close()
        if row is None:
            print("库里没有任何 trace。")
            return 1
        request_id = row[0]
        print(f"未指定 request_id，取最近一条：{request_id}")

    payload = export(request_id, db_path)
    output = Path(args.output) if args.output else (
        REPO_ROOT / "docs" / "traces" / f"{request_id}.json"
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    size_kb = output.stat().st_size / 1024
    print(f"已导出 {payload['step_count']} 个步骤 → {output}（{size_kb:.0f} KB）")
    for step_type, count in sorted(payload["step_types"].items(), key=lambda kv: -kv[1]):
        print(f"  {step_type:<14} {count}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
