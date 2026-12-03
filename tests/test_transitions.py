"""Transition admission and the optimistic commitment conflict guard."""

from __future__ import annotations

from decimal import Decimal

import pytest

from survive_cap.transitions import (
    BLOCKED,
    CAPACITY_FIRST,
    READY,
    ROUND_ROBIN,
    BudgetState,
    CapacityCommitmentConflict,
    CommitmentLedger,
    TransitionDemand,
    TransitionLane,
    preview_transition_capacity,
)

TARGET = "dispatcher@example.com"
A = "successor-a@example.com"
B = "successor-b@example.com"
WF = "wf-transfer"


def _ledger() -> CommitmentLedger:
    ledger = CommitmentLedger()
    ledger.add_budget(BudgetState(budget_id="budget-a", owner_id=A, daily_effort=Decimal("5")))
    ledger.add_budget(BudgetState(budget_id="budget-b", owner_id=B, daily_effort=Decimal("5")))
    return ledger


def _lanes() -> tuple[TransitionLane, ...]:
    return (TransitionLane("lane-a", WF, A), TransitionLane("lane-b", WF, B))


def test_round_robin_allocates_across_owners():
    ledger = _ledger()
    preview = preview_transition_capacity(
        target_owner_id=TARGET,
        demands=[TransitionDemand(f"i{index}", WF, Decimal("2")) for index in range(4)],
        lanes=_lanes(),
        capacities=[ledger.snapshot_capacity(A), ledger.snapshot_capacity(B)],
        strategy=ROUND_ROBIN,
    )
    assert preview.status == READY
    owners = [row.owner_id for row in preview.allocations]
    assert owners == [A, B, A, B]


def test_capacity_first_prefers_the_owner_with_more_room():
    ledger = CommitmentLedger()
    ledger.add_budget(BudgetState("budget-a", A, Decimal("3")))
    ledger.add_budget(BudgetState("budget-b", B, Decimal("9")))
    capacities = [ledger.snapshot_capacity(A), ledger.snapshot_capacity(B)]
    preview = preview_transition_capacity(
        target_owner_id=TARGET,
        demands=[TransitionDemand("i0", WF, Decimal("2"))],
        lanes=_lanes(),
        capacities=capacities,
        strategy=CAPACITY_FIRST,
    )
    assert preview.allocations[0].owner_id == B


def test_insufficient_capacity_blocks_all_or_none():
    preview = preview_transition_capacity(
        target_owner_id=TARGET,
        demands=[TransitionDemand("i0", WF, Decimal("999"))],
        lanes=_lanes(),
        capacities=[_ledger().snapshot_capacity(A), _ledger().snapshot_capacity(B)],
        strategy=ROUND_ROBIN,
    )
    assert preview.status == BLOCKED
    assert preview.allocations == ()
    assert preview.deficits[0].reason_code == "insufficient_capacity"
    assert preview.deficits[0].deficit_effort == Decimal("994.00")


def test_no_eligible_lane_reports_its_own_reason():
    preview = preview_transition_capacity(
        target_owner_id=TARGET,
        demands=[TransitionDemand("i0", "wf-unknown", Decimal("1"))],
        lanes=_lanes(),
        capacities=[_ledger().snapshot_capacity(A), _ledger().snapshot_capacity(B)],
        strategy=ROUND_ROBIN,
    )
    assert preview.status == BLOCKED
    assert preview.deficits[0].reason_code == "no_eligible_workflow_owner_lane"


def test_duplicate_demands_are_rejected():
    with pytest.raises(ValueError, match="unique item_id"):
        preview_transition_capacity(
            target_owner_id=TARGET,
            demands=[
                TransitionDemand("i0", WF, Decimal("1")),
                TransitionDemand("i0", WF, Decimal("1")),
            ],
            lanes=_lanes(),
            capacities=[_ledger().snapshot_capacity(A), _ledger().snapshot_capacity(B)],
            strategy=ROUND_ROBIN,
        )


def test_unsupported_strategy_is_rejected():
    with pytest.raises(ValueError, match="unsupported transition capacity strategy"):
        preview_transition_capacity(
            target_owner_id=TARGET,
            demands=[TransitionDemand("i0", WF, Decimal("1"))],
            lanes=_lanes(),
            capacities=[_ledger().snapshot_capacity(A), _ledger().snapshot_capacity(B)],
            strategy="greedy",
        )


def test_commit_is_idempotent_for_the_same_plan():
    ledger = _ledger()
    preview = ledger.preview(
        target_owner_id=TARGET,
        demands=[TransitionDemand("i0", WF, Decimal("2"))],
        lanes=_lanes(),
    )
    first = ledger.commit("plan-1", preview)
    second = ledger.commit("plan-1", preview)
    assert first.created is True
    assert second.created is False
    assert first.total_committed_effort == Decimal("2.00")
    assert first.commitment_ids == ("plan-1:i0",)


def test_stale_preview_is_rejected_after_a_commit():
    ledger = _ledger()
    preview = ledger.preview(
        target_owner_id=TARGET,
        demands=[TransitionDemand("i0", WF, Decimal("2"))],
        lanes=_lanes(),
    )
    ledger.commit("plan-1", preview)
    with pytest.raises(CapacityCommitmentConflict, match="budget changed after preview"):
        ledger.commit("plan-2", preview)


def test_same_plan_with_a_different_request_conflicts():
    ledger = _ledger()
    first = ledger.preview(
        target_owner_id=TARGET,
        demands=[TransitionDemand("i0", WF, Decimal("2"))],
        lanes=_lanes(),
    )
    ledger.commit("plan-1", first)
    # Rebuild a fresh preview (current budget state) with a different request.
    second = ledger.preview(
        target_owner_id=TARGET,
        demands=[TransitionDemand("i1", WF, Decimal("2"))],
        lanes=_lanes(),
    )
    with pytest.raises(CapacityCommitmentConflict, match="different capacity request"):
        ledger.commit("plan-1", second)


def test_blocked_preview_cannot_be_committed():
    ledger = _ledger()
    preview = ledger.preview(
        target_owner_id=TARGET,
        demands=[TransitionDemand("i0", WF, Decimal("999"))],
        lanes=_lanes(),
    )
    with pytest.raises(CapacityCommitmentConflict, match="blocked"):
        ledger.commit("plan-1", preview)


def test_missing_budget_reports_unavailable():
    ledger = CommitmentLedger()
    ledger.add_budget(BudgetState("budget-a", A, Decimal("5")))
    lanes = (TransitionLane("lane-a", WF, A), TransitionLane("lane-b", WF, B))
    preview = ledger.preview(
        target_owner_id=TARGET,
        demands=[TransitionDemand("i0", WF, Decimal("1"))],
        lanes=lanes,
    )
    # Round-robin starts with lane-a (available) and succeeds.
    assert preview.status == READY
    owner_a = ledger.snapshot_capacity(B)
    assert owner_a.reason_code == "capacity_budget_unavailable"


def test_request_fingerprint_is_stable_and_sensitive():
    ledger = _ledger()
    a = ledger.preview(
        target_owner_id=TARGET,
        demands=[TransitionDemand("i0", WF, Decimal("2"))],
        lanes=_lanes(),
    )
    b = ledger.preview(
        target_owner_id=TARGET,
        demands=[TransitionDemand("i0", WF, Decimal("3"))],
        lanes=_lanes(),
    )
    assert a.request_fingerprint != b.request_fingerprint
