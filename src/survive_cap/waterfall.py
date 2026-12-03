"""Predictive waterfall allocation across active lanes.

Allocation is the question "how many new items may each lane start?" given a
projected baseline, a per-day effort budget, and a priority order. The naive
answer — fill the highest-priority lane until the last day's budget breaks —
badly misallocates, because it judges a candidate by its total cost rather than
by *when* that cost lands.

The waterfall here walks lanes in priority order and, for each, tries to add one
new item at a time. A start is accepted only when both conditions hold over the
**whole horizon**:

1. no day's projected effort exceeds that day's plannable budget, and
2. the distance-weighted deviation from the daily budget strictly improves.

Both conditions are checked before the start is committed, so a lane that would
spike a single day is refused rather than accepted and repaired later. A lane
whose marginal curve is entirely automation (zero effort) is capacity-free and
fills its target directly.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from survive_cap.projection import (
    ProjectionCurve,
    ProjectionPoint,
    Workflow,
    marginal_effort_per_item,
)

ZERO = Decimal("0.00")

LANE_TYPE_FIXED_LIST = "fixed_list"
_UNRANKED = 9999


@dataclass(frozen=True, slots=True)
class LaneDemand:
    """One active lane: a workflow queue competing for a worker's capacity."""

    lane_id: str
    workflow_id: str
    workflow_name: str = ""
    priority_rank: int | None = None
    enabled: bool = True
    policy_enabled: bool = True
    lane_type: str = "steady_state"
    active_count: int = 0
    target_count: int = 0
    queue_remaining: int | None = None


@dataclass(frozen=True, slots=True)
class WaterfallRecommendation:
    lane_id: str
    workflow_id: str
    workflow_name: str
    priority_rank: int | None
    active_count: int
    target_count: int
    marginal_effort_per_item: Decimal
    projected_daily_effort: Decimal
    gap_effort: Decimal
    allocated_effort: Decimal
    recommended_new_items: int


@dataclass(frozen=True, slots=True)
class PredictiveWaterfallResult:
    recommendations: tuple[WaterfallRecommendation, ...]
    recommended_curve: ProjectionCurve

    @property
    def total_new_items(self) -> int:
        return sum(row.recommended_new_items for row in self.recommendations)


def _priority_sort_key(
    lane: LaneDemand,
    priority_overrides: Mapping[str, int] | None = None,
) -> tuple[int, str, str]:
    rank = (priority_overrides or {}).get(lane.workflow_id, lane.priority_rank)
    return (int(rank) if rank is not None else _UNRANKED, lane.workflow_name, lane.lane_id)


def _target_for_lane(lane: LaneDemand) -> int:
    return max(int(lane.target_count or 0), 0)


def _max_new_items_for_lane(
    lane: LaneDemand,
    *,
    active_count: int,
    queue_remaining: int | None,
) -> int:
    if lane.lane_type == LANE_TYPE_FIXED_LIST:
        return max(0, int(queue_remaining or 0))
    eligible = max(0, _target_for_lane(lane) - int(active_count))
    if queue_remaining is None:
        return eligible
    return min(eligible, max(0, int(queue_remaining)))


def _curve_values(
    curve: ProjectionCurve,
) -> dict[tuple[date, str], tuple[Decimal, Decimal]]:
    return {
        (point.day, point.channel): (
            Decimal(point.projected_task_count),
            Decimal(point.projected_effort),
        )
        for point in curve.points
    }


def _daily_effort(
    values: Mapping[tuple[date, str], tuple[Decimal, Decimal]],
) -> dict[date, Decimal]:
    totals: dict[date, Decimal] = defaultdict(lambda: ZERO)
    for (day, _channel), (_tasks, effort) in values.items():
        totals[day] += effort
    return dict(totals)


def _weighted_deviation(
    daily_effort: Mapping[date, Decimal],
    plannable_effort_by_day: Mapping[date, Decimal],
    *,
    horizon_start: date,
) -> Decimal:
    """Distance-weighted gap between projection and budget.

    Near days are weighted more than far days, because far-day projections rest
    on more assumptions. The weight is ``1 / day_offset``.
    """

    deviation = ZERO
    for day, target in plannable_effort_by_day.items():
        distance = Decimal(max((day - horizon_start).days, 0) + 1)
        deviation += abs(Decimal(target) - daily_effort.get(day, ZERO)) / distance
    return deviation


def _add_marginal(
    current: Mapping[tuple[date, str], tuple[Decimal, Decimal]],
    marginal: ProjectionCurve,
) -> dict[tuple[date, str], tuple[Decimal, Decimal]]:
    combined = dict(current)
    for point in marginal.points:
        key = (point.day, point.channel)
        tasks, effort = combined.get(key, (ZERO, ZERO))
        combined[key] = (
            tasks + Decimal(point.projected_task_count),
            effort + Decimal(point.projected_effort),
        )
    return combined


