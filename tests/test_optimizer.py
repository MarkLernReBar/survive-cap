"""Fail-closed snapshot optimizer: digest verification and structural checks."""

from __future__ import annotations

import copy

import pytest
from conftest import WORKER, build_snapshot_payload

from survive_cap.optimizer import (
    HORIZON_DAYS,
    SnapshotError,
    compute_source_digest,
    optimize_snapshot,
    seal_snapshot_payload,
    snapshot_from_payload,
    verify_snapshot_digest,
)


def test_valid_snapshot_optimizes():
    payload = seal_snapshot_payload(build_snapshot_payload())
    snapshot = snapshot_from_payload(payload)
    result = optimize_snapshot(snapshot, authenticated_owner_id=WORKER)
    assert result.recommended_start_count == 8
    assert result.horizon_days == HORIZON_DAYS
    assert result.source_snapshot_digest == payload["source_snapshot_digest"]
    assert len(result.input_digest) == 64
    assert len(result.output_digest) == 64


def test_digest_is_deterministic_for_identical_input():
    first = seal_snapshot_payload(build_snapshot_payload())
    second = seal_snapshot_payload(build_snapshot_payload())
    assert first["source_snapshot_digest"] == second["source_snapshot_digest"]
    a = optimize_snapshot(snapshot_from_payload(first), authenticated_owner_id=WORKER)
    b = optimize_snapshot(snapshot_from_payload(second), authenticated_owner_id=WORKER)
    assert a.output_digest == b.output_digest


def test_tampering_with_a_value_is_rejected():
    payload = seal_snapshot_payload(build_snapshot_payload())
    tampered = copy.deepcopy(payload)
    tampered["lanes"][0]["inventory_available_count"] = 9  # type: ignore[index]
    with pytest.raises(SnapshotError, match="digest does not match"):
        snapshot_from_payload(tampered)


def test_missing_digest_is_rejected():
    payload = build_snapshot_payload()
    with pytest.raises(SnapshotError, match="source_snapshot_digest"):
        snapshot_from_payload(payload)


def test_malformed_digest_is_rejected():
    payload = dict(build_snapshot_payload())
    payload["source_snapshot_digest"] = "not-a-digest"
    with pytest.raises(SnapshotError, match="lowercase SHA-256"):
        snapshot_from_payload(payload)


def test_verify_snapshot_digest_returns_recomputed_value():
    payload = build_snapshot_payload()
    sealed = seal_snapshot_payload(payload)
    assert verify_snapshot_digest(sealed) == compute_source_digest(sealed)


def test_unexpected_field_is_rejected():
    payload = seal_snapshot_payload({**build_snapshot_payload(), "extra": 1})
    with pytest.raises(SnapshotError, match="unexpected fields"):
        snapshot_from_payload(payload)


def test_wrong_owner_is_rejected():
    payload = seal_snapshot_payload(build_snapshot_payload())
    snapshot = snapshot_from_payload(payload)
    with pytest.raises(SnapshotError, match="target owner"):
        optimize_snapshot(snapshot, authenticated_owner_id="someone-else@example.com")


def test_wrong_horizon_length_is_rejected():
    payload = build_snapshot_payload()
    payload["horizon_days"] = 14
    snapshot = snapshot_from_payload(seal_snapshot_payload(payload))
    with pytest.raises(SnapshotError, match="horizon_days"):
        optimize_snapshot(snapshot, authenticated_owner_id=WORKER)


def test_missing_baseline_day_is_rejected():
    payload = build_snapshot_payload()
    payload["workers"][0]["baseline_points"] = payload["workers"][0]["baseline_points"][:-1]  # type: ignore[index]
    snapshot = snapshot_from_payload(seal_snapshot_payload(payload))
    with pytest.raises(SnapshotError, match="missing dates"):
        optimize_snapshot(snapshot, authenticated_owner_id=WORKER)


def test_stale_lane_is_rejected():
    payload = build_snapshot_payload()
    payload["lanes"][0]["source_as_of"] = "2026-01-05T11:00:00+00:00"  # type: ignore[index]
    snapshot = snapshot_from_payload(seal_snapshot_payload(payload))
    with pytest.raises(SnapshotError, match="not fresh at extraction"):
        optimize_snapshot(snapshot, authenticated_owner_id=WORKER)


def test_non_reconciling_baseline_is_rejected():
    payload = build_snapshot_payload()
    payload["workers"][0]["baseline_points"][0]["effort"] = "5"  # type: ignore[index]
    snapshot = snapshot_from_payload(seal_snapshot_payload(payload))
    with pytest.raises(SnapshotError, match="does not reconcile"):
        optimize_snapshot(snapshot, authenticated_owner_id=WORKER)


def test_plannable_over_target_is_rejected():
    payload = build_snapshot_payload()
    payload["workers"][0]["capacity_days"][0]["plannable_effort"] = "11"  # type: ignore[index]
    snapshot = snapshot_from_payload(seal_snapshot_payload(payload))
    with pytest.raises(SnapshotError, match="plannable capacity exceeds target"):
        optimize_snapshot(snapshot, authenticated_owner_id=WORKER)


def test_non_fresh_lane_status_is_rejected():
    payload = build_snapshot_payload()
    payload["lanes"][0]["source_freshness_status"] = "stale"  # type: ignore[index]
    snapshot = snapshot_from_payload(seal_snapshot_payload(payload))
    with pytest.raises(SnapshotError, match="not fresh"):
        optimize_snapshot(snapshot, authenticated_owner_id=WORKER)


def test_unsupported_lane_type_is_rejected():
    payload = build_snapshot_payload()
    payload["lanes"][0]["lane_type"] = "mystery"  # type: ignore[index]
    snapshot = snapshot_from_payload(seal_snapshot_payload(payload))
    with pytest.raises(SnapshotError, match="unsupported lane_type"):
        optimize_snapshot(snapshot, authenticated_owner_id=WORKER)


def test_baseline_over_capacity_produces_attention():
    payload = build_snapshot_payload()
    # Raise baseline and workflow baseline on day 0 above the 10 budget.
    payload["workers"][0]["baseline_points"][0]["effort"] = "12"  # type: ignore[index]
    payload["workflow_baseline_effort"][0]["effort"] = "12"  # type: ignore[index]
    snapshot = snapshot_from_payload(seal_snapshot_payload(payload))
    result = optimize_snapshot(snapshot, authenticated_owner_id=WORKER)
    codes = {row.code for row in result.attention}
    assert codes == {"baseline_over_capacity"}
