"""一次性导入：把旧「绑定本地目录」里的文件搬进工作区目录。

背景：2026-11-30 移除了「给已有工作区绑定本地目录」的能力。`workspaces.local_root`
列还在库里，但代码不再读它，于是那些工作区在面板上会显示为空。这个脚本把内容
**复制**进 `<data_root>/workspace-volumes/{id}`，让它们重新可见。

规则
  1. **只新增，不覆盖**：目标已存在的文件一律跳过。脚本可重复执行。
  2. 有 `local_root_prefix` 的（"选文件夹上传"时代留下的），以
     `local_root/<prefix>` 作为源根，与当初的虚拟视图保持一致。
  3. 默认跳过依赖/缓存目录（见 SKIP_DIRS）：`node_modules` 动辄几百 MB，
     而它不是用户的"内容"，重装一次比搬一次快。
  4. 默认 dry-run。加 `--apply` 才真的写盘。

用法
  python scripts/import_legacy_local_roots.py            # 预览
  python scripts/import_legacy_local_roots.py --apply    # 执行
"""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import sys
from pathlib import Path

SKIP_DIRS = {
    "node_modules",
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".next",
    "dist",
    "build",
    ".pytest_cache",
    ".ruff_cache",
    ".idea",
    ".vscode",
    ".DS_Store",
}


def database_path() -> Path:
    explicit = os.getenv("EDITH_DB_PATH")
    if explicit:
        return Path(explicit)
    data = os.getenv("ETHOS_DATA_DIR")
    if data:
        return Path(data) / "edith-v2.db"
    if os.getenv("ETHOS_DESKTOP") == "1":
        appdata = os.getenv("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(appdata) / "ETHOS" / "edith-v2.db"
    return Path.cwd() / "edith-v2.db"


def volume_root() -> Path:
    configured = os.getenv("EDITH_WORKSPACE_VOLUME_DIR")
    if configured:
        return Path(configured)
    data = os.getenv("ETHOS_DATA_DIR")
    if data:
        return Path(data) / "workspace-volumes"
    appdata = os.getenv("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(appdata) / "ETHOS" / "workspace-volumes"


def rows(db: Path) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            "SELECT workspace_id, name, local_root, local_root_prefix FROM workspaces "
            "WHERE local_root IS NOT NULL AND local_root <> ''"
        ).fetchall()
    finally:
        conn.close()


def plan(source: Path, target: Path) -> tuple[list[tuple[Path, Path]], list[str]]:
    """返回 (待复制的 (src, dst) 列表, 跳过原因列表)。"""
    files: list[tuple[Path, Path]] = []
    skipped: list[str] = []
    if not source.is_dir():
        return files, [f"源目录不存在：{source}"]

    for current, dirnames, filenames in os.walk(source):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            src = Path(current) / name
            dst = target / src.relative_to(source)
            if dst.exists():
                skipped.append(f"已存在：{dst.relative_to(target)}")
                continue
            files.append((src, dst))
    return files, skipped


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="真的写盘（默认只预览）")
    args = parser.parse_args()

    db = database_path()
    root = volume_root()
    print(f"数据库：{db}")
    print(f"工作区目录：{root}")
    if not db.is_file():
        print("数据库不存在，退出。")
        return 1

    total_files = total_bytes = 0
    for row in rows(db):
        workspace_id = row["workspace_id"]
        local_root = Path(str(row["local_root"]))
        prefix = (row["local_root_prefix"] or "").strip().strip("/")
        source = local_root / prefix if prefix else local_root
        target = root / workspace_id

        files, skipped = plan(source, target)
        size = sum(f.stat().st_size for f, _ in files if f.exists())
        total_files += len(files)
        total_bytes += size

        print(
            f"\n[{row['name']}] {workspace_id}\n"
            f"  源：{source}\n"
            f"  目标：{target}\n"
            f"  待复制 {len(files)} 个文件 / {size / 1024 / 1024:.1f} MB，"
            f"跳过 {len(skipped)} 个"
        )
        for reason in skipped[:3]:
            print(f"    · {reason}")

        if not args.apply:
            continue
        target.mkdir(parents=True, exist_ok=True)
        copied = 0
        for src, dst in files:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            copied += 1
        print(f"  已复制 {copied} 个文件")

    print(
        f"\n合计：{total_files} 个文件 / {total_bytes / 1024 / 1024:.1f} MB"
        + ("" if args.apply else "（预览，未写盘；加 --apply 执行）")
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