def _curve_from_values(
    values: Mapping[tuple[date, str], tuple[Decimal, Decimal]],
    *,
    baseline: ProjectionCurve,
) -> ProjectionCurve:
    return ProjectionCurve(
        horizon_start=baseline.horizon_start,
        horizon_days=baseline.horizon_days,
        points=tuple(
            ProjectionPoint(
                day=day,
                channel=channel,
                projected_task_count=tasks,
                projected_effort=effort,
            )
            for (day, channel), (tasks, effort) in sorted(values.items())
        ),
        workflow_daily_effort=baseline.workflow_daily_effort,
        lanes_without_history=baseline.lanes_without_history,
        overdue_items=baseline.overdue_items,
    )


def allocate_predictive_waterfall(
    lanes: list[LaneDemand] | tuple[LaneDemand, ...],
    *,
    baseline_curve: ProjectionCurve,
    marginal_curves_by_lane: Mapping[str, ProjectionCurve],
    plannable_effort_by_day: Mapping[date, Decimal],
    candidate_queue_remaining: dict[str, int] | None = None,
    max_total_starts: int | None = None,
    priority_overrides: Mapping[str, int] | None = None,
) -> PredictiveWaterfallResult:
    """Accept starts only when the whole horizon fits and deviation improves."""

    lane_rows = [
        lane
        for lane in lanes
        if lane.enabled and lane.policy_enabled
    ]
    lane_rows.sort(key=lambda row: _priority_sort_key(row, priority_overrides))

    current_values = _curve_values(baseline_curve)
    recommendations: list[WaterfallRecommendation] = []
    accepted_total = 0

    for lane in lane_rows:
        workflow_id = lane.workflow_id
        marginal_curve = marginal_curves_by_lane.get(lane.lane_id)
        marginal_total = (
            sum((point.projected_effort for point in marginal_curve.points), ZERO)
            if marginal_curve is not None
            else ZERO
        )
        baseline_workflow_days = baseline_curve.workflow_daily_effort.get(workflow_id, {})
        projected_daily = max(baseline_workflow_days.values(), default=ZERO)
        active = int(lane.active_count or 0)
        target = _target_for_lane(lane)
        queue_remaining = (
            candidate_queue_remaining.get(lane.lane_id)
            if candidate_queue_remaining is not None
            else lane.queue_remaining
        )
        cap = _max_new_items_for_lane(
            lane,
            active_count=active,
            queue_remaining=queue_remaining,
        )
        if max_total_starts is not None:
            cap = min(cap, max(int(max_total_starts) - accepted_total, 0))
        accepted = 0

        if marginal_curve is not None and marginal_total > ZERO:
            for _candidate in range(cap):
                tentative = _add_marginal(current_values, marginal_curve)
                tentative_daily = _daily_effort(tentative)
                if any(
                    tentative_daily.get(day, ZERO) > Decimal(capacity)
                    for day, capacity in plannable_effort_by_day.items()
                ):
                    break
                before = _weighted_deviation(
                    _daily_effort(current_values),
                    plannable_effort_by_day,
                    horizon_start=baseline_curve.horizon_start,
                )
                after = _weighted_deviation(
                    tentative_daily,
                    plannable_effort_by_day,
                    horizon_start=baseline_curve.horizon_start,
                )
                if after >= before:
                    break
                current_values = tentative
                accepted += 1
        elif marginal_curve is not None:
            # An all-automation workflow is capacity-free and may fill its lane.
            accepted = cap
        accepted_total += accepted

        current_daily = _daily_effort(current_values)
        gap_effort = sum(
            (
                max(Decimal(capacity) - current_daily.get(day, ZERO), ZERO)
                for day, capacity in plannable_effort_by_day.items()
            ),
            ZERO,
        )
        recommendations.append(
            WaterfallRecommendation(
                lane_id=lane.lane_id,
                workflow_id=workflow_id,
                workflow_name=lane.workflow_name,
                priority_rank=(priority_overrides or {}).get(
                    workflow_id, lane.priority_rank
                ),
                active_count=active,
                target_count=target,
                marginal_effort_per_item=marginal_total,
                projected_daily_effort=projected_daily,
                gap_effort=gap_effort,
                allocated_effort=marginal_total * accepted,
                recommended_new_items=accepted,
            )
        )

    return PredictiveWaterfallResult(
        recommendations=tuple(recommendations),
        recommended_curve=_curve_from_values(current_values, baseline=baseline_curve),
    )


def marginal_effort_by_workflow(
    workflows: Mapping[str, Workflow],
    *,
    survival_by_lane: Mapping[str, Mapping[int, Decimal]] | None = None,
    lanes_by_workflow: Mapping[str, str] | None = None,
    rates: Mapping[str, Decimal] | None = None,
) -> dict[str, Decimal]:
    """Total marginal effort per workflow, used by simple one-day callers."""

    curves = survival_by_lane or {}
    lane_by_workflow = lanes_by_workflow or {}
    return {
        workflow_id: marginal_effort_per_item(
            workflow,
            lane_curve=curves.get(lane_by_workflow.get(workflow_id, ""), {}),
            rates=rates,
        )
        for workflow_id, workflow in workflows.items()
    }


__all__ = [
    "LANE_TYPE_FIXED_LIST",
    "LaneDemand",
    "PredictiveWaterfallResult",
    "WaterfallRecommendation",
    "allocate_predictive_waterfall",
    "marginal_effort_by_workflow",
]
