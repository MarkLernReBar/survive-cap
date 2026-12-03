"""Fail-closed optimization over an immutable, digest-verified snapshot.

Optimization normally runs against live state, which makes it impossible to say
afterwards *what* was optimized. This module takes the opposite position: it
accepts one frozen snapshot of the inputs, verifies that the snapshot has not
been altered by recomputing its SHA-256 digest, and only then produces a
recommendation. Any mismatch — a changed count, a reordered list, a dropped
field — is a hard error, not a warning.

The snapshot is also validated structurally before it can drive a decision. A
lane whose inventory is stale, a worker with a missing capacity day, or a
baseline that does not reconcile to the sum of its per-workflow rows all raise
:class:`SnapshotError`. The guiding rule is that a recommendation must never be
produced from inputs that fail a check; the failure is surfaced instead.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Mapping as MappingABC
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from survive_cap.projection import ProjectionCurve, ProjectionPoint
from survive_cap.waterfall import (
    LaneDemand,
    WaterfallRecommendation,
    allocate_predictive_waterfall,
)

HORIZON_DAYS = 30
ZERO = Decimal("0")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_WORKFLOW_STATUSES = frozenset({"active", "archived", "draft", "paused"})
_LANE_TYPES = frozenset({"capped_pool", "fixed_list", "steady_state"})


class SnapshotError(ValueError):
    """The snapshot cannot safely drive a recommendation."""


@dataclass(frozen=True, slots=True)
class SnapshotPoint:
    day: date
    channel: str
    task_count: Decimal
    effort: Decimal


@dataclass(frozen=True, slots=True)
class SnapshotCapacityDay:
    day: date
    target_effort: Decimal
    plannable_effort: Decimal


@dataclass(frozen=True, slots=True)
class SnapshotBaselineRow:
    worker_id: str
    workflow_id: str
    day: date
    effort: Decimal


@dataclass(frozen=True, slots=True)
class SnapshotWorker:
    worker_id: str
    display_name: str
    baseline_points: tuple[SnapshotPoint, ...]
    capacity_days: tuple[SnapshotCapacityDay, ...]


@dataclass(frozen=True, slots=True)
class SnapshotLane:
    worker_id: str
    lane_id: str
    workflow_id: str
    workflow_name: str
    workflow_status: str
    priority_rank: int | None
    enabled: bool
    policy_enabled: bool
    lane_type: str
    active_count: int
    target_count: int
    inventory_available_count: int
    source_as_of: datetime
    source_freshness_status: str
    marginal_points: tuple[SnapshotPoint, ...]


@dataclass(frozen=True, slots=True)
class Snapshot:
    target_owner_id: str
    source_snapshot_digest: str
    source_extracted_at: datetime
    horizon_start: date
    horizon_days: int
    workers: tuple[SnapshotWorker, ...]
    lanes: tuple[SnapshotLane, ...]
    workflow_ids: tuple[str, ...]
    workflow_baseline_effort: tuple[SnapshotBaselineRow, ...]
    ready_record_limit: int | None = None

    def audit_payload(self) -> dict[str, object]:
        return {
            "target_owner_id": self.target_owner_id,
            "source_snapshot_digest": self.source_snapshot_digest,
            "source_extracted_at": self.source_extracted_at.isoformat(),
            "horizon_start": self.horizon_start.isoformat(),
            "horizon_days": self.horizon_days,
            "workers": len(self.workers),
            "lanes": len(self.lanes),
            "workflow_ids": len(self.workflow_ids),
            "ready_record_limit": self.ready_record_limit,
        }


@dataclass(frozen=True, slots=True)
class SnapshotAttention:
    code: str
    worker_id: str
    day: date
    observed_effort: Decimal
    plannable_effort: Decimal


@dataclass(frozen=True, slots=True)
class SnapshotWorkerOptimization:
    worker_id: str
    display_name: str
    baseline_curve: ProjectionCurve
    recommended_curve: ProjectionCurve
    recommendations: tuple[WaterfallRecommendation, ...]


@dataclass(frozen=True, slots=True)
class SnapshotOptimizationResult:
    source_snapshot_digest: str
    input_digest: str
    output_digest: str
    horizon_start: date
    horizon_days: int
    workers: tuple[SnapshotWorkerOptimization, ...]
    recommendations: tuple[WaterfallRecommendation, ...]
    attention: tuple[SnapshotAttention, ...]
    recommended_start_count: int
    ready_record_limit: int | None


# --------------------------------------------------------------------------- #
# Canonical digests
# --------------------------------------------------------------------------- #


def _canonical_decimal(value: Decimal) -> str:
    normalized = value.normalize()
    return "0" if normalized == ZERO else format(normalized, "f")


def canonical_digest(payload: object) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def compute_source_digest(payload: object) -> str:
    """SHA-256 of the snapshot content, excluding the digest field itself."""

    if not isinstance(payload, MappingABC) or any(not isinstance(k, str) for k in payload):
        raise SnapshotError("snapshot must be a JSON object")
    body = {key: value for key, value in payload.items() if key != "source_snapshot_digest"}
    return canonical_digest(body)


def verify_snapshot_digest(payload: object, *, expected: str | None = None) -> str:
    """Recompute the snapshot digest and refuse a mismatch.

    Fails closed: a missing, malformed, or non-matching digest raises rather
    than falling back to the declared content.
    """

    if not isinstance(payload, MappingABC):
        raise SnapshotError("snapshot must be a JSON object")
    declared = payload.get("source_snapshot_digest") if expected is None else expected
    if not isinstance(declared, str) or not _SHA256_RE.fullmatch(declared):
        raise SnapshotError("source_snapshot_digest must be a lowercase SHA-256 digest")
    recomputed = compute_source_digest(payload)
    if declared != recomputed:
        raise SnapshotError(
            "snapshot digest does not match content; refusing to optimize a tampered snapshot"
        )
    return recomputed


def seal_snapshot_payload(payload: MappingABC[str, object]) -> dict[str, object]:
    """Return a copy of ``payload`` with a freshly computed digest attached."""

    if not isinstance(payload, MappingABC):
        raise SnapshotError("snapshot must be a JSON object")
    sealed = {key: value for key, value in payload.items() if key != "source_snapshot_digest"}
    sealed["source_snapshot_digest"] = compute_source_digest(payload)
    return sealed


# --------------------------------------------------------------------------- #
# Strict payload parsing
# --------------------------------------------------------------------------- #


def _error(message: str) -> SnapshotError:
    return SnapshotError(message)


def _text(value: object, field: str) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        raise _error(f"{field} is required")
    return normalized


def _decimal(value: object, field: str) -> Decimal:
    if isinstance(value, bool):
        raise _error(f"{field} must be a finite non-negative decimal")
    if isinstance(value, float):
        raise _error(f"{field} must be a decimal string, not a float")
    try:
        normalized = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise _error(f"{field} must be a finite non-negative decimal") from None
    if not normalized.is_finite() or normalized < ZERO:
        raise _error(f"{field} must be a finite non-negative decimal")
    return normalized


def _count(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise _error(f"{field} must be a non-negative integer")
    return value


def _boolean(value: object, field: str) -> bool:
    if not isinstance(value, bool):
        raise _error(f"{field} must be a boolean")
    return value


def _payload_mapping(value: object, field: str) -> MappingABC[str, object]:
    if not isinstance(value, MappingABC) or any(not isinstance(key, str) for key in value):
        raise _error(f"{field} must be an object")
    return value


def _payload_rows(value: object, field: str) -> tuple[object, ...]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise _error(f"{field} must be an array")
    return tuple(value)


def _payload_keys(
    payload: MappingABC[str, object],
    *,
    field: str,
    required: frozenset[str],
    optional: frozenset[str] = frozenset(),
) -> None:
    missing = required - payload.keys()
    if missing:
        raise _error(f"{field} is missing fields: {', '.join(sorted(missing))}")
    unexpected = payload.keys() - required - optional
    if unexpected:
        raise _error(f"{field} contains unexpected fields: {', '.join(sorted(unexpected))}")


def _payload_date(value: object, field: str) -> date:
    if not isinstance(value, str):
        raise _error(f"{field} must be an ISO date")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise _error(f"{field} must be an ISO date") from None
    return parsed


def _payload_datetime(value: object, field: str) -> datetime:
    if not isinstance(value, str):
        raise _error(f"{field} must be an RFC3339 timestamp with an offset")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise _error(f"{field} must be an RFC3339 timestamp with an offset") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise _error(f"{field} must be an RFC3339 timestamp with an offset")
    return parsed


def _point_from_payload(value: object, *, field: str) -> SnapshotPoint:
    payload = _payload_mapping(value, field)
    _payload_keys(payload, field=field, required=frozenset({"day", "channel", "task_count", "effort"}))
    return SnapshotPoint(
        day=_payload_date(payload["day"], f"{field}.day"),
        channel=_text(payload["channel"], f"{field}.channel").lower(),
        task_count=_decimal(payload["task_count"], f"{field}.task_count"),
        effort=_decimal(payload["effort"], f"{field}.effort"),
    )


def snapshot_from_payload(payload: object) -> Snapshot:
    """Strictly deserialize and digest-verify an immutable snapshot."""

    root = _payload_mapping(payload, "snapshot")
    _payload_keys(
        root,
        field="snapshot",
        required=frozenset(
            {
                "contract_version",
                "target_owner_id",
                "source_snapshot_digest",
                "source_extracted_at",
                "horizon_start",
                "horizon_days",
                "workers",
                "lanes",
                "workflow_ids",
                "workflow_baseline_effort",
            }
        ),
        optional=frozenset({"ready_record_limit"}),
    )
    if root["contract_version"] != 1:
        raise _error("snapshot.contract_version must be 1")

    # Digest is checked before the snapshot is allowed to drive anything.
    verify_snapshot_digest(root)

    horizon_days = _count(root["horizon_days"], "snapshot.horizon_days")
    ready_record_limit = root.get("ready_record_limit")
    if ready_record_limit is not None:
        ready_record_limit = _count(ready_record_limit, "snapshot.ready_record_limit")

    workers: list[SnapshotWorker] = []
    for index, value in enumerate(_payload_rows(root["workers"], "snapshot.workers")):
        field = f"snapshot.workers[{index}]"
        row = _payload_mapping(value, field)
        _payload_keys(
            row,
            field=field,
            required=frozenset({"worker_id", "display_name", "baseline_points", "capacity_days"}),
        )
        baseline_points = tuple(
            _point_from_payload(point, field=f"{field}.baseline_points[{point_index}]")
            for point_index, point in enumerate(
                _payload_rows(row["baseline_points"], f"{field}.baseline_points")
            )
        )
        capacity_days: list[SnapshotCapacityDay] = []
        for day_index, capacity_value in enumerate(
            _payload_rows(row["capacity_days"], f"{field}.capacity_days")
        ):
            capacity_field = f"{field}.capacity_days[{day_index}]"
            capacity = _payload_mapping(capacity_value, capacity_field)
            _payload_keys(
                capacity,
                field=capacity_field,
                required=frozenset({"day", "target_effort", "plannable_effort"}),
            )
            capacity_days.append(
                SnapshotCapacityDay(
                    day=_payload_date(capacity["day"], f"{capacity_field}.day"),
                    target_effort=_decimal(
                        capacity["target_effort"], f"{capacity_field}.target_effort"
                    ),
                    plannable_effort=_decimal(
                        capacity["plannable_effort"], f"{capacity_field}.plannable_effort"
                    ),
                )
            )
        workers.append(
            SnapshotWorker(
                worker_id=_text(row["worker_id"], f"{field}.worker_id"),
                display_name=_text(row["display_name"], f"{field}.display_name"),
                baseline_points=baseline_points,
                capacity_days=tuple(capacity_days),
            )
        )

    lanes: list[SnapshotLane] = []
    for index, value in enumerate(_payload_rows(root["lanes"], "snapshot.lanes")):
        field = f"snapshot.lanes[{index}]"
        row = _payload_mapping(value, field)
        _payload_keys(
            row,
            field=field,
            required=frozenset(
                {
                    "worker_id",
                    "lane_id",
                    "workflow_id",
                    "workflow_name",
                    "workflow_status",
                    "priority_rank",
                    "enabled",
                    "policy_enabled",
                    "lane_type",
                    "active_count",
                    "target_count",
                    "inventory_available_count",
                    "source_as_of",
                    "source_freshness_status",
                    "marginal_points",
                }
            ),
        )
        raw_rank = row["priority_rank"]
        priority_rank = None if raw_rank is None else _count(raw_rank, f"{field}.priority_rank")
        lanes.append(
            SnapshotLane(
                worker_id=_text(row["worker_id"], f"{field}.worker_id"),
                lane_id=_text(row["lane_id"], f"{field}.lane_id"),
                workflow_id=_text(row["workflow_id"], f"{field}.workflow_id"),
                workflow_name=_text(row["workflow_name"], f"{field}.workflow_name"),
                workflow_status=_text(row["workflow_status"], f"{field}.workflow_status").lower(),
                priority_rank=priority_rank,
                enabled=_boolean(row["enabled"], f"{field}.enabled"),
                policy_enabled=_boolean(row["policy_enabled"], f"{field}.policy_enabled"),
                lane_type=_text(row["lane_type"], f"{field}.lane_type").lower(),
                active_count=_count(row["active_count"], f"{field}.active_count"),
                target_count=_count(row["target_count"], f"{field}.target_count"),
                inventory_available_count=_count(
                    row["inventory_available_count"], f"{field}.inventory_available_count"
                ),
                source_as_of=_payload_datetime(row["source_as_of"], f"{field}.source_as_of"),
                source_freshness_status=_text(
                    row["source_freshness_status"], f"{field}.source_freshness_status"
                ).lower(),
                marginal_points=tuple(
                    _point_from_payload(point, field=f"{field}.marginal_points[{point_index}]")
                    for point_index, point in enumerate(
                        _payload_rows(row["marginal_points"], f"{field}.marginal_points")
                    )
                ),
            )
        )

    workflow_ids = tuple(
        _text(value, f"snapshot.workflow_ids[{index}]")
        for index, value in enumerate(_payload_rows(root["workflow_ids"], "snapshot.workflow_ids"))
    )

    baseline: list[SnapshotBaselineRow] = []
    for index, value in enumerate(
        _payload_rows(root["workflow_baseline_effort"], "snapshot.workflow_baseline_effort")
    ):
        field = f"snapshot.workflow_baseline_effort[{index}]"
        row = _payload_mapping(value, field)
        _payload_keys(
            row,
            field=field,
            required=frozenset({"worker_id", "workflow_id", "day", "effort"}),
        )
        baseline.append(
            SnapshotBaselineRow(
                worker_id=_text(row["worker_id"], f"{field}.worker_id"),
                workflow_id=_text(row["workflow_id"], f"{field}.workflow_id"),
                day=_payload_date(row["day"], f"{field}.day"),
                effort=_decimal(row["effort"], f"{field}.effort"),
            )
        )

    return Snapshot(
        target_owner_id=_text(root["target_owner_id"], "snapshot.target_owner_id"),
        source_snapshot_digest=_text(
            root["source_snapshot_digest"], "snapshot.source_snapshot_digest"
        ),
        source_extracted_at=_payload_datetime(
            root["source_extracted_at"], "snapshot.source_extracted_at"
        ),
        horizon_start=_payload_date(root["horizon_start"], "snapshot.horizon_start"),
        horizon_days=horizon_days,
        workers=tuple(workers),
        lanes=tuple(lanes),
        workflow_ids=workflow_ids,
        workflow_baseline_effort=tuple(baseline),
        ready_record_limit=ready_record_limit,
    )


# --------------------------------------------------------------------------- #
# Optimization
# --------------------------------------------------------------------------- #


def _expected_days(horizon_start: date) -> tuple[date, ...]:
    return tuple(horizon_start + timedelta(days=offset) for offset in range(HORIZON_DAYS))


def _validate_points(
    points: tuple[SnapshotPoint, ...],
    *,
    expected_days: tuple[date, ...],
    field: str,
) -> tuple[SnapshotPoint, ...]:
    expected = set(expected_days)
    seen: set[tuple[date, str]] = set()
    observed_days: set[date] = set()
    normalized: list[SnapshotPoint] = []
    for index, point in enumerate(points):
        if point.day not in expected:
            raise _error(f"{field}[{index}].day is outside the shared {HORIZON_DAYS}-day window")
        key = (point.day, point.channel)
        if key in seen:
            raise _error(
                f"{field} contains duplicate day/channel {point.day.isoformat()}/{point.channel}"
            )
        seen.add(key)
        observed_days.add(point.day)
        normalized.append(point)
    missing = expected - observed_days
    if missing:
        raise _error(
            f"{field} is missing dates: " + ", ".join(day.isoformat() for day in sorted(missing))
        )
    return tuple(sorted(normalized, key=lambda row: (row.day, row.channel)))


def _curve(
    points: tuple[SnapshotPoint, ...],
    *,
    horizon_start: date,
    workflow_daily_effort: MappingABC[str, MappingABC[date, Decimal]],
) -> ProjectionCurve:
    return ProjectionCurve(
        horizon_start=horizon_start,
        horizon_days=HORIZON_DAYS,
        points=tuple(
            ProjectionPoint(
                day=point.day,
                channel=point.channel,
                projected_task_count=point.task_count,
                projected_effort=point.effort,
            )
            for point in points
        ),
        workflow_daily_effort=workflow_daily_effort,
    )


def _curve_payload(curve: ProjectionCurve) -> dict[str, object]:
    return {
        "horizon_start": curve.horizon_start.isoformat(),
        "horizon_days": curve.horizon_days,
        "points": [
            {
                "day": point.day.isoformat(),
                "channel": point.channel,
                "task_count": _canonical_decimal(point.projected_task_count),
                "effort": _canonical_decimal(point.projected_effort),
            }
            for point in sorted(curve.points, key=lambda row: (row.day, row.channel))
        ],
        "workflow_daily_effort": [
            {
                "workflow_id": workflow_id,
                "days": [
                    {"day": day.isoformat(), "effort": _canonical_decimal(effort)}
                    for day, effort in sorted(day_values.items())
                ],
            }
            for workflow_id, day_values in sorted(curve.workflow_daily_effort.items())
        ],
    }


def _recommendation_payload(row: WaterfallRecommendation) -> dict[str, object]:
    return {
        "lane_id": row.lane_id,
        "workflow_id": row.workflow_id,
        "workflow_name": row.workflow_name,
        "priority_rank": row.priority_rank,
        "active_count": row.active_count,
        "target_count": row.target_count,
        "marginal_effort_per_item": _canonical_decimal(row.marginal_effort_per_item),
        "projected_daily_effort": _canonical_decimal(row.projected_daily_effort),
        "gap_effort": _canonical_decimal(row.gap_effort),
        "allocated_effort": _canonical_decimal(row.allocated_effort),
        "recommended_new_items": row.recommended_new_items,
    }


def optimize_snapshot(
    snapshot: Snapshot,
    *,
    authenticated_owner_id: object,
) -> SnapshotOptimizationResult:
    """Calculate a 30-day allocation from an immutable snapshot, fail-closed."""

    if not isinstance(snapshot, Snapshot):
        raise _error("snapshot must be a Snapshot")
    owner_id = _text(authenticated_owner_id, "authenticated_owner_id")
    if owner_id != snapshot.target_owner_id:
        raise _error("snapshot target owner does not match the authenticated owner")
    if snapshot.horizon_days != HORIZON_DAYS:
        raise _error(f"horizon_days must be exactly {HORIZON_DAYS}")
    expected_days = _expected_days(snapshot.horizon_start)
    expected_day_set = set(expected_days)
    ready_record_limit = snapshot.ready_record_limit

    workers: dict[str, tuple[SnapshotWorker, tuple[SnapshotPoint, ...], dict[date, Decimal]]] = {}
    worker_payloads: list[dict[str, object]] = []
    for index, worker in enumerate(snapshot.workers):
        worker_id = _text(worker.worker_id, f"workers[{index}].worker_id").lower()
        if worker_id in workers:
            raise _error(f"duplicate worker_id: {worker_id}")
        display_name = _text(worker.display_name, f"workers[{index}].display_name")
        baseline_points = _validate_points(
            tuple(
                SnapshotPoint(
                    day=point.day,
                    channel=point.channel,
                    task_count=_decimal(point.task_count, f"workers[{worker_id}].task_count"),
                    effort=_decimal(point.effort, f"workers[{worker_id}].effort"),
                )
                for point in worker.baseline_points
            ),
            expected_days=expected_days,
            field=f"workers[{worker_id}].baseline_points",
        )
        capacities: dict[date, Decimal] = {}
        capacity_payload: list[dict[str, str]] = []
        for day_index, capacity in enumerate(worker.capacity_days):
            day = capacity.day
            if day not in expected_day_set:
                raise _error(f"capacity date {day.isoformat()} is outside the shared window")
            if day in capacities:
                raise _error(f"duplicate capacity date for {worker_id}: {day.isoformat()}")
            target = _decimal(capacity.target_effort, f"workers[{worker_id}].target_effort")
            plannable = _decimal(
                capacity.plannable_effort, f"workers[{worker_id}].plannable_effort"
            )
            if plannable > target:
                raise _error(
                    f"plannable capacity exceeds target for {worker_id} on {day.isoformat()}"
                )
            capacities[day] = plannable
            capacity_payload.append(
                {
                    "day": day.isoformat(),
                    "target_effort": _canonical_decimal(target),
                    "plannable_effort": _canonical_decimal(plannable),
                }
            )
        missing_capacity = expected_day_set - set(capacities)
        if missing_capacity:
            raise _error(
                f"capacity for {worker_id} is missing dates: "
                + ", ".join(day.isoformat() for day in sorted(missing_capacity))
            )
        workers[worker_id] = (worker, baseline_points, capacities)
        worker_payloads.append(
            {
                "worker_id": worker_id,
                "display_name": display_name,
                "baseline_points": [
                    {
                        "day": point.day.isoformat(),
                        "channel": point.channel,
                        "task_count": _canonical_decimal(point.task_count),
                        "effort": _canonical_decimal(point.effort),
                    }
                    for point in baseline_points
                ],
                "capacity_days": sorted(capacity_payload, key=lambda row: row["day"]),
            }
        )
    if not workers:
        raise _error("at least one worker is required")

    workflow_ids = tuple(
        _text(value, f"workflow_ids[{index}]")
        for index, value in enumerate(snapshot.workflow_ids)
    )
    if not workflow_ids or len(workflow_ids) != len(set(workflow_ids)):
        raise _error("workflow_ids must contain unique source workflow IDs")
    expected_workflow_ids = set(workflow_ids)

    workflow_daily_by_worker: dict[str, dict[str, dict[date, Decimal]]] = defaultdict(
        lambda: defaultdict(dict)
    )
    baseline_payload: list[dict[str, str]] = []
    seen_baseline_rows: set[tuple[str, str, date]] = set()
    for index, row in enumerate(snapshot.workflow_baseline_effort):
        worker_id = _text(row.worker_id, f"workflow_baseline_effort[{index}].worker_id").lower()
        if worker_id not in workers:
            raise _error(f"workflow baseline references unknown worker: {worker_id}")
        workflow_id = _text(
            row.workflow_id, f"workflow_baseline_effort[{index}].workflow_id"
        )
        if workflow_id not in expected_workflow_ids:
            raise _error(f"workflow baseline references unknown workflow: {workflow_id}")
        if row.day not in expected_day_set:
            raise _error(
                f"workflow baseline date {row.day.isoformat()} is outside the shared window"
            )
        key = (worker_id, workflow_id, row.day)
        if key in seen_baseline_rows:
            raise _error(
                "duplicate workflow baseline row: "
                f"{worker_id}/{workflow_id}/{row.day.isoformat()}"
            )
        seen_baseline_rows.add(key)
        effort = _decimal(row.effort, f"workflow_baseline_effort[{index}].effort")
        workflow_daily_by_worker[worker_id][workflow_id][row.day] = effort
        baseline_payload.append(
            {
                "worker_id": worker_id,
                "workflow_id": workflow_id,
                "day": row.day.isoformat(),
                "effort": _canonical_decimal(effort),
            }
        )

    lanes_by_worker: dict[str, list[SnapshotLane]] = defaultdict(list)
    lane_payloads: list[dict[str, object]] = []
    seen_lane_ids: set[str] = set()
    for index, lane in enumerate(snapshot.lanes):
        worker_id = _text(lane.worker_id, f"lanes[{index}].worker_id").lower()
        if worker_id not in workers:
            raise _error(f"lane references unknown worker: {worker_id}")
        lane_id = _text(lane.lane_id, f"lanes[{index}].lane_id")
        if lane_id in seen_lane_ids:
            raise _error(f"duplicate lane_id: {lane_id}")
        seen_lane_ids.add(lane_id)
        workflow_id = _text(lane.workflow_id, f"lanes[{index}].workflow_id")
        if workflow_id not in expected_workflow_ids:
            raise _error(f"lane references unknown workflow: {workflow_id}")
        workflow_name = _text(lane.workflow_name, f"lanes[{index}].workflow_name")
        workflow_status = _text(lane.workflow_status, f"lanes[{index}].workflow_status").lower()
        if workflow_status not in _WORKFLOW_STATUSES:
            raise _error(f"unsupported workflow_status for lane {lane_id}: {workflow_status}")
        lane_type = _text(lane.lane_type, f"lanes[{index}].lane_type").lower()
        if lane_type not in _LANE_TYPES:
            raise _error(f"unsupported lane_type for lane {lane_id}: {lane_type}")
        freshness = _text(
            lane.source_freshness_status, f"lanes[{index}].source_freshness_status"
        ).lower()
        if freshness != "fresh":
            raise _error(f"lane {lane_id} inventory is not fresh")
        source_age = snapshot.source_extracted_at - lane.source_as_of
        if source_age < timedelta(0) or source_age > timedelta(minutes=5):
            raise _error(f"lane {lane_id} source_as_of is not fresh at extraction")
        if not isinstance(lane.enabled, bool) or not isinstance(lane.policy_enabled, bool):
            raise _error(f"lane {lane_id} enablement flags must be booleans")
        priority_rank = lane.priority_rank
        if priority_rank is not None:
            priority_rank = _count(priority_rank, f"lanes[{index}].priority_rank")
        active_count = _count(lane.active_count, f"lanes[{lane_id}].active_count")
        target_count = _count(lane.target_count, f"lanes[{lane_id}].target_count")
        inventory_count = _count(
            lane.inventory_available_count, f"lanes[{lane_id}].inventory_available_count"
        )
        marginal_points = _validate_points(
            tuple(
                SnapshotPoint(
                    day=point.day,
                    channel=point.channel,
                    task_count=_decimal(point.task_count, f"lanes[{lane_id}].task_count"),
                    effort=_decimal(point.effort, f"lanes[{lane_id}].effort"),
                )
                for point in lane.marginal_points
            ),
            expected_days=expected_days,
            field=f"lanes[{lane_id}].marginal_points",
        )
        normalized_lane = SnapshotLane(
            worker_id=worker_id,
            lane_id=lane_id,
            workflow_id=workflow_id,
            workflow_name=workflow_name,
            workflow_status=workflow_status,
            priority_rank=priority_rank,
            enabled=lane.enabled,
            policy_enabled=lane.policy_enabled,
            lane_type=lane_type,
            active_count=active_count,
            target_count=target_count,
            inventory_available_count=inventory_count,
            source_as_of=lane.source_as_of,
            source_freshness_status=freshness,
            marginal_points=marginal_points,
        )
        lanes_by_worker[worker_id].append(normalized_lane)
        lane_payloads.append(
            {
                "worker_id": worker_id,
                "lane_id": lane_id,
                "workflow_id": workflow_id,
                "workflow_name": workflow_name,
                "workflow_status": workflow_status,
                "priority_rank": priority_rank,
                "enabled": lane.enabled,
                "policy_enabled": lane.policy_enabled,
                "lane_type": lane_type,
                "active_count": active_count,
                "target_count": target_count,
                "inventory_available_count": inventory_count,
                "source_as_of": lane.source_as_of.isoformat(),
                "source_freshness_status": freshness,
                "marginal_points": [
                    {
                        "day": point.day.isoformat(),
                        "channel": point.channel,
                        "task_count": _canonical_decimal(point.task_count),
                        "effort": _canonical_decimal(point.effort),
                    }
                    for point in marginal_points
                ],
            }
        )

    input_digest = canonical_digest(
        {
            "contract_version": 1,
            "target_owner_id": owner_id,
            "source_snapshot_digest": snapshot.source_snapshot_digest,
            "source_extracted_at": snapshot.source_extracted_at.isoformat(),
            "horizon_start": snapshot.horizon_start.isoformat(),
            "horizon_days": HORIZON_DAYS,
            "ready_record_limit": ready_record_limit,
            "workflow_ids": sorted(workflow_ids),
            "workers": sorted(worker_payloads, key=lambda row: str(row["worker_id"])),
            "lanes": sorted(lane_payloads, key=lambda row: str(row["lane_id"])),
            "workflow_baseline_effort": sorted(
                baseline_payload,
                key=lambda row: (row["worker_id"], row["workflow_id"], row["day"]),
            ),
        }
    )

    worker_results: list[SnapshotWorkerOptimization] = []
    all_recommendations: list[WaterfallRecommendation] = []
    attention: list[SnapshotAttention] = []
    remaining_ready_records = ready_record_limit
    for worker_id in sorted(workers):
        _raw_worker, baseline_points, capacities = workers[worker_id]
        workflow_daily = {
            workflow_id: dict(day_values)
            for workflow_id, day_values in workflow_daily_by_worker[worker_id].items()
        }
        missing_workflows = expected_workflow_ids - set(workflow_daily)
        if missing_workflows:
            raise _error(
                f"workflow baseline for {worker_id} is missing workflows: "
                + ", ".join(sorted(missing_workflows))
            )
        for workflow_id in workflow_ids:
            missing_days = expected_day_set - set(workflow_daily[workflow_id])
            if missing_days:
                raise _error(
                    f"workflow baseline for {worker_id}/{workflow_id} is missing dates: "
                    + ", ".join(day.isoformat() for day in sorted(missing_days))
                )
        baseline_daily: dict[date, Decimal] = defaultdict(lambda: ZERO)
        for point in baseline_points:
            baseline_daily[point.day] += point.effort
        workflow_totals: dict[date, Decimal] = defaultdict(lambda: ZERO)
        for day_values in workflow_daily.values():
            for day, effort in day_values.items():
                workflow_totals[day] += effort
        for day in expected_days:
            if workflow_totals[day] != baseline_daily[day]:
                raise _error(
                    f"workflow baseline does not reconcile for {worker_id} on {day.isoformat()}: "
                    f"{workflow_totals[day]} != {baseline_daily[day]}"
                )
            if baseline_daily[day] > capacities[day]:
                attention.append(
                    SnapshotAttention(
                        code="baseline_over_capacity",
                        worker_id=worker_id,
                        day=day,
                        observed_effort=baseline_daily[day],
                        plannable_effort=capacities[day],
                    )
                )

        baseline_curve = _curve(
            baseline_points,
            horizon_start=snapshot.horizon_start,
            workflow_daily_effort=workflow_daily,
        )
        lane_rows: list[LaneDemand] = []
        marginal_by_lane: dict[str, ProjectionCurve] = {}
        queue_by_lane: dict[str, int] = {}
        for lane in lanes_by_worker[worker_id]:
            lane_rows.append(
                LaneDemand(
                    lane_id=lane.lane_id,
                    workflow_id=lane.workflow_id,
                    workflow_name=lane.workflow_name,
                    priority_rank=lane.priority_rank,
                    enabled=lane.enabled,
                    policy_enabled=lane.policy_enabled,
                    lane_type=lane.lane_type,
                    active_count=lane.active_count,
                    target_count=lane.target_count,
                    queue_remaining=lane.inventory_available_count,
                )
            )
            marginal_by_lane[lane.lane_id] = _curve(
                lane.marginal_points,
                horizon_start=snapshot.horizon_start,
                workflow_daily_effort={},
            )
            queue_by_lane[lane.lane_id] = lane.inventory_available_count

        waterfall = allocate_predictive_waterfall(
            lane_rows,
            baseline_curve=baseline_curve,
            marginal_curves_by_lane=marginal_by_lane,
            plannable_effort_by_day=capacities,
            candidate_queue_remaining=queue_by_lane,
            max_total_starts=remaining_ready_records,
            priority_overrides={},
        )
        recommended_daily = waterfall.recommended_curve.effort_by_day()
        overflow_days = [
            day
            for day in expected_days
            if recommended_daily.get(day, ZERO) > capacities[day]
            and recommended_daily.get(day, ZERO) > baseline_daily[day]
        ]
        if overflow_days:
            raise _error(
                "optimizer produced a recommendation above plannable capacity on "
                + ", ".join(day.isoformat() for day in overflow_days)
            )
        starts = sum(row.recommended_new_items for row in waterfall.recommendations)
        if remaining_ready_records is not None:
            remaining_ready_records -= starts
        worker_results.append(
            SnapshotWorkerOptimization(
                worker_id=worker_id,
                display_name=_text(workers[worker_id][0].display_name, "display_name"),
                baseline_curve=baseline_curve,
                recommended_curve=waterfall.recommended_curve,
                recommendations=waterfall.recommendations,
            )
        )
        all_recommendations.extend(waterfall.recommendations)

    recommendations = tuple(all_recommendations)
    attention_rows = tuple(
        sorted(attention, key=lambda row: (row.worker_id, row.day, row.code))
    )
    recommended_start_count = sum(row.recommended_new_items for row in recommendations)
    output_payload = {
        "contract_version": 1,
        "input_digest": input_digest,
        "source_snapshot_digest": snapshot.source_snapshot_digest,
        "horizon_start": snapshot.horizon_start.isoformat(),
        "horizon_days": HORIZON_DAYS,
        "ready_record_limit": ready_record_limit,
        "recommended_start_count": recommended_start_count,
        "workers": [
            {
                "worker_id": worker.worker_id,
                "display_name": worker.display_name,
                "baseline_curve": _curve_payload(worker.baseline_curve),
                "recommended_curve": _curve_payload(worker.recommended_curve),
                "recommendations": [
                    _recommendation_payload(row) for row in worker.recommendations
                ],
            }
            for worker in worker_results
        ],
        "attention": [
            {
                "code": row.code,
                "worker_id": row.worker_id,
                "day": row.day.isoformat(),
                "observed_effort": _canonical_decimal(row.observed_effort),
                "plannable_effort": _canonical_decimal(row.plannable_effort),
            }
            for row in attention_rows
        ],
    }
    return SnapshotOptimizationResult(
        source_snapshot_digest=snapshot.source_snapshot_digest,
        input_digest=input_digest,
        output_digest=canonical_digest(output_payload),
        horizon_start=snapshot.horizon_start,
        horizon_days=HORIZON_DAYS,
        workers=tuple(worker_results),
        recommendations=recommendations,
        attention=attention_rows,
        recommended_start_count=recommended_start_count,
        ready_record_limit=ready_record_limit,
    )


__all__ = [
    "HORIZON_DAYS",
    "Snapshot",
    "SnapshotAttention",
    "SnapshotBaselineRow",
    "SnapshotCapacityDay",
    "SnapshotError",
    "SnapshotLane",
    "SnapshotOptimizationResult",
    "SnapshotPoint",
    "SnapshotWorker",
    "SnapshotWorkerOptimization",
    "canonical_digest",
    "compute_source_digest",
    "optimize_snapshot",
    "seal_snapshot_payload",
    "snapshot_from_payload",
    "verify_snapshot_digest",
]
