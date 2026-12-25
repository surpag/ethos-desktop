"""后台任务的记录层：状态、退出码、终态保留。

**为什么不能复用 `BackgroundRegistry`**：它是"活进程索引"，`list()` 发现进程
退出就 `pop` 并落盘——那正是我们丢失状态证据的地方。同一个动作在台账眼里是
"清理"，在任务管理眼里是"刚拿到最重要的那条事实"。所以这里单独记一份：

    registry（活索引）  ──退出──►  jobs（历史，保留终态）

调用关系是单向的：进程台账在摘除条目时调 `mark_gone` 补一条终态，Job 侧从不
回头改台账。这样即使 Job 写入失败，进程管理也不会被拖坏。

三条判据（与 PR 计划一致，代码里也写一遍，避免以后被"优化"掉）：

1. **退出码只在同进程内可信**：由 `processes.reap()` 拿到 `returncode` 后回传。
   后端重启后被恢复的 Job 一律 `UNKNOWN + exit_code=None`，**不许猜成 0**。
2. **被我们 kill 的 Job 以 `STOPPED` 为准**：Windows 上 `taskkill /F` 常回 1，
   拿它判 `FAILED` 会把"用户主动停掉"记成"任务失败"。
3. **终态不覆盖**：先到先得。`mark_gone` 只处理仍是 `RUNNING` 的 Job，避免把
   reap 已经写入的真实退出码冲成 `UNKNOWN`。
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from enum import StrEnum

from . import job_store

logger = logging.getLogger(__name__)

#: 归属键，与 `processes.Owner` 同一形状（(user_id, session_id)）。
Owner = tuple[str, str]


class JobStatus(StrEnum):
    RUNNING = "running"
    EXITED = "exited"
    FAILED = "failed"
    STOPPED = "stopped"
    TIMED_OUT = "timed_out"
    #: 无法判断：进程消失但拿不到退出码（重启、被外部杀、pid 被复用）。
    UNKNOWN = "unknown"


TERMINAL = frozenset(
    {JobStatus.EXITED, JobStatus.FAILED, JobStatus.STOPPED, JobStatus.UNKNOWN}
)

#: 每会话保留的历史条数上限。Job 只是诊断材料，不是审计底账——审计在
#: `isolation` 那边，这里保留够复盘最近几次任务即可。
MAX_JOBS_PER_OWNER = 50
#: 终态记录的最长保留时间（秒）。
JOB_TTL_SECONDS = 24 * 3600
#: 待注入的完成事件上限（**只影响待通知队列，不影响历史记录**）。
#: 上限存在的理由：模型只可能在下一两轮里处理这些事件，攒多了等于灌噪声，
#: 而且每条都要占上下文。
MAX_COMPLETED_EVENTS = 20


@dataclass
class Job:
    """一次后台执行的记录。`job_id` 是模型可见标识，`pid` 只是底层信息。"""

    job_id: str
    user_id: str
    session_id: str
    pid: int
    cmd: str
    #: 虚拟路径（`/home/user/...`），与 `BackgroundProcess.cwd` 同一口径。
    cwd: str
    started_at: float
    status: str = JobStatus.RUNNING
    exit_code: int | None = None
    finished_at: float | None = None
    #: 虚拟路径；模型可以直接交给 read_file 之外的日志读取接口。
    log_path: str = ""
    #: 记录它的后端实例，用来区分"本实例的任务"与"上次运行留下的历史"。
    instance_id: str = ""
    #: 终态来源：`reap` / `kill` / `gone` / `recovered`。排查时先看这个。
    note: str = ""

    @property
    def finished(self) -> bool:
        return self.status in TERMINAL

    @property
    def duration_ms(self) -> int | None:
        if self.finished_at is None:
            return None
        return round((self.finished_at - self.started_at) * 1000)

    def to_row(self) -> dict:
        row = asdict(self)
        row["status"] = str(self.status)
        return row

    @classmethod
    def from_row(cls, row: dict) -> "Job":
        return cls(
            job_id=str(row["job_id"]),
            user_id=str(row.get("user_id") or ""),
            session_id=str(row.get("session_id") or ""),
            pid=int(row.get("pid") or 0),
            cmd=str(row.get("cmd") or ""),
            cwd=str(row.get("cwd") or ""),
            started_at=float(row.get("started_at") or 0.0),
            status=JobStatus(str(row.get("status") or JobStatus.UNKNOWN)),
            exit_code=row.get("exit_code"),
            finished_at=row.get("finished_at"),
            log_path=str(row.get("log_path") or ""),
            instance_id=str(row.get("instance_id") or ""),
            note=str(row.get("note") or ""),
        )


class JobRegistry:
    """进程内 Job 表 + 落盘。线程安全：`reap` 回调与工具调用来自不同线程。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, Job] = {}
        #: 待注入的完成事件（按 owner 分桶，只存 job_id）。**不落盘**：重启后
        #: 补发几天前的"任务完成"只会让模型对当前状态判断出错。
        self._completed: dict[Owner, list[str]] = {}
        self.instance_id = uuid.uuid4().hex

    # ---- 写入 ----

    def create(
        self,
        owner: Owner,
        *,
        pid: int,
        cmd: str,
        cwd: str,
        log_path: str = "",
    ) -> Job:
        job = Job(
            job_id=f"job_{uuid.uuid4().hex[:12]}",
            user_id=owner[0],
            session_id=owner[1],
            pid=pid,
            cmd=cmd,
            cwd=cwd,
            log_path=log_path,
            started_at=time.time(),
            instance_id=self.instance_id,
        )
        with self._lock:
            self._jobs[job.job_id] = job
            self._persist_locked()
        return job

    def finish(self, job_id: str, exit_code: int | None) -> Job | None:
        """进程自然退出：`exit_code` 是唯一可信来源。终态不覆盖。"""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            if job.finished:
                return job
            self._apply_exit_locked(job, exit_code)
            self._persist_locked()
            self._enqueue_completed_locked(job)
            return job

    def finish_pid(self, owner: Owner, pid: int, exit_code: int | None) -> Job | None:
        """按 `(owner, pid)` 给仍在 RUNNING 的任务补终态（退出码来自沙箱 rc 文件）。

        用途：`BackgroundRegistry.list()` 比后台监控 task 先看到会话后台任务退出时，
        由台账直接把真实退出码落到 Job，避免 `mark_gone` 把它记成 UNKNOWN。
        终态不覆盖的规则与 `finish` 相同。
        """
        with self._lock:
            job = self._running_by_pid_locked(owner, pid)
            if job is None:
                return None
            self._apply_exit_locked(job, exit_code)
            self._persist_locked()
            self._enqueue_completed_locked(job)
            return job

    @staticmethod
    def _apply_exit_locked(job: Job, exit_code: int | None) -> None:
        job.exit_code = exit_code
        if exit_code is None:
            job.status = JobStatus.UNKNOWN
            job.note = "exit_code_missing"
        elif exit_code == 0:
            job.status = JobStatus.EXITED
            job.note = "reap"
        else:
            job.status = JobStatus.FAILED
            job.note = "reap"
        job.finished_at = time.time()

    def mark_stopped(self, owner: Owner, pid: int) -> Job | None:
        """被我们主动终止：状态以 STOPPED 为准，exit_code 只作参考（不填）。"""
        return self._finish_by_pid(owner, pid, JobStatus.STOPPED, "kill")

    def mark_timed_out(self, owner: Owner, pid: int) -> Job | None:
        return self._finish_by_pid(owner, pid, JobStatus.TIMED_OUT, "timeout")

    def mark_gone(self, owner: Owner, pid: int) -> Job | None:
        """台账发现进程没了，但没有退出码。只补 `still RUNNING` 的那一条。"""
        return self._finish_by_pid(owner, pid, JobStatus.UNKNOWN, "gone")

    def _finish_by_pid(
        self, owner: Owner, pid: int, status: JobStatus, note: str
    ) -> Job | None:
        with self._lock:
            job = self._running_by_pid_locked(owner, pid)
            if job is None:
                return None
            job.status = status
            job.finished_at = time.time()
            job.note = note
            self._persist_locked()
            self._enqueue_completed_locked(job)
            return job

    def _enqueue_completed_locked(self, job: Job) -> None:
        """终态产生时入队，供下一轮模型请求前注入（只入队一次）。"""
        owner = (job.user_id, job.session_id)
        queue = self._completed.setdefault(owner, [])
        if job.job_id in queue:
            queue.remove(job.job_id)
        queue.append(job.job_id)
        if len(queue) > MAX_COMPLETED_EVENTS:
            del queue[: len(queue) - MAX_COMPLETED_EVENTS]

    def drain_completed(self, owner: Owner) -> list[Job]:
        """取走"自上次取走后新完成"的 Job（消费即清空，不重复通知）。"""
        with self._lock:
            job_ids = self._completed.pop(owner, [])
            return [self._jobs[job_id] for job_id in job_ids if job_id in self._jobs]

    def _running_by_pid_locked(self, owner: Owner, pid: int) -> Job | None:
        for job in self._jobs.values():
            if (
                job.pid == pid
                and job.user_id == owner[0]
                and job.session_id == owner[1]
                and not job.finished
            ):
                return job
        return None

    # ---- 读取 ----

    def get(self, owner: Owner, job_id: str) -> Job | None:
        """按 job_id 取。归属不符返回 None（不泄露其它会话的任务）。"""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or (job.user_id, job.session_id) != owner:
                return None
            return job

    def find_running(self, owner: Owner, pid: int) -> Job | None:
        """按 pid 找仍在跑的 Job。

        用途是"刚启动完，把 job_id 交给模型"：`start_process` 的返回值在工具层
        组装，而 Job 是在沙箱层创建的，只能借 pid 对齐。找不到返回 None——
        Job 写入失败不该让启动本身失败。
        """
        with self._lock:
            return self._running_by_pid_locked(owner, pid)

    def list(self, owner: Owner) -> list[Job]:
        with self._lock:
            jobs = [
                job
                for job in self._jobs.values()
                if (job.user_id, job.session_id) == owner
            ]
        return sorted(jobs, key=lambda job: job.started_at, reverse=True)

    # ---- 维护 ----

    def sweep(
        self,
        *,
        max_per_owner: int = MAX_JOBS_PER_OWNER,
        ttl_seconds: float = JOB_TTL_SECONDS,
    ) -> int:
        """淘汰过旧/过多的终态记录。`RUNNING` 永不淘汰。"""
        deadline = time.time() - ttl_seconds
        with self._lock:
            buckets: dict[Owner, list[Job]] = {}
            for job in self._jobs.values():
                buckets.setdefault((job.user_id, job.session_id), []).append(job)

            dropped: list[str] = []
            for jobs in buckets.values():
                terminal = sorted(
                    (job for job in jobs if job.finished),
                    key=lambda job: job.finished_at or job.started_at,
                    reverse=True,
                )
                for index, job in enumerate(terminal):
                    too_many = index >= max_per_owner
                    too_old = (job.finished_at or job.started_at) < deadline
                    if too_many or too_old:
                        dropped.append(job.job_id)
            for job_id in dropped:
                self._jobs.pop(job_id, None)
            if dropped:
                self._persist_locked()
        return len(dropped)

    def recover(self) -> int:
        """把上一次运行留下的 `RUNNING` 记录标成 `UNKNOWN`。

        为什么不能标 `FAILED`：我们没有退出码，也没有证据说明它失败；进程完全
        可能还在跑（`main.py` 的语义是"run 结束不回收"）。把"无法判断"写成
        "失败"会在下次排查时指向错误的方向。
        """
        rows = job_store.load()
        stale = [
            row
            for row in rows
            if row.get("instance_id") != self.instance_id
            and str(row.get("status")) == JobStatus.RUNNING
        ]
        if not stale:
            return 0
        now = time.time()
        for row in stale:
            row["status"] = str(JobStatus.UNKNOWN)
            row["finished_at"] = now
            row["note"] = "recovered_after_restart"
        job_store.save(
            stale,
            instance_id=self.instance_id,
            replace_ids={row["job_id"] for row in stale},
        )
        job_store.audit(
            {"action": "jobs_recovered", "count": len(stale), "job_ids": [r["job_id"] for r in stale]}
        )
        return len(stale)

    def reset(self) -> None:
        """清空内存表与待通知队列（测试用）。不删磁盘历史。"""
        with self._lock:
            self._jobs.clear()
            self._completed.clear()

    # ---- 内部 ----

    def _persist_locked(self) -> None:
        rows = [job.to_row() for job in self._jobs.values()]
        job_store.save(rows, instance_id=self.instance_id)


