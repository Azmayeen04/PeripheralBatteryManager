"""Conservative, quantization-aware battery rate estimates.

Battery levels are integer state-of-charge reports, not direct energy readings.
The estimator therefore prefers repeatable trends, uses robust regression, and
returns an explicit confidence rather than manufacturing precision. It is
intentionally stdlib-only and runs only when a history/detail view is refreshed.
"""
from __future__ import annotations

import math
from functools import reduce
from math import gcd
from statistics import median
from typing import Sequence


MIN_SAMPLES = 5
MIN_SPAN_MINUTES = 30.0
MIN_SUSTAINED_CHANGE = 3.0
MAX_OBSERVATION_GAP_SECONDS = 900.0
WINDOWS_HOURS = (2.0, 6.0, 12.0, 24.0)
RECENCY_HALF_LIFE_HOURS = 3.0


def _value(item, name: str, default=None):
    value = getattr(item, name, default)
    return getattr(value, "value", value)


def _robust_weighted_line(points: Sequence[tuple[float, float, float]]) -> tuple[float, float, float]:
    """Return slope (% points/hour), weighted R², and residual MAD.

    Base weights use exponential recency decay (three-hour half-life). Huber
    reweighting limits the influence of isolated gauge jumps without flattening
    normal integer-percent plateaus.
    Each point is ``(elapsed_hours, battery_percent, age_hours)``.
    """
    if len(points) < 2:
        raise ValueError("At least two points are required")
    base_weights = [
        math.exp(-math.log(2.0) * max(0.0, age) / RECENCY_HALF_LIFE_HOURS)
        for _x, _y, age in points
    ]
    weights = list(base_weights)

    def fit(current_weights):
        total = sum(current_weights)
        if total <= 0:
            raise ValueError("Regression weights have no positive total")
        mean_x = sum(w * point[0] for w, point in zip(current_weights, points)) / total
        mean_y = sum(w * point[1] for w, point in zip(current_weights, points)) / total
        variance_x = sum(w * (point[0] - mean_x) ** 2 for w, point in zip(current_weights, points))
        if variance_x <= 1e-12:
            raise ValueError("Regression timestamps do not span time")
        covariance = sum(
            w * (point[0] - mean_x) * (point[1] - mean_y)
            for w, point in zip(current_weights, points)
        )
        slope = covariance / variance_x
        intercept = mean_y - slope * mean_x
        residuals = [y - (intercept + slope * x) for x, y, _age in points]
        return slope, residuals, mean_y

    for _ in range(8):
        _slope, residuals, _mean_y = fit(weights)
        centre = median(residuals)
        mad = median(abs(residual - centre) for residual in residuals)
        sigma = max(0.5, 1.4826 * mad)
        cutoff = 1.345 * sigma
        robust = []
        for residual in residuals:
            distance = abs(residual - centre)
            robust.append(1.0 if distance <= cutoff else cutoff / max(distance, 1e-12))
        updated = [base * factor for base, factor in zip(base_weights, robust)]
        if max(abs(a - b) for a, b in zip(updated, weights)) < 1e-6:
            weights = updated
            break
        weights = updated

    slope, residuals, mean_y = fit(weights)
    centre = median(residuals)
    residual_mad = median(abs(residual - centre) for residual in residuals)
    sse = sum(w * residual * residual for w, residual in zip(weights, residuals))
    sst = sum(w * (point[1] - mean_y) ** 2 for w, point in zip(weights, points))
    r_squared = 1.0 - sse / sst if sst > 1e-12 else 0.0
    return slope, max(-1.0, min(1.0, r_squared)), residual_mad


def _observed_resolution(samples: Sequence) -> int:
    """Estimate the observed reporting step, without claiming native precision.

    Two or more non-zero transitions are required before reporting a coarser
    step. A single large jump may simply mean several polling intervals elapsed.
    The GCD also handles missed intermediate reports (5, 10, 15 -> step 5).
    """
    deltas = []
    for left, right in zip(samples, samples[1:]):
        delta = abs(int(right.level) - int(left.level))
        if 0 < delta <= 100:
            deltas.append(delta)
    if len(deltas) < 2:
        return 1
    step = reduce(gcd, deltas)
    return max(1, min(25, int(step))) if step >= 2 else 1


