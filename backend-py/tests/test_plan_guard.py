"""计划的心跳与收尾闸门：状态推进必须发生在运行中，而不是最后一刻。

守三件事：
1. 计划里有未完成项时，收尾必须被拦一次（文案要指名具体是哪几项）；
2. 计划已经收敛（全 done / blocked）时，闸门与心跳都必须彻底沉默——
   沉默是正常的，噪声会让模型学会无视它；
3. 文案有长度上限：它是每轮都进上下文的常驻提示，膨胀了就变成新的负担。
"""

from __future__ import annotations

from edith_backend.internal.agentrun.execution import (
    PLAN_HEARTBEAT_ROUNDS,
    PLAN_NUDGE_LIMIT,
    plan_completion_nudge,
    plan_heartbeat_nudge,
)
from edith_backend.internal.agentrun.run_plan import (
    STATUS_BLOCKED,
    STATUS_DONE,
    STATUS_IN_PROGRESS,
    STATUS_PENDING,
    PlanItem,
    RunPlan,
)


def _plan(items: list[PlanItem]) -> RunPlan:
    return RunPlan(request_id="r1", user_id="u1", session_id="s1", items=items)


def test_gate_names_the_unfinished_items() -> None:
    plan = _plan(
        [
            PlanItem(id="1", title="调查现有代码", status=STATUS_IN_PROGRESS),
            PlanItem(id="2", title="实现接口", status=STATUS_PENDING),
            PlanItem(id="3", title="写文档", status=STATUS_DONE, verified=True),
        ]
    )
    text = plan_completion_nudge(plan)
    assert "调查现有代码" in text
    assert "实现接口" in text
    # 已完成项在计划块里必须是打勾形态，而不是被当成待办再压一次
    assert "[x] 写文档" in text
    assert "plan_update" in text
    assert "blocked" in text


def test_gate_is_silent_when_plan_converged() -> None:
    plan = _plan(
        [
            PlanItem(id="1", title="调查", status=STATUS_DONE, verified=True),
            PlanItem(id="2", title="实现", status=STATUS_BLOCKED),
        ]
    )
    assert plan.unfinished() == []
    assert plan_completion_nudge(plan) == ""
    assert plan_heartbeat_nudge(plan) == ""


def test_gate_ignores_missing_or_empty_plan() -> None:
    assert plan_completion_nudge(None) == ""
    assert plan_heartbeat_nudge(None) == ""
    empty = _plan([])
    assert plan_completion_nudge(empty) == ""
    assert plan_heartbeat_nudge(empty) == ""


def test_heartbeat_points_at_the_next_move() -> None:
    plan = _plan([PlanItem(id="1", title="调查现有代码", status=STATUS_IN_PROGRESS)])
    text = plan_heartbeat_nudge(plan)
    assert "【计划检查】" in text
    assert "调查现有代码" in text
    # 两个动作必须写清楚：标 done（带证据）/ 标 blocked
    assert "done" in text and "blocked" in text


def test_nudges_stay_short_even_with_a_full_plan() -> None:
    items = [
        PlanItem(
            id=str(i),
            title=f"第 {i} 步：做一件需要举例说明的工作",
            status=STATUS_PENDING,
        )
        for i in range(8)
    ]
    plan = _plan(items)
    assert len(plan_heartbeat_nudge(plan)) < 900
    assert len(plan_completion_nudge(plan)) < 900


def test_nudge_budget_is_bounded() -> None:
    """提醒是「在对的时刻说一次」，不是重试机制：上限必须存在且很小。"""
    assert 1 <= PLAN_NUDGE_LIMIT <= 5
    assert PLAN_HEARTBEAT_ROUNDS >= 2
