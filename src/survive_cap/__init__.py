"""survive-cap: fail-closed capacity forecasting for multi-step workflows.

Four cooperating pieces:

* :mod:`survive_cap.survival` — Kaplan-Meier reach curves over right-censored
  workflow observations, with an explicit upper-bound flag below ``MIN_HISTORY``.
* :mod:`survive_cap.projection` — horizon projections that price only the steps
  an item will reach, using survival curves and channel effort weights.
* :mod:`survive_cap.waterfall` — predictive lane allocation over the horizon.
* :mod:`survive_cap.optimizer` — a digest-verified immutable snapshot optimizer.
* :mod:`survive_cap.transitions` — deterministic admission plus a conflict-safe
  commitment ledger for owner handoffs.

Zero runtime dependencies beyond the standard library.
"""

from survive_cap.optimizer import (
    HORIZON_DAYS,
    Snapshot,
    SnapshotError,
    SnapshotOptimizationResult,
    optimize_snapshot,
    seal_snapshot_payload,
    snapshot_from_payload,
    verify_snapshot_digest,
)
from survive_cap.projection import (
    ItemState,
    ProjectionCurve,
    ProjectionPoint,
    Workflow,
    WorkflowStep,
    conditional_survival,
    marginal_curve_for_item,
    marginal_effort_per_item,
    project_items,
)
from survive_cap.survival import (
    MIN_HISTORY,
    SurvivalEstimate,
    SurvivalObservation,
    estimate_survival,
    kaplan_meier_reach_curve,
    upper_bound_curve,
)
from survive_cap.transitions import (
    BudgetState,
    CapacityCommitmentConflict,
    CommitmentLedger,
    OwnerCapacity,
    TransitionDemand,
    TransitionLane,
    TransitionPreview,
    preview_transition_capacity,
)
from survive_cap.waterfall import (
    LaneDemand,
    PredictiveWaterfallResult,
    allocate_predictive_waterfall,
)
from survive_cap.weights import (
    CHANNEL_EFFORT,
    DEFAULT_DAILY_EFFORT_BUDGET,
    channel_rates,
    effort_for_channel,
    effort_for_step_type,
)

__version__ = "0.1.0"

__all__ = [
    "CHANNEL_EFFORT",
    "DEFAULT_DAILY_EFFORT_BUDGET",
    "HORIZON_DAYS",
    "MIN_HISTORY",
    "BudgetState",
    "CapacityCommitmentConflict",
    "CommitmentLedger",
    "ItemState",
    "LaneDemand",
    "OwnerCapacity",
    "PredictiveWaterfallResult",
    "ProjectionCurve",
    "ProjectionPoint",
    "Snapshot",
    "SnapshotError",
    "SnapshotOptimizationResult",
    "SurvivalEstimate",
    "SurvivalObservation",
    "TransitionDemand",
    "TransitionLane",
    "TransitionPreview",
    "Workflow",
    "WorkflowStep",
    "allocate_predictive_waterfall",
    "channel_rates",
    "conditional_survival",
    "effort_for_channel",
    "effort_for_step_type",
    "estimate_survival",
    "kaplan_meier_reach_curve",
    "marginal_curve_for_item",
    "marginal_effort_per_item",
    "optimize_snapshot",
    "preview_transition_capacity",
    "project_items",
    "seal_snapshot_payload",
    "snapshot_from_payload",
    "upper_bound_curve",
    "verify_snapshot_digest",
]