#: 模块级单例：工具层、进程台账、`reap` 回调共用同一份，跨实例可见。
registry = JobRegistry()


def create(owner: Owner, *, pid: int, cmd: str, cwd: str, log_path: str = "") -> Job:
    return registry.create(owner, pid=pid, cmd=cmd, cwd=cwd, log_path=log_path)


def finish(job_id: str, exit_code: int | None) -> Job | None:
    return registry.finish(job_id, exit_code)


def finish_pid(owner: Owner, pid: int, exit_code: int | None) -> Job | None:
    return registry.finish_pid(owner, pid, exit_code)


def mark_stopped(owner: Owner, pid: int) -> Job | None:
    return registry.mark_stopped(owner, pid)


def mark_timed_out(owner: Owner, pid: int) -> Job | None:
    return registry.mark_timed_out(owner, pid)


def mark_gone(owner: Owner, pid: int) -> Job | None:
    return registry.mark_gone(owner, pid)


def get(owner: Owner, job_id: str) -> Job | None:
    return registry.get(owner, job_id)


def find_running(owner: Owner, pid: int) -> Job | None:
    return registry.find_running(owner, pid)


def list_jobs(owner: Owner) -> list[Job]:
    return registry.list(owner)


def drain_completed(owner: Owner) -> list[Job]:
    return registry.drain_completed(owner)


def sweep(**kwargs) -> int:
    return registry.sweep(**kwargs)


def recover() -> int:
    return registry.recover()


def reset() -> None:
    registry.reset()


__all__ = [
    "JOB_TTL_SECONDS",
    "MAX_COMPLETED_EVENTS",
    "MAX_JOBS_PER_OWNER",
    "Job",
    "JobRegistry",
    "JobStatus",
    "Owner",
    "TERMINAL",
    "create",
    "drain_completed",
    "find_running",
    "finish",
    "finish_pid",
    "get",
    "list_jobs",
    "mark_gone",
    "mark_stopped",
    "mark_timed_out",
    "recover",
    "registry",
    "reset",
    "sweep",
]
