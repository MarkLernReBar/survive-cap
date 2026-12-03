"""Shared fixtures: a valid, digest-sealed 30-day snapshot."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from survive_cap.optimizer import seal_snapshot_payload
from survive_cap.weights import DEFAULT_HORIZON_DAYS

WORKER = "owner@example.com"
WORKFLOW_ID = "wf-retention"


def build_snapshot_payload(
    *,
    worker_id: str = WORKER,
    horizon_start: date = date(2026, 1, 5),
    extracted_at: datetime | None = None,
    inventory_available_count: int = 8,
    target_count: int = 10,
    active_count: int = 0,
    marginal_day_zero_effort: str = "1",
) -> dict[str, object]:
    extracted = extracted_at or datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)
    days = [horizon_start + timedelta(days=offset) for offset in range(DEFAULT_HORIZON_DAYS)]
    return {
        "contract_version": 1,
        "target_owner_id": worker_id,
        "source_extracted_at": extracted.isoformat(),
        "horizon_start": horizon_start.isoformat(),
        "horizon_days": DEFAULT_HORIZON_DAYS,
        "ready_record_limit": None,
        "workers": [
            {
                "worker_id": worker_id,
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
                "worker_id": worker_id,
                "workflow_id": WORKFLOW_ID,
                "day": day.isoformat(),
                "effort": "0",
            }
            for day in days
        ],
        "lanes": [
            {
                "worker_id": worker_id,
                "lane_id": "lane-alpha",
                "workflow_id": WORKFLOW_ID,
                "workflow_name": "Retention",
                "workflow_status": "active",
                "priority_rank": 1,
                "enabled": True,
                "policy_enabled": True,
                "lane_type": "steady_state",
                "active_count": active_count,
                "target_count": target_count,
                "inventory_available_count": inventory_available_count,
                "source_as_of": extracted.isoformat(),
                "source_freshness_status": "fresh",
                "marginal_points": [
                    {
                        "day": day.isoformat(),
                        "channel": "call",
                        "task_count": "1",
                        "effort": (marginal_day_zero_effort if day == days[0] else "0"),
                    }
                    for day in days
                ],
            }
        ],
    }


@pytest.fixture()
def sealed_payload() -> dict[str, object]:
    return seal_snapshot_payload(build_snapshot_payload())


@pytest.fixture()
def tiny_workflow():
    from survive_cap.projection import Workflow, WorkflowStep

    return Workflow(
        workflow_id="wf-tiny",
        steps=(
            WorkflowStep(1, channel="call", delay_value=0, requires_effort=True),
            WorkflowStep(2, channel="auto_message", delay_value=0),
            WorkflowStep(3, channel="social", delay_value=1, requires_effort=True),
        ),
    )


__all__ = ["WORKER", "WORKFLOW_ID", "build_snapshot_payload"]
