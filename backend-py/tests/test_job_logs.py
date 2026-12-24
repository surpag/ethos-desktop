"""后台日志的读取与回收。

三条不变量：

1. **单次读取有硬上限**（8KB）——日志不能整段进上下文；
2. **按字节切分不能产生乱码**——中文构建日志被切开时，行首不能出现 `�`；
3. **回收只删"确实没人用"的文件**——正在写的、仍被 Job 引用的都不能碰。
"""

from __future__ import annotations

import os
import time

from edith_backend.internal.sandbox import job_logs


def _write(path, data: bytes, *, age_seconds: float = 0) -> None:
    path.write_bytes(data)
    if age_seconds:
        stamp = time.time() - age_seconds
        os.utime(path, (stamp, stamp))


def test_tail_reads_only_last_chunk(tmp_path) -> None:
    log = tmp_path / "big.log"
    _write(log, b"a" * (1024 * 1024 - 12) + b"TAIL-MARKER!")

    result = job_logs.read_tail(log)
    assert result["totalBytes"] == 1024 * 1024
    assert result["truncated"] is True
    assert result["text"].endswith("TAIL-MARKER!")
    # 8KB 上限：按字节读，不按字符——所以这里用字节长度判断
    assert len(result["text"].encode("utf-8")) <= job_logs.DEFAULT_TAIL_BYTES


def test_tail_small_file_is_complete(tmp_path) -> None:
    log = tmp_path / "small.log"
    _write(log, "build ok\n".encode())
    result = job_logs.read_tail(log)
    assert result["text"] == "build ok\n"
    assert result["truncated"] is False
    assert result["offset"] == 0


def test_missing_file_is_empty_not_error(tmp_path) -> None:
    result = job_logs.read_tail(tmp_path / "nope.log")
    assert result["text"] == ""
    assert result["totalBytes"] == 0


def test_incremental_offset_returns_only_new_bytes(tmp_path) -> None:
    log = tmp_path / "run.log"
    _write(log, b"line-1\n")

    first = job_logs.read_since(log, 0)
    assert first["text"] == "line-1\n"
    assert first["hasMore"] is False

    # 再读一次：没有新内容就什么都不给（避免重复内容反复进上下文）
    again = job_logs.read_since(log, first["nextOffset"])
    assert again["text"] == ""

    with log.open("ab") as handle:
        handle.write(b"line-2\n")
    third = job_logs.read_since(log, first["nextOffset"])
    assert third["text"] == "line-2\n"
    assert third["nextOffset"] > first["nextOffset"]
    assert third["totalBytes"] == len("line-1\nline-2\n".encode())


def test_offset_past_end_falls_back_to_tail(tmp_path) -> None:
    """文件被轮转/截断后，旧游标不能返回一段错位内容。"""
    log = tmp_path / "rotated.log"
    _write(log, b"fresh\n")
    result = job_logs.read_since(log, 999999)
    assert result["offset"] == 0
    assert result["text"] == "fresh\n"
    assert result["hasMore"] is False


def test_utf8_boundary_is_not_corrupted(tmp_path) -> None:
    """恰好切在中文多字节字符中间时，行首不能出现替换字符。"""
    log = tmp_path / "cjk.log"
    body = ("构建成功\n" * 2000).encode("utf-8")
    _write(log, body)

    result = job_logs.read_tail(log, max_bytes=1001)
    assert "\ufffd" not in result["text"]
    assert result["text"]


def test_read_limit_is_clamped(tmp_path) -> None:
    log = tmp_path / "cap.log"
    _write(log, b"x" * (64 * 1024))
    result = job_logs.read_tail(log, max_bytes=10 * 1024 * 1024)
    assert len(result["text"]) <= job_logs.MAX_READ_BYTES


def test_prune_skips_recent_and_kept_files(tmp_path) -> None:
    old = tmp_path / "old.log"
    fresh = tmp_path / "fresh.log"
    kept = tmp_path / "kept.log"
    _write(old, b"x" * 100, age_seconds=7200)
    _write(fresh, b"x" * 100)
    _write(kept, b"x" * 100, age_seconds=7200)

    stats = job_logs.prune(tmp_path, ttl_seconds=3600, keep={str(kept)})
    assert stats["removed"] == 1
    assert not old.exists()
    assert fresh.exists(), "最近写过的文件不能删（进程可能还在写）"
    assert kept.exists(), "仍被 Job 引用的日志不能删"


def test_prune_enforces_total_budget_oldest_first(tmp_path) -> None:
    files = []
    for index in range(5):
        path = tmp_path / f"log-{index}.log"
        # 越大越老，确保"从最旧开始删"是可验证的
        _write(path, b"x" * (1024 * 1024), age_seconds=7200 - index * 60)
        files.append(path)

    stats = job_logs.prune(tmp_path, max_total_bytes=2 * 1024 * 1024)
    assert stats["totalBytes"] <= 2 * 1024 * 1024
    assert stats["removed"] >= 3
    assert files[-1].exists(), "最新的那条应当保留"
