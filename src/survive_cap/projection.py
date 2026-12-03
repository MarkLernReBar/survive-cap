"""Multi-step capacity projection from survival curves and effort weights.

A projection walks every in-flight item from its current step to the end of the
workflow, dates each remaining step, and prices it:

    projected effort of a step
        = P(item reaches that step | it reached its current step)
        * channel effort weight

The probability term is what separates an honest forecast from one that simply
multiplies item count by full-workflow cost. It is a **conditional** reach
probability: ``P(reach target) / P(reach current)``. An item already past step
three should not pay the survival cost of steps one through three twice.

Two scheduling details matter for overload:

* Effort-bearing steps land only on open days, so a step due on a Saturday is
  pushed to the next open day rather than silently overloading the weekend.
* Steps that were already due before the horizon start are *overdue*. Stacking
  a whole backlog onto the first horizon day produces a phantom spike, so the
  backlog is spread across the first open days with a bounded per-day budget.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

from survive_cap.survival import (
    CENSORED_STATUSES,
    SurvivalObservation,
    estimate_survival,
)
from survive_cap.weights import (
    CHANNEL_EFFORT,
    DEFAULT_HORIZON_DAYS,
    channel_rates,
    effort_for_channel,
    normalize_channel,
)

ZERO = Decimal("0.00")
ONE = Decimal("1.00")

DEFAULT_OVERDUE_CATCH_UP_DAYS = 5

DELAY_DAYS = "days"
DELAY_HOURS = "hours"
DELAY_IMMEDIATE = "immediate"

# Monday=0 .. Sunday=6. Effort-bearing steps do not schedule on weekends.
_WEEKEND = frozenset({5, 6})


@dataclass(frozen=True, slots=True)
class WorkflowStep:
    """One step of a workflow definition."""

    step_number: int
    channel: str = "other"
    delay_value: int = 0
    delay_unit: str = DELAY_DAYS
    requires_effort: bool = False
    send_on_weekday: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "step_number", int(self.step_number))
        object.__setattr__(self, "channel", normalize_channel(self.channel) or "other")
        object.__setattr__(self, "delay_value", max(int(self.delay_value), 0))
        object.__setattr__(self, "delay_unit", str(self.delay_unit or DELAY_DAYS).strip().lower())
        object.__setattr__(self, "requires_effort", bool(self.requires_effort))
        if self.send_on_weekday is not None:
            weekday = int(self.send_on_weekday)
            if not 0 <= weekday <= 6:
                raise ValueError("send_on_weekday must be in 0..6")
            object.__setattr__(self, "send_on_weekday", weekday)


@dataclass(frozen=True, slots=True)
class Workflow:
    """An ordered workflow definition."""

    workflow_id: str
    steps: tuple[WorkflowStep, ...]

    def __post_init__(self) -> None:
        ordered = tuple(sorted(self.steps, key=lambda step: step.step_number))
        object.__setattr__(self, "steps", ordered)

    @property
    def max_step(self) -> int:
        return max((step.step_number for step in self.steps), default=0)

    def steps_after(self, current_step: int) -> tuple[WorkflowStep, ...]:
        return tuple(step for step in self.steps if step.step_number > int(current_step))


@dataclass(frozen=True, slots=True)
class ItemState:
    """One in-flight item, as read from workflow history."""

    item_id: str
    workflow_id: str
    lane_id: str
    current_step: int
    last_action_at: datetime
    status: str = "active"


@dataclass(frozen=True, slots=True)
class ProjectionPoint:
    day: date
    channel: str
    projected_task_count: Decimal
    projected_effort: Decimal


@dataclass(frozen=True, slots=True)
class ProjectionCurve:
    horizon_start: date
    horizon_days: int
    points: tuple[ProjectionPoint, ...]
    workflow_daily_effort: Mapping[str, Mapping[date, Decimal]]
    # Lanes projected with survival ONE because no observed curve exists. A
    # consumer must label the forecast as an upper bound for these lanes rather
    # than presenting the assumption as fact.
    lanes_without_history: tuple[str, ...] = ()
    overdue_items: int = 0

    @property
    def is_upper_bound(self) -> bool:
        return bool(self.lanes_without_history)

    def effort_by_day(self) -> dict[date, Decimal]:
        totals: dict[date, Decimal] = defaultdict(lambda: ZERO)
        for point in self.points:
            totals[point.day] += point.projected_effort
        return dict(totals)


# --------------------------------------------------------------------------- #
# Calendar helpers
# --------------------------------------------------------------------------- #


def is_open_day(day: date) -> bool:
    return day.weekday() not in _WEEKEND


def next_open_day(day: date) -> date:
    candidate = day
    while not is_open_day(candidate):
        candidate += timedelta(days=1)
    return candidate


def advance_open_days(day: date, count: int) -> date:
    """Move forward ``count`` open days from ``day`` (``day`` itself if open)."""

    current = next_open_day(day)
    for _ in range(max(int(count), 0)):
        current = next_open_day(current + timedelta(days=1))
    return current


def open_days_between(start: date, end: date) -> list[date]:
    days: list[date] = []
    candidate = next_open_day(start)
    while candidate < end:
        days.append(candidate)
        candidate = next_open_day(candidate + timedelta(days=1))
    return days


def roll_to_weekday(day: date, weekday: int | None) -> date:
    if weekday is None:
        return day
    return day + timedelta(days=(int(weekday) - day.weekday()) % 7)


def scheduled_datetime(base: datetime, step: WorkflowStep) -> datetime:
    """Date one step relative to an anchor, respecting open days."""

    delay = max(int(step.delay_value), 0)
    unit = step.delay_unit
    if unit == DELAY_IMMEDIATE:
        candidate = base
        day = base.date()
    elif unit == DELAY_HOURS:
        candidate = base + timedelta(hours=delay)
        day = candidate.date()
    elif step.requires_effort:
        day = advance_open_days(base.date(), delay)
        candidate = datetime.combine(day, base.timetz())
    else:
        candidate = base + timedelta(days=delay)
        day = candidate.date()
    day = roll_to_weekday(day, step.send_on_weekday)
    if step.requires_effort:
        day = advance_open_days(day, 0)
    return datetime.combine(day, base.timetz())


def conditional_survival(
    curve: Mapping[int, Decimal],
    *,
    current_step_number: int,
    target_step_number: int,
) -> Decimal:
    """``P(reach target | reach current)``, clamped to ``[0, 1]``.

    A missing point reads as probability one, which makes an unestimated curve
    an upper bound rather than a zero that silently erases work.
    """

    if target_step_number <= current_step_number:
        return ONE
    target = max(min(Decimal(curve.get(target_step_number, ONE)), ONE), ZERO)
    current = max(min(Decimal(curve.get(current_step_number, ONE)), ONE), ZERO)
    if current <= ZERO:
        return ZERO
    return max(min(target / current, ONE), ZERO)


# --------------------------------------------------------------------------- #
# Projection
# --------------------------------------------------------------------------- #


def _catch_up_days_for_overdue(
    overdue: Iterable[tuple[datetime, str, Decimal]],
    *,
    open_days: list[date],
    effort_by_day: Mapping[date, Decimal] | None,
) -> dict[str, date]:
    """Assign each overdue item a catch-up day.

    ``overdue`` carries ``(original due timestamp, item id, first-step effort)``.
    The most overdue item is placed first. With a per-day effort budget the
    backlog fills each open day up to its budget before moving on; a day always
    receives at least one item so the walk cannot stall. Without a budget the
    backlog is spread round-robin over the first ``DEFAULT_OVERDUE_CATCH_UP_DAYS``
    open days. Anything that does not fit inside the horizon lands on the last
    open day so it stays visible rather than being dropped.
    """

    ordered = sorted(overdue, key=lambda item: (item[0], item[1]))
    assignment: dict[str, date] = {}
    if not ordered or not open_days:
        return assignment
    if effort_by_day is None:
        window = open_days[:DEFAULT_OVERDUE_CATCH_UP_DAYS] or open_days
        for index, (_, item_id, _) in enumerate(ordered):
            assignment[item_id] = window[index % len(window)]
        return assignment

    last = len(open_days) - 1
    day_index = 0
    placed_effort = ZERO
    placed_count = 0

    def budget(index: int) -> Decimal:
        return max(Decimal(effort_by_day.get(open_days[index], ZERO)), ZERO)

    for _, item_id, first_step_effort in ordered:
        while day_index < last and budget(day_index) <= ZERO:
            day_index += 1
            placed_effort = ZERO
            placed_count = 0
        while (
            day_index < last
            and placed_count > 0
            and placed_effort + first_step_effort > budget(day_index)
        ):
            day_index += 1
            placed_effort = ZERO
            placed_count = 0
            while day_index < last and budget(day_index) <= ZERO:
                day_index += 1
        assignment[item_id] = open_days[day_index]
        placed_effort += first_step_effort
        placed_count += 1
    return assignment


def _curve_from_schedules(
    schedules: Iterable[tuple[str, date, str, Decimal, Decimal]],
    *,
    horizon_start: date,
    horizon_days: int,
    lanes_without_history: tuple[str, ...] = (),
    overdue_items: int = 0,
) -> ProjectionCurve:
    horizon_end = horizon_start + timedelta(days=horizon_days)
    values: dict[tuple[date, str], tuple[Decimal, Decimal]] = {}
    by_workflow: dict[str, dict[date, Decimal]] = defaultdict(
        lambda: defaultdict(lambda: ZERO)
    )
    for workflow_id, day, channel, task_count, effort in schedules:
        if not (horizon_start <= day < horizon_end):
            continue
        key = (day, channel)
        existing_tasks, existing_effort = values.get(key, (ZERO, ZERO))
        values[key] = (existing_tasks + task_count, existing_effort + effort)
        by_workflow[workflow_id][day] += effort
    points = tuple(
        ProjectionPoint(
            day=day,
            channel=channel,
            projected_task_count=tasks,
            projected_effort=effort,
        )
        for (day, channel), (tasks, effort) in sorted(values.items())
    )
    return ProjectionCurve(
        horizon_start=horizon_start,
        horizon_days=horizon_days,
        points=points,
        workflow_daily_effort={key: dict(value) for key, value in by_workflow.items()},
        lanes_without_history=tuple(lanes_without_history),
        overdue_items=int(overdue_items),
    )


def project_items(
    items: Iterable[ItemState],
    workflows: Mapping[str, Workflow],
    survival_by_lane: Mapping[str, Mapping[int, Decimal]] | None = None,
    *,
    horizon_start: date,
    horizon_days: int = DEFAULT_HORIZON_DAYS,
    rates: Mapping[str, Decimal] | None = None,
    catch_up_effort_by_day: Mapping[date, Decimal] | None = None,
) -> ProjectionCurve:
    """Walk every in-flight item from its current step through the horizon."""

    horizon_days = max(int(horizon_days), 1)
    horizon_end = horizon_start + timedelta(days=horizon_days)
    curves = survival_by_lane or {}
    resolved_rates = channel_rates(rates) if rates is not None else dict(CHANNEL_EFFORT)

    item_rows = tuple(items)
    lanes_seen = {str(item.lane_id or "").strip() for item in item_rows}
    lanes_without_history = tuple(
        sorted(lane for lane in lanes_seen if lane and lane not in curves)
    )

    prepared: list[tuple[ItemState, tuple[WorkflowStep, ...], datetime, Mapping[int, Decimal]]] = []
    overdue: list[tuple[datetime, str, Decimal]] = []
    for item in item_rows:
        workflow = workflows.get(str(item.workflow_id))
        if workflow is None:
            continue
        remaining = workflow.steps_after(int(item.current_step))
        if not remaining:
            continue
        lane_curve = curves.get(str(item.lane_id), {})
        first_anchor = scheduled_datetime(item.last_action_at, remaining[0])
        prepared.append((item, remaining, first_anchor, lane_curve))
        if first_anchor.date() < horizon_start:
            first_step = remaining[0]
            overdue.append(
                (
                    first_anchor,
                    item.item_id,
                    (
                        conditional_survival(
                            lane_curve,
                            current_step_number=int(item.current_step),
                            target_step_number=first_step.step_number,
                        )
                        * effort_for_channel(first_step.channel, resolved_rates)
                        if first_step.requires_effort
                        else ZERO
                    ),
                )
            )

    catch_up_days = _catch_up_days_for_overdue(
        overdue,
        open_days=(
            open_days_between(horizon_start, horizon_end) if overdue else []
        ),
        effort_by_day=catch_up_effort_by_day,
    )

    schedules: list[tuple[str, date, str, Decimal, Decimal]] = []
    for item, remaining, first_anchor, lane_curve in prepared:
        current_number = int(item.current_step)
        anchor = first_anchor
        for index, step in enumerate(remaining):
            if index == 0 and anchor.date() < horizon_start:
                catch_up_day = catch_up_days.get(item.item_id, horizon_start)
                if step.requires_effort:
                    catch_up_day = advance_open_days(catch_up_day, 0)
                anchor = datetime.combine(catch_up_day, anchor.timetz())
            elif index > 0:
                anchor = scheduled_datetime(anchor, step)
            if not step.requires_effort:
                continue
            probability = conditional_survival(
                lane_curve,
                current_step_number=current_number,
                target_step_number=step.step_number,
            )
            effort = probability * effort_for_channel(step.channel, resolved_rates)
            schedules.append(
                (
                    str(item.workflow_id),
                    anchor.date(),
                    step.channel,
                    probability,
                    effort,
                )
            )
    return _curve_from_schedules(
        schedules,
        horizon_start=horizon_start,
        horizon_days=horizon_days,
        lanes_without_history=lanes_without_history,
        overdue_items=len(overdue),
    )


def marginal_curve_for_item(
    workflow: Workflow,
    *,
    lane_curve: Mapping[int, Decimal] | None = None,
    horizon_start: date,
    horizon_days: int = DEFAULT_HORIZON_DAYS,
    rates: Mapping[str, Decimal] | None = None,
) -> ProjectionCurve:
    """Return the dated per-channel effort curve added by one fresh item."""

    horizon_days = max(int(horizon_days), 1)
    curve = lane_curve or {}
    resolved_rates = channel_rates(rates) if rates is not None else dict(CHANNEL_EFFORT)
    anchor = datetime.combine(horizon_start, datetime.min.time())
    schedules: list[tuple[str, date, str, Decimal, Decimal]] = []
    for step in workflow.steps:
        anchor = scheduled_datetime(anchor, step)
        if not step.requires_effort:
            continue
        probability = max(min(Decimal(curve.get(step.step_number, ONE)), ONE), ZERO)
        effort = probability * effort_for_channel(step.channel, resolved_rates)
        schedules.append(
            (
                str(workflow.workflow_id),
                anchor.date(),
                step.channel,
                probability,
                effort,
            )
        )
    return _curve_from_schedules(
        schedules,
        horizon_start=horizon_start,
        horizon_days=horizon_days,
    )


def marginal_effort_per_item(
    workflow: Workflow,
    *,
    lane_curve: Mapping[int, Decimal] | None = None,
    rates: Mapping[str, Decimal] | None = None,
) -> Decimal:
    """Total remaining effort one fresh item adds, before scheduling."""

    curve = lane_curve or {}
    resolved_rates = channel_rates(rates) if rates is not None else dict(CHANNEL_EFFORT)
    return sum(
        (
            max(min(Decimal(curve.get(step.step_number, ONE)), ONE), ZERO)
            * effort_for_channel(step.channel, resolved_rates)
            for step in workflow.steps
            if step.requires_effort
        ),
        ZERO,
    )


def survival_curve_for_lane(
    observations: Iterable[SurvivalObservation | tuple[int, object]],
    *,
    max_step: int,
) -> Mapping[int, Decimal]:
    """Convenience wrapper: estimate a lane curve, empty when history is thin."""

    return estimate_survival(observations, max_step=max_step).curve


__all__ = [
    "CENSORED_STATUSES",
    "DEFAULT_OVERDUE_CATCH_UP_DAYS",
    "DELAY_DAYS",
    "DELAY_HOURS",
    "DELAY_IMMEDIATE",
    "ItemState",
    "ProjectionCurve",
    "ProjectionPoint",
    "Workflow",
    "WorkflowStep",
    "advance_open_days",
    "conditional_survival",
    "is_open_day",
    "marginal_curve_for_item",
    "marginal_effort_per_item",
    "next_open_day",
    "open_days_between",
    "project_items",
    "roll_to_weekday",
    "scheduled_datetime",
    "survival_curve_for_lane",
]
