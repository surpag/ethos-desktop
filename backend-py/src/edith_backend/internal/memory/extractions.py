"""抽取登记表的访问器（`memory_extractions`）。

这张表不是业务数据，它解决的是「后台任务」这种形态自带的三个问题：

1. **幂等**：`request_id` 主键 + `INSERT OR IGNORE`，同一个 run 提交多少次都只抽一次。
   重连、事件重放、两个订阅者同时触发，全都靠这一条挡住——应用层的 if 判断挡不住。
2. **丢失可见**：进程退出时还在 `running` 的行，下次启动会变成 `interrupted`。
   不做这件事的话，任务消失得和「本来就没有候选」一模一样。
3. **可归因**：候选数 / 通过数 / 失败原因 / 耗时都在这里，排查时不用翻 trace。

刻意**不**记录抽取出的内容：内容在 `memories` 与 `memory_evidence` 里，
再存一份就是第四份事实，早晚漂移。
"""

from __future__ import annotations

import json
import logging

import aiosqlite

logger = logging.getLogger(__name__)

STATUS_PENDING = "pending"
STATUS_RUNNING = "running"
STATUS_DONE = "done"
STATUS_SKIPPED = "skipped"
STATUS_FAILED = "failed"
STATUS_INTERRUPTED = "interrupted"

# 可被 `mark` 更新的计数列白名单：列名要拼进 SQL，只能来自这里。
_COUNTERS = ("candidates", "judged", "accepted", "pending_conf", "rejected")

_COLUMNS = (
    "request_id",
    "user_id",
    "session_id",
    "workspace_id",
    "status",
    "candidates",
    "judged",
    "accepted",
    "pending_conf",
    "rejected",
    "error",
    "metrics",
    "started_at",
    "finished_at",
)


class ExtractionLog:
    """`memory_extractions` 的读写门面。"""

    def __init__(self, db: aiosqlite.Connection) -> None:
        self._db = db

    async def claim(
        self,
        *,
        request_id: str,
        user_id: str,
        session_id: str,
        workspace_id: str = "",
    ) -> bool:
        """抢占一次抽取。返回 False 表示这个 run 已经抽过（或正在抽）。"""
        await self._db.execute(
            """
            INSERT OR IGNORE INTO memory_extractions
                (request_id, user_id, session_id, workspace_id, status, started_at)
            VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            """,
            (request_id, user_id, session_id, workspace_id, STATUS_RUNNING),
        )
        cursor = await self._db.execute("SELECT changes()")
        row = await cursor.fetchone()
        await cursor.close()
        await self._db.commit()
        return bool(row and int(row[0]) > 0)

    async def mark(
        self,
        request_id: str,
        status: str,
        *,
        candidates: int | None = None,
        judged: int | None = None,
        accepted: int | None = None,
        pending_conf: int | None = None,
        rejected: int | None = None,
        error: str = "",
        metrics: dict | None = None,
        finished: bool = False,
    ) -> None:
        """更新状态与计数。只写传了的字段，避免把已有计数覆盖成 0。"""
        assignments = ["status = ?"]
        params: list[object] = [status]

        # 列名是字面量（不是外部输入），拼进 SQL 是安全的；_COUNTERS 只用于文档化
        for column, value in (
            ("candidates", candidates),
            ("judged", judged),
            ("accepted", accepted),
            ("pending_conf", pending_conf),
            ("rejected", rejected),
        ):
            if value is not None:
                assignments.append(f"{column} = ?")
                params.append(int(value))
        if error:
            assignments.append("error = ?")
            params.append(error[:500])
        if metrics is not None:
            assignments.append("metrics = ?")
            params.append(json.dumps(metrics, ensure_ascii=False))
        if finished:
            assignments.append("finished_at = CURRENT_TIMESTAMP")

        params.append(request_id)
        await self._db.execute(
            f"UPDATE memory_extractions SET {', '.join(assignments)} WHERE request_id = ?",
            tuple(params),
        )
        await self._db.commit()

    async def get(self, request_id: str) -> dict | None:
        cursor = await self._db.execute(
            f"SELECT {', '.join(_COLUMNS)} FROM memory_extractions WHERE request_id = ?",
            (request_id,),
        )
        row = await cursor.fetchone()
        await cursor.close()
        return dict(zip(_COLUMNS, row)) if row else None

    async def recent(self, user_id: str, limit: int = 20) -> list[dict]:
        """最近若干次抽取（排查「这个用户的记忆为什么没涨」的入口）。"""
        cursor = await self._db.execute(
            f"SELECT {', '.join(_COLUMNS)} FROM memory_extractions "
            "WHERE user_id = ? ORDER BY started_at DESC, request_id DESC LIMIT ?",
            (user_id, max(1, int(limit))),
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [dict(zip(_COLUMNS, row)) for row in rows]

    async def recover_interrupted(self) -> int:
        """启动时把上一进程遗留的未完成行标成 interrupted，返回条数。

        不自动补跑：补跑的前提是「会话消息仍然完整」，而「哪些已经抽过」这件事
        在没有水位记录的情况下说不清。**显式记下来**比假装恢复更有用。
        """
        cursor = await self._db.execute(
            "UPDATE memory_extractions SET status = ?, error = ?, "
            "       finished_at = CURRENT_TIMESTAMP "
            " WHERE status IN (?, ?)",
            (
                STATUS_INTERRUPTED,
                "process exited before extraction finished",
                STATUS_PENDING,
                STATUS_RUNNING,
            ),
        )
        recovered = cursor.rowcount
        await self._db.commit()
        if recovered:
            logger.warning("memory_extraction_interrupted count=%d", recovered)
        return int(recovered or 0)
