"""后台任务日志的读取与回收。

**写入侧刻意不改**（仍是进程直接重定向到文件），原因记在 `local.py` 的
`_spawn` 附近：`DEVNULL` 会让 srt 秒退（"起了又没了、端口从未监听"），
`PIPE` 则要求父进程持续读，否则子进程写满缓冲就阻塞——一个构建日志就足以
把服务卡死。所以上限只能作用在**读取**和**回收**两处：

- 读取：单次 ≤ 8KB，按字节从尾部/游标读，不把整个文件载入内存；
- 回收：只删"已过保留期且不在被写"的旧文件，从不碰正在写的句柄。

**UTF-8 边界**：按字节切分必然可能切在一个多字节字符中间。这里丢掉开头的
续字节（`0b10xxxxxx`）再解码，否则模型会看到行首冒出 `�`，进而误判编码坏了。
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

logger = logging.getLogger(__name__)

#: 模型单次能拿到的日志量。与工具结果的 12000 字符裁剪不是一回事：那个是
#: 结果定型，这里是"读多少"。8KB ≈ 200 行构建输出，足够判断成败。
DEFAULT_TAIL_BYTES = 8 * 1024
MAX_READ_BYTES = 8 * 1024

#: 单个 `.isolation-logs` 目录的总量上限。超过后按 mtime 从旧到新删。
MAX_DIR_BYTES = 256 * 1024 * 1024
#: 日志保留期。与 Job 记录的 24 小时对齐：记录没了、日志还在，等于留下孤儿文件。
LOG_TTL_SECONDS = 24 * 3600
#: 最近几分钟内被写过的文件一律不删：mtime 只能证明"刚才写过"，不能证明
#: "进程已经退出"，删掉一个仍在写的文件在 Windows 上还会直接失败。
_QUIET_SECONDS = 5 * 60

_LOG_DIR_NAME = ".isolation-logs"


def _decode(raw: bytes) -> str:
    """解码字节块，跳开落在多字节字符中间的续字节。"""
    start = 0
    while start < len(raw) and (raw[start] & 0xC0) == 0x80:
        start += 1
    return raw[start:].decode("utf-8", errors="replace")


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def read_tail(path: Path, max_bytes: int = DEFAULT_TAIL_BYTES) -> dict:
    """读文件尾部。返回 `{text, totalBytes, offset, truncated}`。"""
    max_bytes = max(1, min(int(max_bytes), MAX_READ_BYTES))
    total = _size(path)
    if total <= 0:
        return {"text": "", "totalBytes": 0, "offset": 0, "truncated": False}
    start = max(0, total - max_bytes)
    try:
        with path.open("rb") as handle:
            handle.seek(start)
            raw = handle.read()
    except OSError as exc:
        logger.warning("job_log_read_failed path=%s error=%s", path, exc)
        return {"text": f"<log unreadable: {exc}>", "totalBytes": total, "offset": start,
                "truncated": start > 0}
    return {
        "text": _decode(raw),
        "totalBytes": total,
        "offset": start,
        "truncated": start > 0,
    }


def read_since(path: Path, offset: int, max_bytes: int = MAX_READ_BYTES) -> dict:
    """从字节游标读增量。返回 `{text, totalBytes, offset, nextOffset, hasMore}`。

    `offset > totalBytes` 视为文件被轮转/截断：退回到尾部重新读，并把
    `offset` 标成实际起点，模型据此知道自己拿到的不是"从原来那里继续"。
    """
    max_bytes = max(1, min(int(max_bytes), MAX_READ_BYTES))
    total = _size(path)
    want = max(0, int(offset))
    if want > total:
        want = max(0, total - max_bytes)
    start = want
    try:
        with path.open("rb") as handle:
            handle.seek(start)
            raw = handle.read(max_bytes)
    except OSError as exc:
        logger.warning("job_log_read_failed path=%s error=%s", path, exc)
        return {"text": f"<log unreadable: {exc}>", "totalBytes": total, "offset": start,
                "nextOffset": start, "hasMore": False}
    next_offset = start + len(raw)
    return {
        "text": _decode(raw),
        "totalBytes": total,
        "offset": start,
        "nextOffset": next_offset,
        "hasMore": next_offset < total,
    }


def prune(
    root: Path,
    *,
    max_total_bytes: int = MAX_DIR_BYTES,
    ttl_seconds: float = LOG_TTL_SECONDS,
    keep: set[str] | None = None,
) -> dict:
    """回收旧日志。只删"过了保留期"或"超额时最旧的"文件。

    `keep` 是绝对路径集合（仍被引用的日志），即使很旧也不删——删掉一个
    `RUNNING` 任务的日志，下次查状态就只剩空结果，看起来像任务从未运行。
    """
    keep = keep or set()
    now = time.time()
    files: list[tuple[float, int, Path]] = []
    try:
        entries = list(root.iterdir())
    except OSError:
        return {"removed": 0, "freedBytes": 0, "totalBytes": 0}

    for entry in entries:
        try:
            if not entry.is_file() or str(entry) in keep:
                continue
            stat = entry.stat()
        except OSError:
            continue
        files.append((stat.st_mtime, stat.st_size, entry))

    files.sort(key=lambda item: item[0])
    total = sum(item[1] for item in files)
    removed = 0
    freed = 0
    for mtime, size, path in files:
        if now - mtime < _QUIET_SECONDS:
            continue
        expired = now - mtime > ttl_seconds
        over_budget = total > max_total_bytes
        if not (expired or over_budget):
            continue
        try:
            path.unlink()
        except OSError as exc:
            logger.warning("job_log_prune_failed path=%s error=%s", path, exc)
            continue
        removed += 1
        freed += size
        total -= size
    if removed:
        logger.info(
            "job_log_pruned dir=%s removed=%d freed_bytes=%d remaining_bytes=%d",
            root,
            removed,
            freed,
            total,
        )
    return {"removed": removed, "freedBytes": freed, "totalBytes": total}


def prune_under(base: Path, **kwargs) -> dict:
    """在 `base` 下找出所有 `.isolation-logs` 目录逐个回收（后端退出时调用）。"""
    removed = 0
    freed = 0
    total = 0
    try:
        # 用 rglob 而不是固定层级的 glob：沙箱根的实际层级由 user/session 决定，
        # 写死 `*/*` 会在层级变化时静默失效（回收就此不生效，且没人会发现）。
        candidates = [p for p in base.rglob(_LOG_DIR_NAME) if p.is_dir()]
    except OSError:
        candidates = []
    for directory in candidates:
        stats = prune(directory, **kwargs)
        removed += stats["removed"]
        freed += stats["freedBytes"]
        total += stats["totalBytes"]
    return {"removed": removed, "freedBytes": freed, "totalBytes": total}


__all__ = [
    "DEFAULT_TAIL_BYTES",
    "LOG_TTL_SECONDS",
    "MAX_DIR_BYTES",
    "MAX_READ_BYTES",
    "prune",
    "prune_under",
    "read_since",
    "read_tail",
    "usage",
]
