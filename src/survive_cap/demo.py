"""A runnable proof of the four claims in this library.

The demo constructs a synthetic longitudinal cohort with completions, early
exits, and censored in-flight items, then walks the full pipeline:

1. a Kaplan-Meier reach curve versus the naive all-steps upper bound;
2. a horizon projection that prices only the steps an item will reach;
3. a digest-verified snapshot optimization, including a rejected tamper;
4. transition capacity admission with an optimistic commit conflict.

It returns ``0`` on success and raises if an expected invariant fails, so
``survive-cap demo`` and ``PYTHONPATH=src python3 examples/demo.py`` are both
checks, not just narration.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import cast

from survive_cap.optimizer import (
    SnapshotError,
    optimize_snapshot,
    seal_snapshot_payload,
    snapshot_from_payload,
)
from survive_cap.projection import (
    ItemState,
    Workflow,
    WorkflowStep,
    project_items,
)
from survive_cap.survival import (
    MIN_HISTORY,
    SurvivalObservation,
    estimate_survival,
    kaplan_meier_reach_curve,
    upper_bound_curve,
)
from survive_cap.transitions import (
    BudgetState,
    CapacityCommitmentConflict,
    CommitmentLedger,
    TransitionDemand,
    TransitionLane,
)
from survive_cap.weights import DEFAULT_HORIZON_DAYS, channel_rates

WORKER = "owner@example.com"
WORKFLOW_ID = "wf-retention"


def _line(title: str) -> None:
    print()
    print("=" * 72)
    print(title)
    print("=" * 72)


def _cohort() -> list[SurvivalObservation]:
    """A 12-item cohort: completions, observed exits, and censored in-flight."""

    observations: list[SurvivalObservation] = []
    observations += [SurvivalObservation(4, "completed") for _ in range(6)]
    observations += [SurvivalObservation(2, "exited") for _ in range(2)]
    observations += [SurvivalObservation(3, "cancelled")]
    observations += [SurvivalObservation(2, "active") for _ in range(2)]
    observations += [SurvivalObservation(1, "paused")]
    return observations


def _workflow() -> Workflow:
    return Workflow(
        workflow_id=WORKFLOW_ID,
        steps=(
            WorkflowStep(1, channel="call", delay_value=0, requires_effort=True),
            WorkflowStep(2, channel="auto_message", delay_value=0),
            WorkflowStep(3, channel="social", delay_value=2, requires_effort=True),
            WorkflowStep(4, channel="call", delay_value=3, requires_effort=True),
        ),
    )


def _demo_survival() -> dict[int, Decimal]:
    _line("1. Kaplan-Meier reach curve vs. the naive all-steps bound")
    observations = _cohort()
    estimate = estimate_survival(observations, max_step=4)
    curve = kaplan_meier_reach_curve(observations, max_step=4)
    upper = upper_bound_curve(4)

    print(f"observations           : {estimate.observations}")
    print(f"informative (>= {MIN_HISTORY})    : {estimate.informative_observations}")
    print(f"source                 : {estimate.source}")
    print()
    print(f"{'step':>4}  {'P(reach)':>10}  {'naive':>10}")
    for step in range(1, 5):
        print(f"{step:>4}  {str(curve[step]):>10}  {str(upper[step]):>10}")
    assert curve[1] == Decimal("1.000000")
    assert curve[4] < Decimal("1.000000")
    assert estimate.source == "history"
    return curve


def _demo_projection(curve: dict[int, Decimal]) -> None:
    _line("2. Horizon projection: survived steps only")
    workflow = _workflow()
    horizon_start = date(2026, 1, 5)
    items = [
        ItemState(
            item_id=f"item-{index}",
            workflow_id=WORKFLOW_ID,
            lane_id="lane-alpha",
            current_step=1,
            last_action_at=datetime(2026, 1, 5, 9, 0),
        )
        for index in range(10)
    ]
    projection = project_items(
        items,
        {WORKFLOW_ID: workflow},
        {"lane-alpha": curve},
        horizon_start=horizon_start,
        horizon_days=DEFAULT_HORIZON_DAYS,
        rates=channel_rates(),
    )
    rates = channel_rates()
    naive_per_item = sum(
        (
            rates[step.channel]
            for step in workflow.steps
            if step.requires_effort
        ),
        Decimal("0.00"),
    )
    naive_total = naive_per_item * len(items)
    projected_total = sum(
        (point.projected_effort for point in projection.points), Decimal("0.00")
    )
    print(f"items                  : {len(items)}")
    print(f"naive effort (all steps): {naive_total}")
    print(f"survival-weighted effort: {projected_total}")
    print(f"overcount avoided      : {naive_total - projected_total}")
    print(f"overdue items          : {projection.overdue_items}")
    assert projected_total < naive_total


def _snapshot_payload() -> dict[str, object]:
    horizon_start = date(2026, 1, 5)
    extracted = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)
    days = [horizon_start + timedelta(days=offset) for offset in range(DEFAULT_HORIZON_DAYS)]
    return {
        "contract_version": 1,
        "target_owner_id": WORKER,
        "source_extracted_at": extracted.isoformat(),
        "horizon_start": horizon_start.isoformat(),
        "horizon_days": DEFAULT_HORIZON_DAYS,
        "ready_record_limit": None,
        "workers": [
            {
                "worker_id": WORKER,
                "display_name": "Owner One",
                "baseline_points": [
                    {
                        "day": day.isoformat(),
                        "channel": "other",
                        "task_count": "0",
                        "effort": "0",
                    }
                    for day in days
                ],
                "capacity_days": [
                    {
                        "day": day.isoformat(),
                        "target_effort": "10",
                        "plannable_effort": "10",
                    }
                    for day in days
                ],
            }
        ],
        "workflow_ids": [WORKFLOW_ID],
        "workflow_baseline_effort": [
            {
                "worker_id": WORKER,
                "workflow_id": WORKFLOW_ID,
                "day": day.isoformat(),
                "effort": "0",
            }
            for day in days
        ],
        "lanes": [
            {
                "worker_id": WORKER,
                "lane_id": "lane-alpha",
                "workflow_id": WORKFLOW_ID,
                "workflow_name": "Retention",
                "workflow_status": "active",
                "priority_rank": 1,
                "enabled": True,
                "policy_enabled": True,
                "lane_type": "steady_state",
                "active_count": 0,
                "target_count": 10,
                "inventory_available_count": 8,
                "source_as_of": extracted.isoformat(),
                "source_freshness_status": "fresh",
                "marginal_points": [
                    {
                        "day": day.isoformat(),
                        "channel": "call",
                        "task_count": "1",
                        "effort": ("1" if day == days[0] else "0"),
                    }
                    for day in days
                ],
            }
        ],
    }


def _demo_optimizer() -> None:
    _line("3. Fail-closed snapshot optimization (SHA-256 verified)")
    payload = seal_snapshot_payload(_snapshot_payload())
    snapshot = snapshot_from_payload(payload)
    result = optimize_snapshot(snapshot, authenticated_owner_id=WORKER)
    print(f"source digest          : {result.source_snapshot_digest[:16]}...")
    print(f"input digest           : {result.input_digest[:16]}...")
    print(f"output digest          : {result.output_digest[:16]}...")
    print(f"recommended new items  : {result.recommended_start_count}")
    assert result.recommended_start_count == 8

    tampered = dict(payload)
    lanes = [dict(row) for row in cast("list[dict[str, object]]", payload["lanes"])]
    lanes[0]["inventory_available_count"] = 9
    tampered["lanes"] = lanes
    try:
        snapshot_from_payload(tampered)
    except SnapshotError as exc:
        print(f"tamper rejected         : {exc}")
    else:
        raise AssertionError("tampered snapshot was accepted")


def _demo_transitions() -> None:
    _line("4. Transition admission and optimistic commit conflict")
    ledger = CommitmentLedger()
    ledger.add_budget(
        BudgetState(budget_id="budget-a", owner_id="successor-a@example.com", daily_effort=Decimal("5"))
    )
    ledger.add_budget(
        BudgetState(budget_id="budget-b", owner_id="successor-b@example.com", daily_effort=Decimal("5"))
    )
    lanes = (
        TransitionLane("lane-a", WORKFLOW_ID, "successor-a@example.com"),
        TransitionLane("lane-b", WORKFLOW_ID, "successor-b@example.com"),
    )
    demands = tuple(
        TransitionDemand(f"item-{index}", WORKFLOW_ID, Decimal("2")) for index in range(3)
    )
    preview = ledger.preview(
        target_owner_id=WORKER, demands=demands, lanes=lanes, strategy="round_robin"
    )
    print(f"preview status          : {preview.status}")
    for allocation in preview.allocations:
        print(
            f"  {allocation.item_id} -> {allocation.owner_id} "
            f"({allocation.committed_effort})"
        )
    confirmation = ledger.commit("plan-1", preview)
    print(f"commit created          : {confirmation.created}")
    print(f"idempotent retry        : {ledger.commit('plan-1', preview).created}")
    try:
        ledger.commit("plan-stale", preview)
    except CapacityCommitmentConflict as exc:
        print(f"stale commit rejected   : {exc}")
    else:
        raise AssertionError("stale commit was accepted")

    huge = ledger.preview(
        target_owner_id=WORKER,
        demands=(TransitionDemand("item-huge", WORKFLOW_ID, Decimal("999")),),
        lanes=lanes,
        strategy="capacity_first",
    )
    print(f"over-capacity status    : {huge.status} ({huge.deficits[0].reason_code})")
    assert huge.status == "blocked" and huge.allocations == ()


def run_demo() -> int:
    print("survive-cap demo")
    reach = _demo_survival()
    _demo_projection(reach)
    _demo_optimizer()
    _demo_transitions()
    _line("All demonstrations passed.")
    return 0


__all__ = ["run_demo"]
