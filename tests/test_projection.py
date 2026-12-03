"""Projection: conditional survival, open-day scheduling, overdue catch-up."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from survive_cap.projection import (
    DEFAULT_OVERDUE_CATCH_UP_DAYS,
    ItemState,
    Workflow,
    WorkflowStep,
    advance_open_days,
    conditional_survival,
    is_open_day,
    marginal_curve_for_item,
    marginal_effort_per_item,
    next_open_day,
    open_days_between,
    project_items,
    scheduled_datetime,
)

CURVE = {1: Decimal("1"), 2: Decimal("0.9"), 3: Decimal("0.6")}


def test_conditional_survival_is_a_ratio_of_reach_probabilities():
    assert conditional_survival(CURVE, current_step_number=1, target_step_number=3) == Decimal(
        "0.6"
    )
    assert conditional_survival(CURVE, current_step_number=2, target_step_number=3) == Decimal(
        "0.6"
    ) / Decimal("0.9")


def test_conditional_survival_is_one_for_past_targets_and_missing_curves():
    assert conditional_survival(CURVE, current_step_number=3, target_step_number=2) == Decimal(1)
    assert conditional_survival({}, current_step_number=1, target_step_number=4) == Decimal(1)


def test_conditional_survival_clamps_a_zero_current_reach():
    assert conditional_survival({1: Decimal("0")}, current_step_number=1, target_step_number=2) == (
        Decimal("0")
    )


def test_open_day_calendar():
    saturday = date(2026, 1, 3)
    assert not is_open_day(saturday)
    assert next_open_day(saturday) == date(2026, 1, 5)
    assert advance_open_days(saturday, 0) == date(2026, 1, 5)
    assert advance_open_days(date(2026, 1, 5), 2) == date(2026, 1, 7)
    days = open_days_between(date(2026, 1, 5), date(2026, 1, 12))
    assert all(is_open_day(day) for day in days)
    assert days == [date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7), date(2026, 1, 8), date(2026, 1, 9)]


def test_effort_bearing_step_rolls_off_the_weekend():
    base = datetime(2026, 1, 3, 9, 0)  # Saturday
    step = WorkflowStep(1, channel="call", delay_value=0, requires_effort=True)
    assert scheduled_datetime(base, step).date() == date(2026, 1, 5)


def test_send_on_weekday_rolls_forward():
    base = datetime(2026, 1, 5, 9, 0)  # Monday
    step = WorkflowStep(1, channel="call", send_on_weekday=2)  # Wednesday
    assert scheduled_datetime(base, step).date() == date(2026, 1, 7)


def test_projection_prices_only_reached_steps(tiny_workflow):
    items = [
        ItemState(
            item_id=f"i{index}",
            workflow_id="wf-tiny",
            lane_id="lane-x",
            current_step=1,
            last_action_at=datetime(2026, 1, 5, 9, 0),
        )
        for index in range(4)
    ]
    projection = project_items(
        items,
        {"wf-tiny": tiny_workflow},
        {"lane-x": CURVE},
        horizon_start=date(2026, 1, 5),
        horizon_days=10,
    )
    # step 3 conditional = 0.6, channel social 0.5 -> 0.3 per item
    total = sum((point.projected_effort for point in projection.points), Decimal("0.00"))
    assert total == Decimal("1.20")
    assert projection.lanes_without_history == ()
    assert projection.is_upper_bound is False


def test_missing_survival_curve_is_flagged_as_upper_bound(tiny_workflow):
    items = [
        ItemState(
            item_id="i0",
            workflow_id="wf-tiny",
            lane_id="lane-unknown",
            current_step=0,
            last_action_at=datetime(2026, 1, 5, 9, 0),
        )
    ]
    projection = project_items(
        items,
        {"wf-tiny": tiny_workflow},
        {},
        horizon_start=date(2026, 1, 5),
        horizon_days=10,
    )
    assert projection.lanes_without_history == ("lane-unknown",)
    assert projection.is_upper_bound is True


def _one_step_workflow() -> Workflow:
    return Workflow(
        workflow_id="wf-one",
        steps=(WorkflowStep(1, channel="call", delay_value=0, requires_effort=True),),
    )


def _overdue_items(count: int) -> list[ItemState]:
    return [
        ItemState(
            item_id=f"i{index}",
            workflow_id="wf-one",
            lane_id="lane-x",
            current_step=0,
            last_action_at=datetime(2025, 12, 1, 9, 0),
        )
        for index in range(count)
    ]


def test_overdue_items_are_spread_not_stacked():
    # Every item is due well before the horizon; without a budget they must not
    # all land on the horizon's first open day.
    items = _overdue_items(5)
    projection = project_items(
        items,
        {"wf-one": _one_step_workflow()},
        {"lane-x": {}},
        horizon_start=date(2026, 1, 5),
        horizon_days=10,
    )
    assert projection.overdue_items == 5
    horizon_open = open_days_between(date(2026, 1, 5), date(2026, 1, 15))
    window = set(horizon_open[:DEFAULT_OVERDUE_CATCH_UP_DAYS])
    used_days = {point.day for point in projection.points}
    assert used_days <= window
    assert len(used_days) > 1


def test_overdue_catch_up_respects_a_per_day_budget():
    items = _overdue_items(3)
    open_days = open_days_between(date(2026, 1, 5), date(2026, 1, 15))
    budget = {day: Decimal("1") for day in open_days}
    projection = project_items(
        items,
        {"wf-one": _one_step_workflow()},
        {"lane-x": {}},
        horizon_start=date(2026, 1, 5),
        horizon_days=10,
        catch_up_effort_by_day=budget,
    )
    # The single step costs 1.0 and the budget is 1.0/day, so one item per day.
    overdue_days = sorted({point.day for point in projection.points})
    assert overdue_days == [date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7)]


def test_marginal_curve_and_total(tiny_workflow):
    curve = marginal_curve_for_item(
        tiny_workflow,
        lane_curve=CURVE,
        horizon_start=date(2026, 1, 5),
        horizon_days=10,
    )
    assert sum((point.projected_effort for point in curve.points), Decimal("0.00")) == Decimal(
        "1.30"
    )
    assert marginal_effort_per_item(tiny_workflow, lane_curve=CURVE) == Decimal("1.30")


def test_workflow_orders_steps_and_selects_remaining(tiny_workflow):
    shuffled = Workflow(
        workflow_id="wf-tiny",
        steps=(
            WorkflowStep(3, channel="social", requires_effort=True),
            WorkflowStep(1, channel="call", requires_effort=True),
            WorkflowStep(2, channel="auto_message"),
        ),
    )
    assert [step.step_number for step in shuffled.steps] == [1, 2, 3]
    assert [step.step_number for step in shuffled.steps_after(1)] == [2, 3]
    assert shuffled.max_step == 3
