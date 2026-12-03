"""Kaplan-Meier step survival from right-censored workflow observations.

The cost of a multi-step workflow is the sum of its steps, but not every item
that enters the workflow reaches every step. Some complete it, some exit early,
and some are still in flight when the forecast is built. Counting the full
sequence for every item therefore overcounts: it adds the work of steps that
will never fire.

This module turns workflow history into a **reach curve** ``P(reach step k)``
with a Kaplan-Meier product over steps. It is disciplined about what each kind
of observation means:

* an item that **exited** at step ``k`` is an observed exit at ``k``;
* an item that **completed** the workflow survived every step;
* an item that is **active** or **paused** at step ``k`` is *right-censored*:
  it reached ``k`` and its later outcome is unknown. It counts as at risk only
  for the transitions it has already passed, never for the one it is sitting on,
  because that outcome has not been observed yet.

A cohort with fewer than ``MIN_HISTORY`` informative observations is not
enough to estimate from. Rather than inventing a curve, the module returns an
:class:`SurvivalEstimate` flagged as an upper bound, and the projection labels
the affected lanes instead of presenting an assumption as a measurement.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

MIN_HISTORY = 10
COMPLETED_STATUS = "completed"
EXIT_STATUSES = frozenset({"cancelled", "exited", "failed"})
CENSORED_STATUSES = frozenset({"active", "paused"})
READ_STATUSES = ("active", "cancelled", "completed", "exited", "failed", "paused")

PRECISION = Decimal("0.000001")
ZERO = Decimal("0")
ONE = Decimal("1")


@dataclass(frozen=True, slots=True)
class SurvivalObservation:
    """One item's observed position and status at read time."""

    reached_step: int
    status: str

    def normalized(self) -> tuple[int, str]:
        return (max(int(self.reached_step), 0), normalize_status(self.status))


@dataclass(frozen=True, slots=True)
class SurvivalEstimate:
    """A reach curve plus everything needed to label it honestly."""

    max_step: int
    curve: Mapping[int, Decimal]
    observations: int
    informative_observations: int
    source: str  # "history" | "insufficient_history" | "no_steps"

    @property
    def is_upper_bound(self) -> bool:
        """True when the curve cannot be estimated from this history.

        Consumers must surface this: a missing curve is treated as probability
        one downstream, which is an upper bound on remaining work, not a
        measurement of it.
        """

        return self.source != "history"

    def audit_payload(self) -> dict[str, object]:
        return {
            "max_step": self.max_step,
            "observations": self.observations,
            "informative_observations": self.informative_observations,
            "source": self.source,
            "is_upper_bound": self.is_upper_bound,
        }


def normalize_status(status: object) -> str:
    return str(status or "").strip().lower()


def _normalize_observations(
    observations: Iterable[SurvivalObservation | tuple[int, object]],
) -> list[tuple[int, str]]:
    rows: list[tuple[int, str]] = []
    for observation in observations:
        if isinstance(observation, SurvivalObservation):
            rows.append(observation.normalized())
        else:
            reached, status = observation
            rows.append((max(int(reached), 0), normalize_status(status)))
    return rows


def kaplan_meier_reach_curve(
    observations: Iterable[SurvivalObservation | tuple[int, object]],
    *,
    max_step: int,
) -> dict[int, Decimal]:
    """Return ``{step: P(reach that step)}`` for ``1..max_step``.

    The transition out of step ``k`` counts an item as at risk when it passed
    ``k`` (reached a later step or completed) or exited at ``k``. An item
    censored exactly at ``k`` is excluded from that transition, because its
    outcome at ``k`` has not been observed. Recording ``curve[k]`` before
    applying the transition means the curve is a *reach* curve: ``curve[1]`` is
    always one, and ``curve[k + 1]`` is the probability of surviving the
    transition out of ``k``.
    """

    rows = _normalize_observations(observations)
    limit = max(int(max_step), 0)
    curve: dict[int, Decimal] = {}
    survival = ONE
    for step in range(1, limit + 1):
        curve[step] = survival.quantize(PRECISION, rounding=ROUND_HALF_UP)
        at_risk = 0
        exits = 0
        for reached, status in rows:
            if reached < step:
                continue
            if reached > step or status == COMPLETED_STATUS:
                at_risk += 1
            elif status in EXIT_STATUSES:
                at_risk += 1
                exits += 1
        if at_risk > 0:
            survival *= Decimal(at_risk - exits) / Decimal(at_risk)
    return curve


def informative_observation_count(
    observations: Iterable[SurvivalObservation | tuple[int, object]],
) -> int:
    """Count observations that carry information about some transition.

    An item that never started (reached step zero) says nothing. A censored item
    that has not yet passed its first step also says nothing: no transition into
    a later step has been observed for it.
    """

    return sum(
        1
        for reached, status in _normalize_observations(observations)
        if reached >= 1 and (status not in CENSORED_STATUSES or reached >= 2)
    )


def upper_bound_curve(max_step: int) -> dict[int, Decimal]:
    """The all-ones curve used to *display* an assumption as an assumption."""

    return {step: ONE for step in range(1, max(int(max_step), 0) + 1)}


def estimate_survival(
    observations: Iterable[SurvivalObservation | tuple[int, object]],
    *,
    max_step: int,
    min_history: int = MIN_HISTORY,
) -> SurvivalEstimate:
    """Estimate the reach curve, refusing to guess below ``min_history``.

    Returns an empty curve with ``source="insufficient_history"`` (or
    ``"no_steps"`` when the workflow has no steps) instead of a fabricated one.
    Downstream projection reads a missing curve as probability one and reports
    the lane under ``lanes_without_history``; this function is the single place
    that decision is made.
    """

    rows = _normalize_observations(observations)
    limit = max(int(max_step), 0)
    if limit <= 0:
        return SurvivalEstimate(
            max_step=0,
            curve={},
            observations=len(rows),
            informative_observations=0,
            source="no_steps",
        )
    informative = informative_observation_count(rows)
    if informative < int(min_history):
        return SurvivalEstimate(
            max_step=limit,
            curve={},
            observations=len(rows),
            informative_observations=informative,
            source="insufficient_history",
        )
    return SurvivalEstimate(
        max_step=limit,
        curve=kaplan_meier_reach_curve(rows, max_step=limit),
        observations=len(rows),
        informative_observations=informative,
        source="history",
    )


__all__ = [
    "CENSORED_STATUSES",
    "COMPLETED_STATUS",
    "EXIT_STATUSES",
    "MIN_HISTORY",
    "READ_STATUSES",
    "SurvivalEstimate",
    "SurvivalObservation",
    "estimate_survival",
    "informative_observation_count",
    "kaplan_meier_reach_curve",
    "normalize_status",
    "upper_bound_curve",
]
