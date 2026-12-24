"""后台任务的「下一步」引导：类型判定与文案。

这组用例守的是**建议的方向性**，不是措辞：
- 常驻服务绝不能被告知「用 wait 等它结束」——那是在等进程退出，等不到服务就绪；
- 明确的固定等待必须能被认出来（否则提示永远不会触发）；
- 看起来像但其实不是等待的命令不能被误判（否则模型会收到无意义的建议）。
"""

from __future__ import annotations

import pytest

from edith_backend.internal.sandbox.job_guidance import (
    JOB_KIND_SERVER,
    JOB_KIND_TASK,
    JOB_KIND_UNKNOWN,
    classify,
    looks_like_sleep_wait,
    next_step,
    sleep_wait_hint,
)


@pytest.mark.parametrize(
    "command",
    [
        "pytest -q tests",
        "npm test",
        "npm run build",
        "cargo build --release",
        "go test ./...",
        "make all",
        "tsc --noEmit",
        "pip install -r requirements.txt",
        "vite build",
    ],
)
def test_finite_tasks_are_classified_as_task(command: str) -> None:
    assert classify(command) == JOB_KIND_TASK


@pytest.mark.parametrize(
    "command",
    [
        "python3 -m http.server 8000",
        "npm run dev",
        "npm start",
        "uvicorn app:app --port 9000",
        "flask run --port 5000",
        "php -S 127.0.0.1:8000",
        "docker run -p 8080:80 nginx",
    ],
)
def test_servers_are_classified_as_server(command: str) -> None:
    assert classify(command) == JOB_KIND_SERVER


def test_test_file_named_server_is_still_a_task() -> None:
    """`pytest tests/test_server.py` 里也有 "server"——顺序错了就会把测试当服务。"""
    assert classify("pytest tests/test_server.py") == JOB_KIND_TASK


@pytest.mark.parametrize("command", ["python main.py", "echo hi", "sleep 5", ""])
def test_unknown_commands_stay_unknown(command: str) -> None:
    assert classify(command) == JOB_KIND_UNKNOWN


def test_task_next_step_points_at_wait() -> None:
    text = next_step(JOB_KIND_TASK, job_id="job_abc", max_wait_ms=30000)
    assert "job_abc" in text
    assert "shell_job(action='wait'" in text
    assert "30000" in text


def test_server_next_step_forbids_wait() -> None:
    """最关键的一条：常驻服务的提示必须明确说「不要 wait」，并给出替代动作。"""
    text = next_step(JOB_KIND_SERVER, job_id="job_abc", max_wait_ms=30000)
    assert "job_abc" in text
    assert "不要" in text and "wait" in text
    assert "logs" in text
    # 必须给出可执行的替代路径，否则模型只能又回到 sleep
    assert "探测" in text or "curl" in text


def test_unknown_next_step_covers_both_branches() -> None:
    text = next_step(JOB_KIND_UNKNOWN, job_id="job_abc", max_wait_ms=30000)
    assert "wait" in text and "logs" in text


@pytest.mark.parametrize(
    "command",
    [
        "sleep 3",
        "sleep 0.5",
        "sleep 2s",
        "sleep 3 && curl -sf http://127.0.0.1:8000/",
        "cd app && sleep 5",
        "echo ready; sleep 2; echo done",
        "timeout /t 5",
        "Start-Sleep -Seconds 2",
    ],
)
def test_explicit_waits_are_detected(command: str) -> None:
    assert looks_like_sleep_wait(command) is True


@pytest.mark.parametrize(
    "command",
    [
        'python -c "import time; time.sleep(3)"',
        "grep -rn sleep src/",
        "cat sleep.txt",
        "echo sleeping",
        "timeout 5 curl -s http://127.0.0.1/",
        "npm run build",
        "",
    ],
)
def test_non_wait_commands_are_not_detected(command: str) -> None:
    assert looks_like_sleep_wait(command) is False


def test_sleep_hint_lists_running_jobs() -> None:
    text = sleep_wait_hint([("job_aaa", "python3 -m http.server 8000")])
    assert "job_aaa" in text
    assert "http.server" in text
    # 两类任务都要给出去：提示不能替模型做类型判断
    assert "wait" in text and "logs" in text
    assert len(text) < 500, "提示必须短：它每轮都可能出现"
