# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [v0.1.0] - 2026-12-03

### Added

- **`survival`** — Kaplan-Meier reach curves over completions, observed exits,
  and right-censored in-flight items. Below `MIN_HISTORY` informative
  observations the estimator returns an empty curve and sets
  `is_upper_bound=True` rather than fabricating one.
- **`projection`** — dated, per-channel horizon projections that price only the
  steps an item is likely to reach, spreading overdue backlog across open days
  instead of stacking it on day one.
- **`waterfall`** — priority-ordered predictive allocation of new starts. A
  start is admitted only when the whole horizon fits its budget and the
  distance-weighted deviation from the daily target strictly improves.
- **`optimizer`** — 30-day optimization over one immutable JSON snapshot.
  Recomputes the snapshot's SHA-256 digest and fails closed on any mismatch,
  then validates the full structural envelope before recommending.
- **`transitions`** — all-or-none capacity admission for owner handoffs with an
  optimistic commit that rejects a stale budget reading
  (`CapacityCommitmentConflict`) and recognises idempotent retries.
- **`weights`** — channel and step-type effort weights, overridable per call,
  with no hidden global tuning.
- **CLI** — `survive-cap demo` runs the executable proof and
  `survive-cap forecast` optimizes a digest-sealed snapshot (text or `--json`).
- **`py.typed`** marker and PEP 561 typing, checked by `mypy` in CI.
- Zero runtime dependencies: `Decimal`, `dataclasses`, `hashlib`, `json`, and
  the standard library only.

[v0.1.0]: https://github.com/MarkLernReBar/survive-cap/releases/tag/v0.1.0
