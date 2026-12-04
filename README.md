# survive-cap

Fail-closed capacity forecasting for multi-step workflows.

`survive-cap` answers a question every scheduling pipeline eventually asks: *how
much work will this queue actually create over the next month?* The naive answer
— count the items, multiply by the cost of the full workflow — is wrong in a
specific, measurable direction. It overcounts, because not every item reaches
every step. Some complete, some exit early, and some are still in flight.

The library treats that as a survival problem. It estimates a
**Kaplan-Meier reach curve** from workflow history, prices only the steps an item
is likely to reach, spreads overdue backlog instead of stacking it, allocates new
starts with a **predictive waterfall**, and refuses to act on any input it cannot
verify. It is a small, readable library with **zero runtime dependencies** beyond
the Python standard library.


## Demo Video

[![Watch survive-cap demo](assets/demo-poster.png)](assets/demo.mp4)

*[Watch the 15-second interactive product demo (MP4)](assets/demo.mp4)*

## The bug this exists to prevent

Consider a four-step workflow where three steps require effort — a call, a
social touch, another call — costing `1.0 + 0.5 + 1.0 = 2.5` effort units per
item. Ten in-flight items look like `25.0` units of work.

But suppose the history says a third of items exit before the last steps. The
survival-weighted projection for those same ten items is about `10.6` units. The
naive number is not a rounding error; it is roughly **two and a half times** the
real load. A capacity plan built on it either under-provisions staff or throttles
a queue that was never overloaded. Both failures are silent, because the
projection still "renders".

`survive-cap` estimates the exit rate from history and subtracts the work that
will not happen. When it cannot estimate — too little history — it says so
instead of guessing.

## Pipeline

```mermaid
flowchart LR
    A["Workflow History<br/>completed / exited / censored"] --> B["Kaplan-Meier<br/>Reach Curve"]
    B --> C["Horizon<br/>Projection"]
    C --> D["SHA-256<br/>Snapshot Optimizer"]
    D --> E["Transition<br/>Commitment Ledger"]
```

## What's in the box

| Module | Responsibility | Safety property |
| --- | --- | --- |
| `survival` | Kaplan-Meier reach curve over completions, observed exits, and right-censored in-flight items | Below `MIN_HISTORY` informative observations it returns an **upper bound flag**, never a fabricated curve |
| `projection` | Dated, per-channel effort curve from survival curves and channel weights | Overdue backlog is spread across open days, not stacked on day one |
| `waterfall` | Priority-ordered allocation of new starts across lanes | A start is accepted only if the whole horizon fits budget **and** the distance-weighted deviation improves |
| `optimizer` | 30-day optimization over one immutable snapshot | Recomputes the snapshot's SHA-256 digest and fails closed on any mismatch; validates structure before acting |
| `transitions` | Capacity admission for owner handoffs | All-or-none preview plus an optimistic commit that rejects a stale budget reading |
| `weights` | Channel and step-type effort weights | Overridable per call; no hidden global tuning |

## Install and run

Python 3.11 or newer. No runtime dependencies; `pytest` and `ruff` are the only
development extras.

```sh
# straight from the source repository
pip install "git+https://github.com/MarkLernReBar/survive-cap.git"

# or editable, with the development extras (pytest, ruff, mypy)
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'

survive-cap demo                 # the full end-to-end proof
PYTHONPATH=src python3 examples/demo.py
pytest -v
ruff check src tests examples
mypy src --ignore-missing-imports
```

`survive-cap forecast` optimizes a digest-sealed snapshot:

```sh
survive-cap forecast --snapshot snapshot.json --owner owner@example.com
survive-cap forecast --snapshot snapshot.json --owner owner@example.com --json
```

## Kaplan-Meier censored survival curves

Each item is reduced to `(reached_step, status)`. Three cases matter:

* **completed** — survived every transition;
* **exited / cancelled / failed** — an observed event at that step;
* **active / paused** — *right-censored*: it reached that step and its later
  outcome is unknown.

The estimator records `S(1) = 1` and applies one factor per step:

