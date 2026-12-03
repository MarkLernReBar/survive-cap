"""Transition capacity admission and optimistic, conflict-safe commitments.

When work moves from one owner to another — a handoff, a reassignment, a
departing worker's queue moving to a successor — the receiving owner must be
able to absorb the remaining effort. Committing that move against a capacity
reading that later changed is how a "confirmed" plan silently overloads someone.

This module splits the decision in two:

* **Preview** is pure and deterministic. Given demands, eligible lanes, and a
  snapshot of each owner's available effort, it allocates all-or-none and
  returns either a complete plan or the exact deficits. Nothing is written.
* **Commit** is the optimistic guard. It re-reads the budget fingerprint and
  available effort at commit time and refuses if either moved since the preview.
  A second commit against a stale preview is a :class:`CapacityCommitmentConflict`,
  never a silent double-spend.

Every decision carries a request fingerprint over the demands, lanes, and
capacity snapshot, so an idempotent retry of the same plan is recognised and a
retry carrying a different request is rejected.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

READY = "ready"
BLOCKED = "blocked"
ROUND_ROBIN = "round_robin"
CAPACITY_FIRST = "capacity_first"
SUPPORTED_STRATEGIES = frozenset({ROUND_ROBIN, CAPACITY_FIRST})

ZERO = Decimal("0.00")
CENT = Decimal("0.01")

CAPACITY_AVAILABLE = "capacity_available"
CAPACITY_UNAVAILABLE = "capacity_budget_unavailable"
CAPACITY_AMBIGUOUS = "capacity_budget_ambiguous"


class CapacityCommitmentConflict(RuntimeError):
    """The confirmed plan no longer names the same capacity decision."""


@dataclass(frozen=True, slots=True)
class TransitionDemand:
    item_id: str
    workflow_id: str
    required_effort: Decimal

    def __post_init__(self) -> None:
        object.__setattr__(self, "item_id", _required_text(self.item_id, "item_id"))
        object.__setattr__(
            self, "workflow_id", _required_text(self.workflow_id, "workflow_id")
        )
        required = _effort(self.required_effort, field="required_effort")
        if required < ZERO:
            raise ValueError("required_effort must not be negative")
        object.__setattr__(self, "required_effort", required)


@dataclass(frozen=True, slots=True)
class TransitionLane:
    lane_id: str
    workflow_id: str
    owner_id: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "lane_id", _required_text(self.lane_id, "lane_id"))
        object.__setattr__(
            self, "workflow_id", _required_text(self.workflow_id, "workflow_id")
        )
        object.__setattr__(self, "owner_id", _owner_id(self.owner_id))


@dataclass(frozen=True, slots=True)
class OwnerCapacity:
    owner_id: str
    budget_id: str
    available_effort: Decimal
    consumed_effort: Decimal
    budget_fingerprint: str
    reason_code: str


@dataclass(frozen=True, slots=True)
class TransitionAllocation:
    item_id: str
    workflow_id: str
    lane_id: str
    owner_id: str
    committed_effort: Decimal
    budget_fingerprint: str


@dataclass(frozen=True, slots=True)
class TransitionDeficit:
    item_id: str
    workflow_id: str
    required_effort: Decimal
    available_effort: Decimal
    deficit_effort: Decimal
    reason_code: str


@dataclass(frozen=True, slots=True)
class TransitionPreview:
    target_owner_id: str
    status: str
    reason_code: str
    strategy: str
    allocations: tuple[TransitionAllocation, ...]
    deficits: tuple[TransitionDeficit, ...]
    owner_capacities: tuple[OwnerCapacity, ...]
    request_fingerprint: str


@dataclass(frozen=True, slots=True)
class TransitionConfirmation:
    target_owner_id: str
    plan_id: str
    request_fingerprint: str
    commitment_ids: tuple[str, ...]
    total_committed_effort: Decimal
    created: bool


def _required_text(value: object, field: str) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        raise ValueError(f"{field} must not be blank")
    return normalized


def _owner_id(value: object) -> str:
    normalized = _required_text(value, "owner_id").lower()
    if "@" not in normalized:
        raise ValueError("owner_id must be a normalized address")
    return normalized


def _effort(value: object, *, field: str) -> Decimal:
    if isinstance(value, float):
        raise ValueError(f"{field} must be a decimal string, not a float")
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a decimal") from exc
    if not parsed.is_finite():
        raise ValueError(f"{field} must be finite")
    return parsed.quantize(CENT, rounding=ROUND_HALF_UP)


def budget_fingerprint(
    *,
    budget_id: str,
    status: str,
    daily_effort: Decimal,
    carryover_effort: Decimal,
    inbound_reserve_effort: Decimal,
    outstanding_holdback_effort: Decimal,
    scheduled_effort: Decimal,
    version: int,
    updated_at: str,
) -> str:
    """Stable identifier for one budget reading; changes whenever it changes."""

    payload = {
        "budget_id": budget_id,
        "status": status,
        "daily_effort": str(_effort(daily_effort, field="daily_effort")),
        "carryover_effort": str(_effort(carryover_effort, field="carryover_effort")),
        "inbound_reserve_effort": str(
            _effort(inbound_reserve_effort, field="inbound_reserve_effort")
        ),
        "outstanding_holdback_effort": str(
            _effort(outstanding_holdback_effort, field="outstanding_holdback_effort")
        ),
        "scheduled_effort": str(_effort(scheduled_effort, field="scheduled_effort")),
        "version": int(version),
        "updated_at": updated_at,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def request_fingerprint(
    *,
    target_owner_id: str,
    strategy: str,
    demands: tuple[TransitionDemand, ...],
    lanes: tuple[TransitionLane, ...],
    capacities: tuple[OwnerCapacity, ...],
) -> str:
    payload = {
        "schema_version": "transition_capacity_v1",
        "target_owner_id": target_owner_id,
        "strategy": strategy,
        "demands": [
            [row.item_id, row.workflow_id, str(row.required_effort)] for row in demands
        ],
        "lanes": [[row.lane_id, row.workflow_id, row.owner_id] for row in lanes],
        "capacities": [
            [
                row.owner_id,
                row.budget_id,
                str(row.available_effort),
                str(row.consumed_effort),
                row.budget_fingerprint,
                row.reason_code,
            ]
            for row in capacities
        ],
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def preview_transition_capacity(
    *,
    target_owner_id: object,
    demands: Iterable[TransitionDemand],
    lanes: Iterable[TransitionLane],
    capacities: Iterable[OwnerCapacity],
    strategy: str,
) -> TransitionPreview:
    """Compute one deterministic, all-or-none capacity decision without writes."""

    normalized_owner = _required_text(target_owner_id, "target_owner_id")
    normalized_strategy = str(strategy or "").strip().lower()
    if normalized_strategy not in SUPPORTED_STRATEGIES:
        raise ValueError(f"unsupported transition capacity strategy: {strategy}")
    demand_rows = tuple(
        sorted(tuple(demands), key=lambda row: (row.workflow_id, row.item_id))
    )
    lane_rows = tuple(
        sorted(tuple(lanes), key=lambda row: (row.workflow_id, row.owner_id, row.lane_id))
    )
    capacity_rows = tuple(sorted(tuple(capacities), key=lambda row: row.owner_id))
    if len({row.item_id for row in demand_rows}) != len(demand_rows):
        raise ValueError("capacity demands must contain unique item_id values")
    if len({row.lane_id for row in lane_rows}) != len(lane_rows):
        raise ValueError("capacity lanes must contain unique lane_id values")

    fingerprint = request_fingerprint(
        target_owner_id=normalized_owner,
        strategy=normalized_strategy,
        demands=demand_rows,
        lanes=lane_rows,
        capacities=capacity_rows,
    )
    capacity_by_owner = {row.owner_id: row for row in capacity_rows}
    remaining = {row.owner_id: row.available_effort for row in capacity_rows}
    lanes_by_workflow: dict[str, list[TransitionLane]] = {}
    for lane in lane_rows:
        lanes_by_workflow.setdefault(lane.workflow_id, []).append(lane)

    allocations: list[TransitionAllocation] = []
    deficits: list[TransitionDeficit] = []
    round_robin_index: dict[str, int] = {}
    for demand in demand_rows:
        candidates = lanes_by_workflow.get(demand.workflow_id, [])
        if normalized_strategy == CAPACITY_FIRST:
            ordered = sorted(
                candidates,
                key=lambda lane: (
                    -remaining.get(lane.owner_id, ZERO),
                    lane.owner_id,
                    lane.lane_id,
                ),
            )
        else:
            start = round_robin_index.get(demand.workflow_id, 0)
            ordered = candidates[start:] + candidates[:start]
        selected = next(
            (
                lane
                for lane in ordered
                if capacity_by_owner.get(lane.owner_id) is not None
                and capacity_by_owner[lane.owner_id].reason_code == CAPACITY_AVAILABLE
                and remaining.get(lane.owner_id, ZERO) >= demand.required_effort
            ),
            None,
        )
        if selected is None:
            available = max(
                (remaining.get(lane.owner_id, ZERO) for lane in candidates),
                default=ZERO,
            )
            candidate_reasons = {
                capacity_by_owner[lane.owner_id].reason_code
                for lane in candidates
                if lane.owner_id in capacity_by_owner
            }
            if not candidates:
                reason_code = "no_eligible_workflow_owner_lane"
            elif candidate_reasons and candidate_reasons != {CAPACITY_AVAILABLE}:
                reason_code = sorted(candidate_reasons - {CAPACITY_AVAILABLE})[0]
            else:
                reason_code = "insufficient_capacity"
            deficits.append(
                TransitionDeficit(
                    item_id=demand.item_id,
                    workflow_id=demand.workflow_id,
                    required_effort=demand.required_effort,
                    available_effort=available,
                    deficit_effort=max(demand.required_effort - available, ZERO),
                    reason_code=reason_code,
                )
            )
            continue

        snapshot = capacity_by_owner[selected.owner_id]
        remaining[selected.owner_id] -= demand.required_effort
        allocations.append(
            TransitionAllocation(
                item_id=demand.item_id,
                workflow_id=demand.workflow_id,
                lane_id=selected.lane_id,
                owner_id=selected.owner_id,
                committed_effort=demand.required_effort,
                budget_fingerprint=snapshot.budget_fingerprint,
            )
        )
        if normalized_strategy == ROUND_ROBIN:
            selected_index = candidates.index(selected)
            round_robin_index[demand.workflow_id] = (selected_index + 1) % len(candidates)

    if deficits:
        return TransitionPreview(
            target_owner_id=normalized_owner,
            status=BLOCKED,
            reason_code="insufficient_capacity",
            strategy=normalized_strategy,
            allocations=(),
            deficits=tuple(deficits),
            owner_capacities=capacity_rows,
            request_fingerprint=fingerprint,
        )
    return TransitionPreview(
        target_owner_id=normalized_owner,
        status=READY,
        reason_code=CAPACITY_AVAILABLE,
        strategy=normalized_strategy,
        allocations=tuple(allocations),
        deficits=(),
        owner_capacities=capacity_rows,
        request_fingerprint=fingerprint,
    )


# --------------------------------------------------------------------------- #
# Optimistic commitment layer
# --------------------------------------------------------------------------- #


@dataclass
class BudgetState:
    """A mutable capacity budget, the thing optimistic commits race against."""

    budget_id: str
    owner_id: str
    daily_effort: Decimal
    carryover_effort: Decimal = ZERO
    inbound_reserve_effort: Decimal = ZERO
    outstanding_holdback_effort: Decimal = ZERO
    scheduled_effort: Decimal = ZERO
    version: int = 0
    updated_at: str = ""

    def available(self) -> Decimal:
        return max(
            _effort(self.daily_effort, field="daily_effort")
            + _effort(self.carryover_effort, field="carryover_effort")
            - _effort(self.inbound_reserve_effort, field="inbound_reserve_effort")
            - _effort(self.outstanding_holdback_effort, field="outstanding_holdback_effort")
            - _effort(self.scheduled_effort, field="scheduled_effort"),
            ZERO,
        )

    def fingerprint(self) -> str:
        return budget_fingerprint(
            budget_id=self.budget_id,
            status="active",
            daily_effort=self.daily_effort,
            carryover_effort=self.carryover_effort,
            inbound_reserve_effort=self.inbound_reserve_effort,
            outstanding_holdback_effort=self.outstanding_holdback_effort,
            scheduled_effort=self.scheduled_effort,
            version=self.version,
            updated_at=self.updated_at,
        )


def _allocation_signature(row: TransitionAllocation) -> tuple[str, str, str, str, Decimal, str]:
    return (
        row.item_id,
        row.workflow_id,
        row.lane_id,
        row.owner_id,
        row.committed_effort,
        row.budget_fingerprint,
    )


@dataclass
class CommitmentLedger:
    """In-memory budgets plus the plans already committed against them."""

    budgets: dict[str, list[BudgetState]] = field(default_factory=dict)
    plans: dict[str, tuple[tuple[str, str, str, str, Decimal, str], ...]] = field(
        default_factory=dict
    )

    def add_budget(self, budget: BudgetState) -> None:
        self.budgets.setdefault(budget.owner_id, []).append(budget)

    def _unique_budget(self, owner_id: str) -> BudgetState | None:
        candidates = self.budgets.get(owner_id, [])
        return candidates[0] if len(candidates) == 1 else None

    def snapshot_capacity(self, owner_id: str) -> OwnerCapacity:
        candidates = self.budgets.get(owner_id, [])
        if len(candidates) > 1:
            return OwnerCapacity(
                owner_id=owner_id,
                budget_id="",
                available_effort=ZERO,
                consumed_effort=ZERO,
                budget_fingerprint="",
                reason_code=CAPACITY_AMBIGUOUS,
            )
        if not candidates:
            return OwnerCapacity(
                owner_id=owner_id,
                budget_id="",
                available_effort=ZERO,
                consumed_effort=ZERO,
                budget_fingerprint="",
                reason_code=CAPACITY_UNAVAILABLE,
            )
        budget = candidates[0]
        return OwnerCapacity(
            owner_id=owner_id,
            budget_id=budget.budget_id,
            available_effort=budget.available(),
            consumed_effort=budget.scheduled_effort,
            budget_fingerprint=budget.fingerprint(),
            reason_code=CAPACITY_AVAILABLE,
        )

    def preview(
        self,
        *,
        target_owner_id: object,
        demands: Iterable[TransitionDemand],
        lanes: Iterable[TransitionLane],
        strategy: str = ROUND_ROBIN,
    ) -> TransitionPreview:
        lane_rows = tuple(lanes)
        owners = tuple(sorted({row.owner_id for row in lane_rows}))
        capacities = tuple(self.snapshot_capacity(owner_id) for owner_id in owners)
        return preview_transition_capacity(
            target_owner_id=target_owner_id,
            demands=demands,
            lanes=lane_rows,
            capacities=capacities,
            strategy=strategy,
        )

    def commit(self, plan_id: object, preview: TransitionPreview) -> TransitionConfirmation:
        """Persist a ready preview, refusing any plan the ledger has moved past."""

        normalized_plan = _required_text(plan_id, "plan_id")
        if not isinstance(preview, TransitionPreview):
            raise TypeError("preview must be a TransitionPreview")
        if preview.status != READY or preview.deficits:
            raise CapacityCommitmentConflict("blocked capacity preview cannot be confirmed")

        expected = tuple(sorted(_allocation_signature(row) for row in preview.allocations))
        existing = self.plans.get(normalized_plan)
        if existing is not None:
            if tuple(existing) != expected:
                raise CapacityCommitmentConflict(
                    "plan already committed a different capacity request"
                )
            return TransitionConfirmation(
                target_owner_id=preview.target_owner_id,
                plan_id=normalized_plan,
                request_fingerprint=preview.request_fingerprint,
                commitment_ids=tuple(
                    f"{normalized_plan}:{row.item_id}" for row in preview.allocations
                ),
                total_committed_effort=sum(
                    (row.committed_effort for row in preview.allocations), ZERO
                ),
                created=False,
            )

        # Optimistic re-check: the budget and the available effort must be
        # exactly what the preview saw. Anything else is a conflict.
        required_by_owner: dict[str, Decimal] = {}
        for allocation in preview.allocations:
            required_by_owner[allocation.owner_id] = (
                required_by_owner.get(allocation.owner_id, ZERO) + allocation.committed_effort
            )
        snapshot_by_owner = {row.owner_id: row for row in preview.owner_capacities}
        for owner_id, required in required_by_owner.items():
            budget = self._unique_budget(owner_id)
            if budget is None:
                raise CapacityCommitmentConflict("capacity budget changed after preview")
            snapshot = snapshot_by_owner.get(owner_id)
            if snapshot is None or budget.fingerprint() != snapshot.budget_fingerprint:
                raise CapacityCommitmentConflict("capacity budget changed after preview")
            if budget.available() < required:
                raise CapacityCommitmentConflict("capacity changed after preview")

        for owner_id, required in required_by_owner.items():
            budget = self._unique_budget(owner_id)
            assert budget is not None  # guarded above
            budget.scheduled_effort = _effort(
                budget.scheduled_effort + required, field="scheduled_effort"
            )
            budget.version += 1
        self.plans[normalized_plan] = expected
        return TransitionConfirmation(
            target_owner_id=preview.target_owner_id,
            plan_id=normalized_plan,
            request_fingerprint=preview.request_fingerprint,
            commitment_ids=tuple(
                f"{normalized_plan}:{row.item_id}" for row in preview.allocations
            ),
            total_committed_effort=sum(
                (row.committed_effort for row in preview.allocations), ZERO
            ),
            created=True,
        )


__all__ = [
    "BLOCKED",
    "CAPACITY_AVAILABLE",
    "CAPACITY_FIRST",
    "READY",
    "ROUND_ROBIN",
    "SUPPORTED_STRATEGIES",
    "BudgetState",
    "CapacityCommitmentConflict",
    "CommitmentLedger",
    "OwnerCapacity",
    "TransitionAllocation",
    "TransitionConfirmation",
    "TransitionDeficit",
    "TransitionDemand",
    "TransitionLane",
    "TransitionPreview",
    "budget_fingerprint",
    "preview_transition_capacity",
    "request_fingerprint",
]