def _smoothed_change(samples: Sequence, direction: str) -> float:
    values = [float(sample.level) for sample in samples]
    edge = min(3, max(1, len(values) // 2))
    start = median(values[:edge])
    end = median(values[-edge:])
    return (start - end) if direction == "discharge" else (end - start)


def _directional_steps(samples: Sequence, direction: str) -> tuple[int, int]:
    good = bad = 0
    for left, right in zip(samples, samples[1:]):
        delta = int(right.level) - int(left.level)
        if delta == 0:
            continue
        if (direction == "discharge" and delta < 0) or (direction == "charge" and delta > 0):
            good += 1
        else:
            bad += 1
    return good, bad


def estimate_battery_rate(
    samples: Sequence, direction: str = "discharge", *, resolution_samples: Sequence | None = None,
) -> dict:
    """Estimate a direction-specific rate only after a sustained real trend.

    Battery percentages are quantized gauges, not energy counters. A candidate
    therefore needs a minimum time span, several actual observations and at
    least two observed transitions for coarse gauges (three for 1-point gauges).
    A previously learned reporting step can improve quantization handling, but
    it can never turn one new transition into an ETA.

    All eligible rolling windows are evaluated. A recent window is preferred
    only when it is itself credible; longer-window disagreement downgrades or
    suppresses the forecast rather than silently trusting the shortest window.
    """
    if direction not in {"discharge", "charge"}:
        raise ValueError("direction must be 'discharge' or 'charge'")

    ordered = sorted(samples, key=lambda item: item.observed_at)
    # A single rate must never combine different endpoint gauges.
    latest_endpoint = getattr(ordered[-1], "endpoint_id", None) if ordered else None
    if latest_endpoint is not None:
        ordered = [item for item in ordered if getattr(item, "endpoint_id", None) == latest_endpoint]

    valid = []
    seen = set()
    for sample in ordered:
        level = getattr(sample, "level", None)
        quality = str(_value(sample, "quality", "unknown")).casefold()
        if level is None or quality == "estimated":
            continue
        try:
            percent = int(level)
        except (TypeError, ValueError, OverflowError):
            continue
        if not 0 <= percent <= 100:
            continue
        timestamp = sample.observed_at
        key = (timestamp, getattr(sample, "endpoint_id", None), percent)
        if key in seen:
            continue
        seen.add(key)
        valid.append(sample)

    # Never fit a rate across a disconnect, suspend, stale-data gap or missed
    # observation window. History views already split sessions, but this guard
    # also protects direct callers and learned-profile checks.
    if valid:
        trailing_segment = [valid[0]]
        for sample in valid[1:]:
            gap_seconds = (sample.observed_at - trailing_segment[-1].observed_at).total_seconds()
            if gap_seconds > MAX_OBSERVATION_GAP_SECONDS:
                trailing_segment = []
            trailing_segment.append(sample)
        valid = trailing_segment

    empty = {
        "rate_per_hour": None,
        "direction": direction,
        "sample_count": len(valid),
        "span_minutes": 0.0,
        "net_change": 0.0,
        "resolution_step": 1,
        "r_squared": None,
        "residual_mad": None,
        "window_hours": None,
        "window_stability_ratio": None,
        "confidence": "insufficient data",
        "current_level": int(valid[-1].level) if valid else None,
    }
    if len(valid) < MIN_SAMPLES:
        if len(valid) >= 2:
            empty["span_minutes"] = (valid[-1].observed_at - valid[0].observed_at).total_seconds() / 60.0
            empty["net_change"] = _smoothed_change(valid, direction)
            empty["resolution_step"] = _observed_resolution(valid)
        return empty

    latest = valid[-1].observed_at
    resolution_source = valid
    if resolution_samples is not None:
        resolution_source = []
        for sample in sorted(resolution_samples, key=lambda item: item.observed_at):
            if latest_endpoint is not None and getattr(sample, "endpoint_id", None) != latest_endpoint:
                continue
            level = getattr(sample, "level", None)
            quality = str(_value(sample, "quality", "unknown")).casefold()
            if level is not None and quality != "estimated":
                resolution_source.append(sample)
    known_resolution = _observed_resolution(resolution_source)

    candidates = []
    for window_hours in WINDOWS_HOURS:
        cutoff = latest.timestamp() - window_hours * 3600.0
        candidate = [sample for sample in valid if sample.observed_at.timestamp() >= cutoff]
        if len(candidate) < MIN_SAMPLES:
            continue
        span = (candidate[-1].observed_at - candidate[0].observed_at).total_seconds() / 60.0
        if span < MIN_SPAN_MINUTES:
            continue

        local_resolution = _observed_resolution(candidate)
        resolution = max(local_resolution, known_resolution if known_resolution >= 2 else 1)
        good_steps, bad_steps = _directional_steps(candidate, direction)
        required_steps = 2 if resolution >= 2 else 3
        change = _smoothed_change(candidate, direction)
        minimum_change = max(MIN_SUSTAINED_CHANGE, float(resolution * 2))
        if good_steps < required_steps or bad_steps or change < minimum_change:
            continue

        origin = candidate[0].observed_at
        points = [
            (
                (sample.observed_at - origin).total_seconds() / 3600.0,
                float(sample.level),
                (latest - sample.observed_at).total_seconds() / 3600.0,
            )
            for sample in candidate
        ]
        try:
            slope, r_squared, residual_mad = _robust_weighted_line(points)
        except (ValueError, ZeroDivisionError, OverflowError):
            continue
        rate = -slope if direction == "discharge" else slope
        residual_limit = max(2.0, resolution * 0.5)
        if (
            not math.isfinite(rate) or rate < 0.02 or rate > 100.0
            or r_squared < 0.10 or residual_mad > residual_limit
        ):
            continue

        confidence = "early estimate"
        if (
            len(candidate) >= 20 and span >= 240
            and change >= max(8, resolution * 2)
            and r_squared >= 0.65
            and residual_mad <= max(1.5, resolution * 0.25)
        ):
            confidence = "stronger trend"
        elif (
            len(candidate) >= 8 and span >= 60
            and change >= max(4, resolution * 2)
            and r_squared >= 0.25
            and residual_mad <= residual_limit
        ):
            confidence = "moderate trend"
        candidates.append({
            "rate": rate, "candidate": candidate, "window_hours": window_hours,
            "span": span, "change": change, "resolution": resolution,
            "r_squared": r_squared, "residual_mad": residual_mad,
            "confidence": confidence,
        })

    if not candidates:
        return {
            **empty,
            "span_minutes": (valid[-1].observed_at - valid[0].observed_at).total_seconds() / 60.0,
            "net_change": _smoothed_change(valid, direction),
            "resolution_step": max(_observed_resolution(valid), known_resolution),
            "current_level": int(valid[-1].level),
        }

    # Prefer the shortest *credible* candidate. A longer stable window is better
    # than a very short early trend, but a credible recent trend remains useful.
    credible = [item for item in candidates if item["confidence"] in {"moderate trend", "stronger trend"}]
    selected = min(credible or candidates, key=lambda item: item["window_hours"])

    # Compare with longer windows when they independently pass the same evidence
    # checks. A large speed change means the current rate is not a dependable
    # projection to empty/full; suppress the forecast instead of inventing one.
    longer = [item for item in candidates if item["window_hours"] > selected["window_hours"]]
    stability_ratio = None
    if longer:
        comparison = min(longer, key=lambda item: item["window_hours"])
        low = min(selected["rate"], comparison["rate"])
        high = max(selected["rate"], comparison["rate"])
        stability_ratio = high / max(low, 1e-9)
        if stability_ratio > 2.0:
            return {
                **empty,
                "sample_count": len(selected["candidate"]),
                "span_minutes": selected["span"],
                "net_change": selected["change"],
                "resolution_step": selected["resolution"],
                "r_squared": selected["r_squared"],
                "residual_mad": selected["residual_mad"],
                "window_hours": selected["window_hours"],
                "window_stability_ratio": stability_ratio,
                "confidence": "unstable trend",
                "current_level": int(selected["candidate"][-1].level),
            }
        if stability_ratio > 1.5 and selected["confidence"] == "stronger trend":
            selected["confidence"] = "moderate trend"
        elif stability_ratio > 1.5:
            selected["confidence"] = "early estimate"

    return {
        "rate_per_hour": selected["rate"],
        "direction": direction,
        "sample_count": len(selected["candidate"]),
        "span_minutes": selected["span"],
        "net_change": selected["change"],
        "resolution_step": selected["resolution"],
        "r_squared": selected["r_squared"],
        "residual_mad": selected["residual_mad"],
        "window_hours": selected["window_hours"],
        "window_stability_ratio": stability_ratio,
        "confidence": selected["confidence"],
        "current_level": int(selected["candidate"][-1].level),
    }


def estimate_discharge_rate(samples: Sequence) -> dict:
    """Backward-compatible discharge-only wrapper used by earlier callers."""
    result = estimate_battery_rate(samples, "discharge")
    return {
        **result,
        "drain_per_hour": result["rate_per_hour"],
        "net_drop": result["net_change"],
    }
