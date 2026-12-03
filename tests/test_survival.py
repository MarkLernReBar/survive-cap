"""Kaplan-Meier math: exact values, censoring, and the low-history fallback."""

from __future__ import annotations

from decimal import Decimal

from survive_cap.survival import (
    CENSORED_STATUSES,
    COMPLETED_STATUS,
    EXIT_STATUSES,
    MIN_HISTORY,
    SurvivalObservation,
    estimate_survival,
    informative_observation_count,
    kaplan_meier_reach_curve,
    normalize_status,
    upper_bound_curve,
)


def _cohort() -> list[SurvivalObservation]:
    # 4 completed 3-step workflows, 2 exits at step 2, 1 exit at step 1, and
    # 3 still-active items censored at step 2.
    return [
        *(SurvivalObservation(3, COMPLETED_STATUS) for _ in range(4)),
        *(SurvivalObservation(2, "exited") for _ in range(2)),
        SurvivalObservation(1, "exited"),
        *(SurvivalObservation(2, "active") for _ in range(3)),
    ]


def test_exact_kaplan_meier_reach_curve():
    curve = kaplan_meier_reach_curve(_cohort(), max_step=3)
    # step 1 -> 1 (nothing has transitioned yet)
    # step 2 -> (10 - 1) / 10 = 0.9
    # step 3 -> 0.9 * (6 - 2) / 6 = 0.6
    assert curve == {
        1: Decimal("1.000000"),
        2: Decimal("0.900000"),
        3: Decimal("0.600000"),
    }


def test_reach_curve_is_monotone_and_bounded():
    curve = kaplan_meier_reach_curve(_cohort(), max_step=6)
    values = [curve[step] for step in range(1, 7)]
    assert values == sorted(values, reverse=True)
    assert all(Decimal("0") <= value <= Decimal("1") for value in values)
    # Steps past the observed workflow simply carry the final survival forward.
    assert curve[4] == curve[3] == Decimal("0.600000")


def test_censored_items_are_not_treated_as_exits():
    # Censored-at-2 items count as at risk for step 1 (they passed it) but are
    # excluded from the transition out of step 2. Treating them as observed
    # exits instead would halve the curve.
    base = [SurvivalObservation(3, COMPLETED_STATUS) for _ in range(4)]
    base.append(SurvivalObservation(1, "exited"))
    censored = [*base, *(SurvivalObservation(2, "active") for _ in range(3))]
    observed_exit = [*base, *(SurvivalObservation(2, "exited") for _ in range(3))]
    censored_curve = kaplan_meier_reach_curve(censored, max_step=3)
    exit_curve = kaplan_meier_reach_curve(observed_exit, max_step=3)
    assert censored_curve[3] == Decimal("0.875000")
    assert exit_curve[3] == Decimal("0.500000")


def test_censored_items_still_count_as_at_risk_for_earlier_transitions():
    # One item censored at step 3 is at risk for steps 1 and 2 but not 3.
    base = [SurvivalObservation(3, COMPLETED_STATUS) for _ in range(3)]
    base.append(SurvivalObservation(1, "exited"))
    with_censored = kaplan_meier_reach_curve(
        [*base, SurvivalObservation(3, "paused")], max_step=3
    )
    without = kaplan_meier_reach_curve(base, max_step=3)
    # Step 1 has one extra at-risk item and the same single exit -> 4/5 vs 3/4.
    assert with_censored[2] == Decimal("0.800000")
    assert without[2] == Decimal("0.750000")


def test_informative_count_rules():
    observations = [
        SurvivalObservation(0, "active"),  # never started: not informative
        SurvivalObservation(1, "active"),  # censored at first step: not informative
        SurvivalObservation(1, "paused"),  # censored at first step: not informative
        SurvivalObservation(2, "active"),  # passed step 1: informative
        SurvivalObservation(1, "exited"),  # observed exit: informative
        SurvivalObservation(4, "completed"),  # completed: informative
    ]
    assert informative_observation_count(observations) == 3


def test_low_history_returns_flagged_upper_bound_not_a_curve():
    thin = [SurvivalObservation(3, COMPLETED_STATUS) for _ in range(MIN_HISTORY - 1)]
    estimate = estimate_survival(thin, max_step=3)
    assert estimate.curve == {}
    assert estimate.source == "insufficient_history"
    assert estimate.is_upper_bound is True
    assert estimate.informative_observations == MIN_HISTORY - 1


def test_exactly_min_history_is_enough():
    cohort = [SurvivalObservation(3, COMPLETED_STATUS) for _ in range(MIN_HISTORY)]
    estimate = estimate_survival(cohort, max_step=3)
    assert estimate.source == "history"
    assert estimate.is_upper_bound is False
    assert estimate.curve[3] == Decimal("1.000000")


def test_no_steps_workflow():
    estimate = estimate_survival([SurvivalObservation(1, "exited")], max_step=0)
    assert estimate.source == "no_steps"
    assert estimate.max_step == 0
    assert estimate.curve == {}


def test_upper_bound_curve_is_all_ones():
    assert upper_bound_curve(3) == {
        1: Decimal("1"),
        2: Decimal("1"),
        3: Decimal("1"),
    }


def test_status_normalization_and_sets():
    assert normalize_status("  Completed ") == "completed"
    assert "active" in CENSORED_STATUSES
    assert "paused" in CENSORED_STATUSES
    assert {"cancelled", "exited", "failed"} == set(EXIT_STATUSES)


def test_tuple_observations_accepted():
    curve = kaplan_meier_reach_curve([(3, "completed")] * 10, max_step=3)
    assert curve[3] == Decimal("1.000000")
