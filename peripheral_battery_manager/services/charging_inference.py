"""Conservative, shared charging inference from recorded battery trends.

Source-reported charging states remain untouched. The pure trend helper is used
by both live device status and history summaries, so those surfaces cannot
disagree about the same sequence of readings.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Sequence

from ..models import BatteryObservation, ChargingState, ConnectionState


def _state_value(value) -> str:
    return str(getattr(value, "value", value)).casefold()


def rising_battery_trend(
    samples: Sequence,
    current=None,
    *,
    now: datetime | None = None,
    lookback_minutes: int = 30,
    maximum_gap_seconds: float = 900.0,
    minimum_net_rise: int = 2,
    minimum_increases: int = 2,
) -> bool:
    """Return whether the latest same-endpoint readings show sustained charging.

    Requires at least three distinct observations over two minutes, two rising
    transitions, no intervening fall, a >=2-point net rise, and no large gap.
    A reported DISCHARGING/NOT_CHARGING state may be stale and is deliberately
    allowed to be superseded by this stronger measured trend. Explicit CHARGING
    and FULL states are handled by their caller and are not called inferred.

    When ``now`` is omitted, the newest sample time is used. This also lets the
    History page assess an older offline session without confusing it with the
    wall-clock present.
    """
    if not samples and current is None:
        return False
    if current is None:
        current = max(samples, key=lambda item: getattr(item, "observed_at", datetime.min))
    level = getattr(current, "level", None)
    stamp = getattr(current, "observed_at", None)
    if level is None or stamp is None:
        return False
    if _state_value(getattr(current, "charging_state", "unknown")) in ("charging", "full"):
        return False

    reference = now or stamp
    if reference.tzinfo is None or reference.utcoffset() is None:
        reference = reference.replace(tzinfo=timezone.utc)
    cutoff = reference - timedelta(minutes=max(1, int(lookback_minutes)))
    if stamp < cutoff or stamp > reference + timedelta(minutes=1):
        return False

    endpoint_id = getattr(current, "endpoint_id", None)
    points = {}
    for sample in samples:
        sample_level = getattr(sample, "level", None)
        sample_at = getattr(sample, "observed_at", None)
        sample_endpoint = getattr(sample, "endpoint_id", None)
        if sample_level is None or sample_at is None:
            continue
        if endpoint_id is not None and sample_endpoint != endpoint_id:
            continue
        if sample_at >= cutoff and sample_at <= reference + timedelta(minutes=1):
            points[sample_at] = int(sample_level)
    points[stamp] = int(level)
    recent = sorted(points.items())[-5:]
    if len(recent) < 3:
        return False

    # Start at the newest reading and walk backward only through the current
    # monotonic rising run. A preceding discharge step is the likely charge-start
    # boundary, not evidence against the new charging session.
    rising_run = [recent[-1]]
    for previous, current_point in zip(reversed(recent[:-1]), reversed(recent[1:])):
        gap = (current_point[0] - previous[0]).total_seconds()
        if gap <= 0 or gap > max(120.0, float(maximum_gap_seconds)):
            break
        if previous[1] > current_point[1]:
            break
        rising_run.insert(0, previous)
    if len(rising_run) < 3:
        return False

    levels = [value for _when, value in rising_run]
    times = [when for when, _value in rising_run]
    span = (times[-1] - times[0]).total_seconds()
    if span < 120 or levels[-1] - levels[0] < max(1, int(minimum_net_rise)):
        return False
    steps = [right - left for left, right in zip(levels, levels[1:])]
    increases = sum(step > 0 for step in steps)
    return increases >= max(1, int(minimum_increases))


def rising_battery_indicates_charging(
    samples: Sequence,
    current: BatteryObservation | None,
    connection_state: ConnectionState,
    *,
    now: datetime | None = None,
    lookback_minutes: int = 30,
    maximum_gap_minutes: int = 15,
    minimum_net_rise: int = 2,
    minimum_increases: int = 2,
) -> bool:
    """Infer charging for a live connected device from its latest readings."""
    if connection_state != ConnectionState.CONNECTED or current is None or current.level is None:
        return False
    if current.charging_state in (ChargingState.FULL, ChargingState.CHARGING):
        return False
    reference = now or datetime.now(timezone.utc)
    if reference.tzinfo is None or reference.utcoffset() is None:
        reference = reference.replace(tzinfo=timezone.utc)
    if current.observed_at < reference - timedelta(minutes=max(1, lookback_minutes)):
        return False
    if current.observed_at > reference + timedelta(minutes=1):
        return False
    return rising_battery_trend(
        samples, current, now=reference, lookback_minutes=lookback_minutes,
        maximum_gap_seconds=max(120.0, float(maximum_gap_minutes) * 60.0),
        minimum_net_rise=minimum_net_rise, minimum_increases=minimum_increases,
    )
