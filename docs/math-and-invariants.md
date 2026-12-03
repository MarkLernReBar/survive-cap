# Math and invariants

This note states the arithmetic the library implements and the checks that make
each result safe to act on. Every formula below is exercised by the test suite;
each invariant names the module that enforces it.

## 1. Kaplan-Meier reach curve

### 1.1 What is observed

A workflow has steps `1..K`. Each item in the cohort is read once and reduced to
a pair `(reached, status)`:

| Kind of item | `reached` | `status` | Meaning |
| --- | --- | --- | --- |
| Completed | the workflow's last step | `completed` | survived every transition |
| Observed exit | the step it stopped at | `exited` / `cancelled` / `failed` | an observed event |
| Censored | the step it is sitting on | `active` / `paused` | outcome not yet observed |

Censoring is the whole point. An item that is active at step 3 has told us it
survived steps 1 and 2, and has told us **nothing** about whether it survives the
transition out of step 3. Treating it as a survivor there is an assumption;
treating it as an exit is a fabrication. Kaplan-Meier gives the disciplined
alternative: use it for the transitions it has passed, drop it from the one it
has not.

### 1.2 The estimator

Let `S(k)` be the probability that an item reaches step `k` (the reach curve).
The library records `S(1) = 1` and applies one factor per step `k = 1..K`:

```
at_risk(k) = |{ i : reached_i > k  or  status_i = completed }|
           + |{ i : reached_i = k  and status_i is an exit }|

exits(k)   = |{ i : reached_i = k  and status_i is an exit }|

S(k+1)     = S(k) * (at_risk(k) - exits(k)) / at_risk(k)      if at_risk(k) > 0
           = S(k)                                              otherwise
```

An item censored exactly at `k` appears in neither term of `at_risk(k)`, which
is the mathematical statement of "we have not observed this transition". An item
that reached a step greater than `k` (or completed) is at risk for `k` because
it demonstrably passed `k`. An item that exited at `k` is at risk for `k` and is
the numerator's decrement.

All arithmetic uses `decimal.Decimal`. Each recorded value is quantized to six
places with `ROUND_HALF_UP`, matching the precision callers display.

### 1.3 Worked example

Cohort: 4 completed at step 3, 2 exited at step 2, 1 exited at step 1, 3 active
at step 2.

```
k = 1:  at_risk = 4 + 2 + 3 = 9 (reached > 1),  exits = 0  -> S(2) = 1 * 9/9 = 1
        plus the one item at reached = 1 and exited: at_risk = 10, exits = 1
        S(2) = 9/10 = 0.9
k = 2:  at_risk = 4 (reached 3) + 2 (exited at 2) = 6, exits = 2
        the 3 censored items are excluded
        S(3) = 0.9 * 4/6 = 0.6
k = 3:  at_risk = 4 (completed) + 0 = 4, exits = 0
        S(4) = 0.6 * 4/4 = 0.6
```

`S = {1: 1.0, 2: 0.9, 3: 0.6}`. (The step-1 line above combines both terms for
clarity; the code sums them in one pass.)

### 1.4 Minimum history and upper-bound labeling

A cohort with fewer than `MIN_HISTORY = 10` informative observations cannot
support an estimate. The rule for "informative" is:

```
informative(i)  <=>  reached_i >= 1  and  (status_i is not censored  or  reached_i >= 2)
```

An item that never started, or that is censored on the first step, has observed
no transition and does not count.

Below the threshold, `estimate_survival` returns an **empty** curve with
`source = "insufficient_history"` and `is_upper_bound = True`. It does not return
a fabricated curve and it does not return `None` by accident. A missing curve is
read as probability `1` by `conditional_survival`, so the projection is an
honest upper bound; the affected lane ids are collected in
`ProjectionCurve.lanes_without_history` so a report can label them instead of
presenting the assumption as a measurement.

**Invariant S1.** `is_upper_bound` is true if and only if `source != "history"`.
Enforced by `SurvivalEstimate.is_upper_bound`.

**Invariant S2.** The curve is non-increasing in `k` and lies in `[0, 1]`.
Enforced by construction and checked in `tests/test_survival.py`.

