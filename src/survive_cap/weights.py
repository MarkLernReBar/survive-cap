"""Channel effort weights: what one workflow step costs in capacity.

A workflow step is not free just because it is on a calendar. Each step consumes
a fixed slice of a worker's day, and the slices differ by channel: a live call
costs far more than an automated message that nobody has to place. ``effort`` is
an abstract, dimensionless unit that makes a mixed sequence of steps addable.
The absolute scale does not matter; what matters is that one number is
comparable to the daily budget the planner set.

The defaults below are a starting point, not a rule. Callers pass a ``rates``
mapping anywhere a projection is built, so a workspace can reprice any channel
without touching this module or the arithmetic downstream.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal

DEFAULT_DAILY_EFFORT_BUDGET = Decimal("10.00")
DEFAULT_HORIZON_DAYS = 30
ZERO = Decimal("0.00")

# Effort per step *type*, used when a caller reasons in step types rather than
# channels.
STEP_TYPE_EFFORT: dict[str, Decimal] = {
    "call": Decimal("1.00"),
    "social_connect": Decimal("0.50"),
    "social_message": Decimal("0.50"),
    "sms": Decimal("0.30"),
    "task": Decimal("0.50"),
    "auto_message": Decimal("0.00"),
    "manual_message": Decimal("0.30"),
}

# Effort per *channel*, the canonical form the projection schedules against.
CHANNEL_EFFORT: dict[str, Decimal] = {
    "call": Decimal("1.00"),
    "social": Decimal("0.50"),
    "sms": Decimal("0.30"),
    "task": Decimal("0.50"),
    "manual_message": Decimal("0.30"),
    "auto_message": Decimal("0.00"),
    "other": Decimal("0.25"),
}

STEP_TYPE_CHANNEL: dict[str, str] = {
    "call": "call",
    "social_connect": "social",
    "social_message": "social",
    "sms": "sms",
    "task": "task",
    "manual_message": "manual_message",
    "auto_message": "auto_message",
}


def normalize_channel(channel: object) -> str:
    """Fold a raw channel label to the canonical lowercase form."""

    return str(channel or "").strip().lower()


def channel_rates(overrides: Mapping[str, object] | None = None) -> dict[str, Decimal]:
    """Return the effective per-channel effort, with ``overrides`` applied.

    Unknown channels in ``overrides`` are added rather than dropped, and every
    known channel keeps its default unless overridden. The result is a plain
    ``dict`` so it can be cached or serialized by the caller.
    """

    rates = dict(CHANNEL_EFFORT)
    for channel, value in (overrides or {}).items():
        rates[normalize_channel(channel)] = Decimal(str(value))
    return rates


def effort_for_channel(
    channel: object,
    rates: Mapping[str, Decimal] | None = None,
) -> Decimal:
    """Effort for one channel, falling back to ``other`` for unknown labels."""

    normalized = normalize_channel(channel)
    resolved = rates if rates is not None else CHANNEL_EFFORT
    return Decimal(resolved.get(normalized, CHANNEL_EFFORT["other"]))


def effort_for_step_type(
    step_type: object,
    rates: Mapping[str, Decimal] | None = None,
) -> Decimal:
    """Effort for a step type, routed through its channel when one is known."""

    normalized = str(step_type or "").strip().lower()
    channel = STEP_TYPE_CHANNEL.get(normalized)
    if channel is None:
        return Decimal(STEP_TYPE_EFFORT.get(normalized, ZERO))
    return effort_for_channel(channel, rates=rates)


__all__ = [
    "CHANNEL_EFFORT",
    "DEFAULT_DAILY_EFFORT_BUDGET",
    "DEFAULT_HORIZON_DAYS",
    "STEP_TYPE_CHANNEL",
    "STEP_TYPE_EFFORT",
    "channel_rates",
    "effort_for_channel",
    "effort_for_step_type",
    "normalize_channel",
]
