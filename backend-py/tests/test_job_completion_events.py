"""后台任务的完成通知：入队、一次性消费、注入文案。

这组用例守的是"**不重复、不膨胀、不误导**"：

- 一条完成事件只通知一次（重复通知会让模型以为任务又完成了一遍）；
- 通知里不放日志正文（否则等于用新的膨胀源换掉旧的轮询）；
- 通知里必须明确"先看日志，不要重跑原命令"（这是模型的第一反应）。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from edith_backend.internal.agentrun.execution import _render_job_events
from edith_backend.internal.sandbox import job_store, jobs, processes

OWNER = ("u1", "s1")


@pytest.fixture(autouse=True)
def clean_state(tmp_path, monkeypatch):
    monkeypatch.setenv("ETHOS_DATA_DIR", str(tmp_path))
    jobs.reset()
    job_store.clear()
    try:
        yield
    finally:
        jobs.reset()
        job_store.clear()
        processes.release_all()


def test_drain_returns_event_exactly_once() -> None:
    job = jobs.create(OWNER, pid=101, cmd="npm run build", cwd="/home/user")
    jobs.finish(job.job_id, 0)

    first = jobs.drain_completed(OWNER)
    assert [item.job_id for item in first] == [job.job_id]
    assert first[0].status == jobs.JobStatus.EXITED
    assert jobs.drain_completed(OWNER) == []


def test_failed_and_stopped_jobs_are_reported() -> None:
    failed = jobs.create(OWNER, pid=102, cmd="python build.py", cwd="/home/user")
    jobs.finish(failed.job_id, 3)
    stopped = jobs.create(OWNER, pid=103, cmd="npm run dev", cwd="/home/user")
    jobs.mark_stopped(OWNER, 103)

    drained = {item.job_id: item.status for item in jobs.drain_completed(OWNER)}
    assert drained == {
        failed.job_id: jobs.JobStatus.FAILED,
        stopped.job_id: jobs.JobStatus.STOPPED,
    }


def test_events_are_owner_scoped() -> None:
    job = jobs.create(OWNER, pid=104, cmd="ls", cwd="/home/user")
    jobs.finish(job.job_id, 0)
    assert jobs.drain_completed(("u2", "s9")) == []
    assert len(jobs.drain_completed(OWNER)) == 1


def test_gone_job_is_reported_as_unknown() -> None:
    job = jobs.create(OWNER, pid=105, cmd="sleep 9", cwd="/home/user")
    jobs.mark_gone(OWNER, 105)
    events = jobs.drain_completed(OWNER)
    assert events[0].status == jobs.JobStatus.UNKNOWN
    assert events[0].exit_code is None


def test_pending_queue_is_capped() -> None:
    """通知队列有上限，但**历史记录不受影响**。"""
    created: list[str] = []
    for index in range(jobs.MAX_COMPLETED_EVENTS + 5):
        job = jobs.create(OWNER, pid=200 + index, cmd=f"c{index}", cwd="/home/user")
        jobs.finish(job.job_id, 0)
        created.append(job.job_id)

    events = jobs.drain_completed(OWNER)
    assert len(events) == jobs.MAX_COMPLETED_EVENTS
    # 保留的是最近的一批：最后创建的那条一定在里面，最早的那条已被挤出队列
    assert events[-1].job_id == created[-1]
    assert created[0] not in {item.job_id for item in events}
    # 历史仍是全量（没有被通知队列的上限牵连）
    assert len(jobs.list_jobs(OWNER)) == jobs.MAX_COMPLETED_EVENTS + 5


def test_render_keeps_facts_and_drops_log_body() -> None:
    sample = [
        SimpleNamespace(
            job_id="job_aaa",
            cmd="npm run build",
            status="failed",
            exit_code=1,
            duration_ms=42300,
        ),
        SimpleNamespace(
            job_id="job_bbb",
            cmd="python -m http.server 8123",
            status="exited",
            exit_code=0,
            duration_ms=7300,
        ),
    ]
    text = _render_job_events(sample)

    assert "job_aaa" in text and "exit=1" in text and "42.3s" in text
    assert "job_bbb" in text and "exit=0" in text
    # 明确的动作指引：先看日志、不要重跑
    assert "shell_job(action='logs'" in text
    assert "不要重复执行原命令" in text
    assert len(text) < 600, "完成通知必须保持短小"


def test_render_truncates_long_command_and_list() -> None:
    long_cmd = "python build.py " + "--flag " * 40
    sample = [
        SimpleNamespace(
            job_id=f"job_{index}",
            cmd=long_cmd,
            status="exited",
            exit_code=0,
            duration_ms=1000,
        )
        for index in range(7)
    ]
    text = _render_job_events(sample)

    assert "其余 2 个" in text, "超出上限时要告诉模型剩下的去哪看"
    assert long_cmd.strip() not in text, "超长命令必须截断"
    assert len(text) < 1200