## 2. Projection

### 2.1 Conditional survival

An item already past step `c` should not pay the survival cost of steps before
`c` twice. The projection therefore uses the conditional reach probability

```
P(reach t | reach c) = S(t) / S(c),   t > c
```

clamped to `[0, 1]`; if `S(c) = 0` the result is `0`, and for `t <= c` it is `1`.
A missing point `S(t)` is read as `1`, which is what makes an unestimated lane an
upper bound.

### 2.2 Priced effort

For each remaining step `s` that requires effort,

```
priced_effort(s)  = P(reach s | reach current) * channel_effort[s.channel]
projected_tasks(s) = P(reach s | reach current)
```

Channel weights live in `survive_cap.weights` and are overridable per call
(`channel_rates`), so a caller can reprice a channel without touching the
arithmetic. A step whose `requires_effort` is false contributes nothing.

### 2.3 Scheduling

* `delay_unit = "hours"` adds wall-clock hours.
* `delay_unit = "immediate"` anchors on the base instant.
* otherwise the delay is in days.
* `send_on_weekday` rolls the date forward to that weekday.
* an **effort-bearing** step lands on the next open day, so a Saturday step is
  not scheduled into an unstaffed day.

### 2.4 Overdue catch-up

A first step whose scheduled date precedes the horizon start is overdue. Stacking
the whole backlog on the horizon's first day manufactures an overload spike, so
the backlog is spread:

* with `catch_up_effort_by_day`, fill each open day up to its budget before
  advancing; a day always receives at least one item so the walk cannot stall,
  and empty-budget days are skipped while a later open day exists;
* without a budget, spread round-robin over the first
  `DEFAULT_OVERDUE_CATCH_UP_DAYS = 5` open days;
* anything that does not fit lands on the last open day so it stays visible
  rather than being dropped.

Later steps of the same item follow from the catch-up day exactly as they follow
from any other anchor.

**Invariant P1.** Overdue items are never all placed on the horizon's first day
when more than one open day is available. Checked in `tests/test_projection.py`.

## 3. Fail-closed snapshot integrity

The optimizer accepts one frozen snapshot and refuses to proceed if it cannot
prove the snapshot is the one that was measured.

### 3.1 Digest

The snapshot is a JSON object. Its canonical form is

```
canonical(payload) = json.dumps(payload_without_digest,
                                sort_keys=True,
                                separators=(",", ":"),
                                ensure_ascii=False)
```

and `source_snapshot_digest = sha256(canonical.encode("utf-8")).hexdigest()`.
The digest field itself is excluded from the hashed body, so sealing is
idempotent: `seal_snapshot_payload` can be called on an already-sealed payload.

`snapshot_from_payload` recomputes the digest and compares it to the declared
value. A mismatch raises `SnapshotError` **before** the snapshot is used for
anything. A missing or malformed digest raises as well. There is no path that
falls back to the declared content.

**Invariant O1.** Changing any field changes the recomputed digest, so a tampered
snapshot is rejected. Checked in `tests/test_optimizer.py`.

### 3.2 Structural validation

Even a digest-correct snapshot must pass these checks before it can drive a
recommendation:

1. `contract_version == 1`; unknown or missing fields are rejected.
2. `horizon_days == 30`; every point and capacity day falls inside the shared
   30-day window.
3. Envelope present for **every** day for every worker; no duplicate dates.
4. `plannable_effort <= target_effort` for every worker-day.
5. Every lane's `source_freshness_status == "fresh"` and
   `source_as_of` no more than 5 minutes before `source_extracted_at`.
6. `lane_type` and `workflow_status` are from the supported sets.
7. Workflow baseline rows cover **every** `(worker, workflow, day)` and sum, per
   day, to the worker's baseline envelope. A reconciliation failure is an error.
8. Lanes reference a known worker and a known workflow; ids are unique.
9. `target_owner_id` matches the authenticated owner.

After allocation, one more check: no recommended day may exceed its plannable
budget unless the baseline already exceeded it, in which case the excess is
reported as `baseline_over_capacity` attention rather than hidden.

