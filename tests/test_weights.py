"""Channel effort weights."""

from __future__ import annotations

from decimal import Decimal

from survive_cap.weights import (
    CHANNEL_EFFORT,
    channel_rates,
    effort_for_channel,
    effort_for_step_type,
    normalize_channel,
)


def test_known_and_unknown_channels():
    assert effort_for_channel("call") == Decimal("1.00")
    assert effort_for_channel("  CALL  ") == Decimal("1.00")
    assert effort_for_channel("carrier-pigeon") == CHANNEL_EFFORT["other"]


def test_step_types_route_through_their_channel():
    assert effort_for_step_type("call") == Decimal("1.00")
    assert effort_for_step_type("social_message") == Decimal("0.50")
    assert effort_for_step_type("auto_message") == Decimal("0.00")
    assert effort_for_step_type("unknown") == Decimal("0.00")


def test_overrides_apply_without_mutating_defaults():
    rates = channel_rates({"call": "2.5", "brand_new": "0.4"})
    assert effort_for_channel("call", rates) == Decimal("2.5")
    assert effort_for_channel("brand_new", rates) == Decimal("0.4")
    assert CHANNEL_EFFORT["call"] == Decimal("1.00")
    assert normalize_channel(" Call ") == "call"