```
S(k+1) = S(k) * (at_risk(k) - exits(k)) / at_risk(k)
```

An item censored at step `k` is in neither `at_risk(k)` nor `exits(k)`: that
transition has not been observed for it. An item that reached a later step, or
completed, is at risk for `k` because it demonstrably passed it. The full
derivation, a worked example, and the precision of each arithmetic step are in
[docs/math-and-invariants.md](docs/math-and-invariants.md).

Censoring is the part naive pipelines get wrong. Treating an in-flight item as a
survivor inflates the projection; treating it as an exit deflates it. Kaplan-Meier
is the estimate that uses only what the data actually observed.

```python
from survive_cap.survival import SurvivalObservation, estimate_survival

estimate = estimate_survival(
    [
        SurvivalObservation(4, "completed"),
        SurvivalObservation(2, "exited"),
        SurvivalObservation(2, "active"),   # censored
    ],
    max_step=4,
)
print(estimate.curve)           # {} -- only 3 informative items, below MIN_HISTORY
print(estimate.is_upper_bound)  # True
```

## Upper-bound labeling when history is thin

`MIN_HISTORY = 10` informative observations is the floor. Below it, the estimate
is not weak — it is absent, and the library says so:

```python
from survive_cap.survival import MIN_HISTORY, SurvivalObservation, estimate_survival

estimate = estimate_survival(
    [SurvivalObservation(4, "completed"), SurvivalObservation(2, "exited")],
    max_step=4,
)

print(MIN_HISTORY)              # 10
print(estimate.source)          # "insufficient_history"
print(estimate.is_upper_bound)  # True
print(estimate.curve)           # {}  -- an empty curve, not a plausible one
```

A missing curve is read as probability `1` downstream, which is exactly what
"upper bound" means. The projection collects the affected lane ids in
`ProjectionCurve.lanes_without_history` so a report can mark the forecast as an
upper bound rather than presenting the assumption as fact. No silent default
curve, no `None`-by-accident.

## Immutable snapshot SHA-256 verification

Reverse-engineering *why* a forecast changed is impossible when it read live
state. `optimizer` accepts one frozen JSON snapshot and refuses to use it unless
it can prove the content is unaltered:

1. the snapshot is canonicalized (`sort_keys`, compact separators) with the
   digest field removed, and hashed with SHA-256;
2. `snapshot_from_payload` recomputes that hash and compares it to the declared
   `source_snapshot_digest`;
3. any mismatch raises `SnapshotError` before the snapshot drives anything.

A digest-correct snapshot still has to pass structural validation — complete
30-day envelope, fresh inventory, reconciling per-workflow baselines, known lane
types, a matching owner — before a recommendation is produced. Every rejection
has a test. See [`docs/math-and-invariants.md`](docs/math-and-invariants.md) §3.

```python
from datetime import date, datetime, timedelta, timezone

from survive_cap.optimizer import (
    optimize_snapshot,
    seal_snapshot_payload,
    snapshot_from_payload,
)

OWNER = "owner@example.com"
start = date(2026, 1, 5)
extracted = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)
days = [start + timedelta(days=offset) for offset in range(30)]

raw_snapshot = {
    "contract_version": 1,
    "target_owner_id": OWNER,
    "source_extracted_at": extracted.isoformat(),
    "horizon_start": start.isoformat(),
    "horizon_days": 30,
    "ready_record_limit": None,
    "workers": [
        {
            "worker_id": OWNER,
            "display_name": "Owner One",
            "baseline_points": [
                {"day": d.isoformat(), "channel": "other", "task_count": "0", "effort": "0"}
                for d in days
            ],
            "capacity_days": [
                {"day": d.isoformat(), "target_effort": "10", "plannable_effort": "10"}
                for d in days
            ],
        }
    ],
    "workflow_ids": ["wf-retention"],
    "workflow_baseline_effort": [
        {"worker_id": OWNER, "workflow_id": "wf-retention", "day": d.isoformat(), "effort": "0"}
        for d in days
    ],
    "lanes": [
        {
            "worker_id": OWNER,
            "lane_id": "lane-alpha",
            "workflow_id": "wf-retention",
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
                    "day": d.isoformat(),
                    "channel": "call",
                    "task_count": "1",
                    "effort": ("1" if d == days[0] else "0"),
                }
                for d in days
            ],
        }
    ],
}

payload = seal_snapshot_payload(raw_snapshot)   # attaches the SHA-256 digest
snapshot = snapshot_from_payload(payload)       # strict parse + digest check
result = optimize_snapshot(snapshot, authenticated_owner_id=OWNER)
print(result.recommended_start_count)           # 8
print(result.output_digest[:16])
```

