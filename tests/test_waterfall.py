"""Predictive waterfall allocation over a fixed horizon."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from survive_cap.projection import ProjectionCurve, ProjectionPoint
from survive_cap.waterfall import LaneDemand, allocate_predictive_waterfall

HORIZON_START = date(2026, 1, 5)
HORIZON_DAYS = 5


def _curve(day_effort: dict[int, str], *, workflow_id: str = "wf") -> ProjectionCurve:
    points = tuple(
        ProjectionPoint(
            day=HORIZON_START + timedelta(days=offset),
            channel="call",
            projected_task_count=Decimal("1"),
            projected_effort=Decimal(effort),
        )
        for offset, effort in sorted(day_effort.items())
    )
    return ProjectionCurve(
        horizon_start=HORIZON_START,
        horizon_days=HORIZON_DAYS,
        points=points,
        workflow_daily_effort={workflow_id: _daily(day_effort)},
    )


def _daily(day_effort: dict[int, str]) -> dict[date, Decimal]:
    return {
        HORIZON_START + timedelta(days=offset): Decimal(effort)
        for offset, effort in day_effort.items()
    }


def _plannable(effort: str) -> dict[date, Decimal]:
    return {
        HORIZON_START + timedelta(days=offset): Decimal(effort)
        for offset in range(HORIZON_DAYS)
    }


def _lane(lane_id: str, **overrides) -> LaneDemand:
    defaults = {
        "workflow_id": lane_id,
        "workflow_name": lane_id,
        "target_count": 100,
        "active_count": 0,
        "queue_remaining": 100,
    }
    defaults.update(overrides)
    return LaneDemand(lane_id=lane_id, **defaults)


def test_accepts_until_the_day_budget_would_break():
    baseline = _curve({})
    marginal = {"a": _curve({0: "3"}, workflow_id="a")}
    result = allocate_predictive_waterfall(
        [_lane("a")],
        baseline_curve=baseline,
        marginal_curves_by_lane=marginal,
        plannable_effort_by_day=_plannable("10"),
    )
    # 3 per start on day 0, budget 10: three fit (9), the fourth would reach 12.
    assert result.recommendations[0].recommended_new_items == 3
    assert result.total_new_items == 3


def test_priority_order_is_respected_when_capacity_is_scarce():
    baseline = _curve({})
    marginal = {
        "a": _curve({0: "5"}, workflow_id="a"),
        "b": _curve({0: "5"}, workflow_id="b"),
    }
    lanes = [
        _lane("b", priority_rank=2),
        _lane("a", priority_rank=1),
    ]
    result = allocate_predictive_waterfall(
        lanes,
        baseline_curve=baseline,
        marginal_curves_by_lane=marginal,
        plannable_effort_by_day=_plannable("5"),
    )
    by_lane = {row.lane_id: row for row in result.recommendations}
    assert by_lane["a"].recommended_new_items == 1
    assert by_lane["b"].recommended_new_items == 0


def test_priority_overrides_win_over_the_lane_rank():
    baseline = _curve({})
    marginal = {
        "a": _curve({0: "5"}, workflow_id="a"),
        "b": _curve({0: "5"}, workflow_id="b"),
    }
    result = allocate_predictive_waterfall(
        [_lane("a", priority_rank=1), _lane("b", priority_rank=2)],
        baseline_curve=baseline,
        marginal_curves_by_lane=marginal,
        plannable_effort_by_day=_plannable("5"),
        priority_overrides={"b": 0},
    )
    by_lane = {row.lane_id: row for row in result.recommendations}
    assert by_lane["b"].recommended_new_items == 1
    assert by_lane["a"].recommended_new_items == 0


def test_a_lane_already_at_capacity_cannot_add_a_start():
    baseline = _curve({0: "10"}, workflow_id="a")
    marginal = {"a": _curve({0: "1"}, workflow_id="a")}
    result = allocate_predictive_waterfall(
        [_lane("a")],
        baseline_curve=baseline,
        marginal_curves_by_lane=marginal,
        plannable_effort_by_day=_plannable("10"),
    )
    assert result.recommendations[0].recommended_new_items == 0


def test_fixed_list_lane_is_bounded_by_queue_remaining():
    baseline = _curve({})
    marginal = {"a": _curve({0: "1"}, workflow_id="a")}
    result = allocate_predictive_waterfall(
        [_lane("a", lane_type="fixed_list", queue_remaining=2, target_count=100)],
        baseline_curve=baseline,
        marginal_curves_by_lane=marginal,
        plannable_effort_by_day=_plannable("10"),
    )
    assert result.recommendations[0].recommended_new_items == 2


def test_automation_only_lane_is_capacity_free():
    baseline = _curve({})
    marginal = {"a": _curve({}, workflow_id="a")}
    result = allocate_predictive_waterfall(
        [_lane("a", target_count=5)],
        baseline_curve=baseline,
        marginal_curves_by_lane=marginal,
        plannable_effort_by_day=_plannable("0"),
    )
    assert result.recommendations[0].recommended_new_items == 5


def test_global_start_cap_is_shared_across_lanes():
    baseline = _curve({})
    marginal = {
        "a": _curve({0: "1"}, workflow_id="a"),
        "b": _curve({0: "1"}, workflow_id="b"),
    }
    result = allocate_predictive_waterfall(
        [_lane("a", priority_rank=1), _lane("b", priority_rank=2)],
        baseline_curve=baseline,
        marginal_curves_by_lane=marginal,
        plannable_effort_by_day=_plannable("10"),
        max_total_starts=3,
    )
    assert result.total_new_items == 3
    assert result.recommendations[0].recommended_new_items == 3
    assert result.recommendations[1].recommended_new_items == 0


def test_disabled_lane_is_excluded():
    baseline = _curve({})
    marginal = {"a": _curve({0: "1"}, workflow_id="a")}
    result = allocate_predictive_waterfall(
        [_lane("a", enabled=False)],
        baseline_curve=baseline,
        marginal_curves_by_lane=marginal,
        plannable_effort_by_day=_plannable("10"),
    )
    assert result.recommendations == ()


def test_recommended_curve_reflects_accepted_starts():
    baseline = _curve({})
    marginal = {"a": _curve({0: "2"}, workflow_id="a")}
    result = allocate_predictive_waterfall(
        [_lane("a")],
        baseline_curve=baseline,
        marginal_curves_by_lane=marginal,
        plannable_effort_by_day=_plannable("10"),
    )
    assert result.recommended_curve.effort_by_day()[HORIZON_START] == Decimal("10")
