"""Shell Job 记录的持久化：让"后台任务结束了吗、退出码是多少"跨实例可查。

与 `process_store` 的分工（**不能合并成一份文件**）：

- `process_store` 记的是**活进程索引**（pid / create_time / executable），回答
  "这个 pid 现在还归不归我管"；`BackgroundRegistry.list()` 一旦发现进程没了就
  主动摘除并落盘，所以它天然不保留终态。
- 这里记的是**执行历史**（job_id / 状态 / 退出码 / 日志路径），回答"刚才那条
  命令到底成了没有"。终态必须保留，否则 `status` 只能回答 running / not found。

合并写逻辑也不同：进程台账按 pid 合并（pid 是它的主键），这里按 job_id 合并
（pid 会复用，job_id 不会）。两套主键混在一个文件里，必然出现"删了一条历史
却顺带抹掉一个活进程"。

**写失败不阻塞执行**：Job 是观测手段，记不上账只损失可诊断性；已启动的进程
不能因为写历史失败而被回滚。**读失败一律当没有记录**：宁可少一条历史，也
不能凭半截 JSON 推断任务状态。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from pathlib import Path

from ...config import data_root
from . import process_store

logger = logging.getLogger(__name__)

#: 记录格式版本。加字段时用它分流，而不是猜旧文件长什么样。
VERSION = 1

_JOBS_NAME = "shell-jobs.json"


def _root() -> Path:
    return data_root() / "sandbox"


def ledger_path() -> Path:
    return _root() / _JOBS_NAME


def load() -> list[dict]:
    """读取 Job 记录；任何异常都返回空列表（只留日志）。"""
    path = ledger_path()
    try:
        raw = path.read_text("utf-8")
    except FileNotFoundError:
        return []
    except OSError as exc:
        logger.warning("shell_job_ledger_unreadable path=%s error=%s", path, exc)
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        # 与进程台账不同：这里**不做**损坏备份。历史记录损坏不涉及杀进程，
        # 留一个 .corrupt 文件只会让 sandbox 目录越积越多；日志里写明即可。
        logger.warning("shell_job_ledger_corrupt path=%s error=%s", path, exc)
        return []
    rows = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        logger.warning("shell_job_ledger_unexpected_shape path=%s", path)
        return []
    return [
        row
        for row in rows
        if isinstance(row, dict) and isinstance(row.get("job_id"), str)
    ]


def _merge(
    disk_rows: list[dict],
    rows: list[dict],
    instance_id: str,
    replace_ids: frozenset[str],
) -> list[dict]:
    """本实例的记录整批替换，其他实例的保留，`replace_ids` 允许显式覆盖别人的行。

    为什么需要"整批替换 + 保留别人"：两个后端实例共享同一个数据目录时，
    后写的快照不能把对方刚记下的历史抹掉——那会让"任务失败"在另一侧消失。
    """
    merged: dict[str, dict] = {}
    for row in disk_rows:
        job_id = row["job_id"]
        if instance_id and row.get("instance_id") == instance_id:
            continue
        if job_id in replace_ids:
            continue
        merged[job_id] = row
    for row in rows:
        merged[row["job_id"]] = row
    return list(merged.values())


def save(
    rows: list[dict],
    *,
    instance_id: str = "",
    replace_ids: frozenset[str] | set[str] = frozenset(),
) -> bool:
    """原子写入。返回是否成功；失败只记日志，由调用方决定是否继续。

    - `instance_id` 非空 → 合并写（保留其他实例的历史）；
    - `instance_id` 为空 → 整文件覆盖（只用于测试与清空）；
    - `replace_ids` → 允许覆盖其他实例写的那几条（启动恢复标 UNKNOWN 用）。
    """
    path = ledger_path()
    tmp: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # 与进程台账共用同一把跨进程锁：两处都是"读-合并-整文件替换"，各用一把锁
        # 无法阻止 A 写进程台账、B 写 Job 台账时的目录级竞态；共用后临界区只有
        # 几毫秒，换来的是两个文件永远各自完整。
        with process_store.locked() as acquired:
            if not acquired:
                logger.warning("shell_job_ledger_lock_timeout path=%s", path)
                return False
            payload = (
                _merge(load(), rows, instance_id, frozenset(replace_ids))
                if instance_id
                else rows
            )
            fd, tmp = tempfile.mkstemp(
                dir=str(path.parent), prefix=".shell-jobs-", suffix=".tmp"
            )
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(
                    {"version": VERSION, "jobs": payload},
                    handle,
                    ensure_ascii=False,
                )
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        return True
    except OSError as exc:
        logger.warning("shell_job_ledger_write_failed path=%s error=%s", path, exc)
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return False


def clear() -> bool:
    """清空历史（测试与运维重置用；不影响活进程台账）。"""
    return save([])


def audit(record: dict) -> None:
    """Job 侧的重大事件留痕：与进程审计同一个 JSONL，按 `action` 区分。"""
    process_store.audit({"source": "shell_job", **record})


__all__ = [
    "VERSION",
    "audit",
    "clear",
    "ledger_path",
    "load",
    "save",
]