## Predictive waterfall allocation

New starts are assigned lane by lane in priority order. For each candidate start
the allocator requires **both**:

1. no day in the horizon exceeds its plannable effort, and
2. the distance-weighted deviation from the daily budget strictly improves.

Because the check is over the whole horizon and is applied before the start is
committed, a lane that would spike a single day is refused outright. Near days
are weighted more heavily than far days. A lane whose marginal curve is entirely
automation is capacity-free and fills its target directly. Fixed-list lanes are
bounded by their remaining queue.

> **Note on the deviation gate.** Comparing before/after deviation per candidate
> is deliberate: filling by total cost alone accepts an early-day spike as long
> as the horizon total fits. The waterfall refuses that start and lets a
> lower-priority lane use the day instead.

## Conflict-safe transition admission

When work moves between owners, `transitions` separates the decision from the
write:

* **preview** is pure and deterministic: given demands, eligible lanes, and each
  owner's available effort, it allocates all-or-none and returns either a
  complete plan or the exact deficits (`round_robin` or `capacity_first`);
* **commit** re-checks the budget fingerprint and available effort at commit
  time. If either moved since the preview, it raises
  `CapacityCommitmentConflict` instead of double-spending;
* re-committing the same plan with the same request is idempotent; committing it
  with a different request is a conflict.

```python
from decimal import Decimal

from survive_cap.transitions import (
    BudgetState,
    CommitmentLedger,
    TransitionDemand,
    TransitionLane,
)

ledger = CommitmentLedger()
ledger.add_budget(                          # owner capacity snapshot
    BudgetState(
        budget_id="budget-a",
        owner_id="owner@example.com",
        daily_effort=Decimal("5"),
    )
)
preview = ledger.preview(
    target_owner_id="dispatcher@example.com",
    demands=[TransitionDemand("item-0", "wf-retention", Decimal("2"))],
    lanes=[TransitionLane("lane-a", "wf-retention", "owner@example.com")],
)
print(preview.status)                       # "ready"
confirmation = ledger.commit("plan-1", preview)   # raises if the reading went stale
print(confirmation.created)                 # True
```

## Run the executable proof

`examples/demo.py` builds a synthetic cohort with completions, early exits, and
censored in-flight items, then walks the whole pipeline and asserts each
invariant:

```
1. Kaplan-Meier reach curve vs. the naive all-steps bound
2. Horizon projection: survived steps only
3. Fail-closed snapshot optimization (SHA-256 verified)
4. Transition admission and optimistic commit conflict
```

It returns `0` only when every demonstration holds, so it is a check as well as
narration. The same code backs `survive-cap demo`.

## Design notes

* **Standard library only.** `decimal.Decimal` for all capacity arithmetic, so
  money-like quantities never touch binary floating point. `dataclasses` for the
  contracts, `hashlib`/`json` for digests, `datetime` for scheduling.
* **Pure decision functions.** The library computes plans; it does not read or
  write a store. Persistence is the caller's concern, which keeps the arithmetic
  testable and the blast radius small.
* **Fail closed.** Every input that cannot be verified raises. There is no
  fallback that hides a broken upstream.
* **Honest labels.** An assumption is returned as an upper bound with a reason
  code, never as a measurement.

## Testing

The suite covers exact Kaplan-Meier arithmetic, censored observations, the
low-history fallback, snapshot digest tamper rejection, structural validation,
waterfall allocation and its overflow refusal, and transition conflict
detection.

```sh
pytest -v
```

## License

MIT. See [LICENSE](LICENSE).