**Invariant O2.** A recommendation is never produced from a snapshot that fails
any check above. Each check has a dedicated rejection test.

## 4. Predictive waterfall allocation

Lanes are visited in priority order (`priority_rank`, then name, then id;
`priority_overrides` win). For each lane the allocator tries to add one item at a
time. A start is accepted only if **both** hold:

1. **Feasibility:** for every day in the horizon,
   `projected_effort(day) <= plannable_effort(day)`.
2. **Improvement:** the distance-weighted deviation strictly decreases.

The deviation is

```
D = sum over days of |plannable(day) - projected(day)| / offset(day)
offset(day) = (day - horizon_start).days + 1
```

Near days carry more weight than far days, because far-day projections rest on
more assumptions. Condition (1) is checked before condition (2), and the start
is committed only when both pass, so a lane that would spike one day is refused
rather than accepted and repaired later.

Per-lane cap:

* `lane_type == "fixed_list"` -> `queue_remaining`;
* otherwise -> `max(0, target_count - active_count)`, further bounded by
  `queue_remaining` when known;
* a lane with an all-automation marginal curve (zero effort) is capacity-free
  and fills its cap directly;
* `max_total_starts` is a shared cap consumed in priority order.

**Invariant W1.** The recommended curve never exceeds a plannable day unless the
baseline already did. Enforced in `waterfall` and re-checked in `optimizer`.

**Invariant W2.** Allocation is deterministic: the same lanes, curves, and caps
produce the same result. Checked in `tests/test_waterfall.py`.

## 5. Transition admission and optimistic commitment

### 5.1 Preview

Given demands `(item, workflow, required_effort)`, eligible lanes
`(lane, workflow, owner)`, and a capacity snapshot per owner, the preview
allocates all-or-none:

* `round_robin` rotates across a workflow's eligible lanes;
* `capacity_first` prefers the owner with the most remaining effort, tie-broken
  by owner id then lane id;
* an owner whose `reason_code` is not `capacity_available` is never selected;
* if any demand cannot be placed, the preview is `blocked` with an empty
  allocation list and one deficit per unplaced item.

Every preview carries a `request_fingerprint` over the demands, lanes, and
capacity snapshot.

### 5.2 Commit

`CommitmentLedger.commit` re-checks, at commit time:

1. the plan id, if already committed, names the same allocation signature
   (idempotent), otherwise it is a conflict;
2. each owner's current budget fingerprint equals the one in the preview;
3. each owner's currently available effort covers the committed total.

Only then does it apply the commitment and bump each budget's version, which
changes its fingerprint. A second commit carrying a preview built from the old
reading therefore fails the fingerprint check — the optimistic guard.

**Invariant T1.** A stale preview can never double-spend. Checked in
`tests/test_transitions.py`.

**Invariant T2.** Committing the same plan twice with the same request is
idempotent (`created == False`); committing it with a different request raises
`CapacityCommitmentConflict`.

## 6. Summary of enforced checks

| Id | Statement | Enforcer | Test |
| --- | --- | --- | --- |
| S1 | `is_upper_bound <=> source != "history"` | `survival.estimate_survival` | `test_survival.py` |
| S2 | reach curve non-increasing in `[0, 1]` | KM product | `test_survival.py` |
| P1 | overdue backlog is spread, not stacked | `projection._catch_up_days_for_overdue` | `test_projection.py` |
| O1 | tampered snapshot digest is rejected | `optimizer.verify_snapshot_digest` | `test_optimizer.py` |
| O2 | recommendations require a faithful snapshot | `optimizer.optimize_snapshot` | `test_optimizer.py` |
| W1 | no projection above plannable capacity | `waterfall.allocate_predictive_waterfall` | `test_waterfall.py` |
| W2 | allocation is deterministic | priority + strict-improvement loop | `test_waterfall.py` |
| T1 | stale preview cannot double-spend | `transitions.CommitmentLedger.commit` | `test_transitions.py` |
| T2 | idempotent / conflicting commits | `transitions.CommitmentLedger.commit` | `test_transitions.py` |
