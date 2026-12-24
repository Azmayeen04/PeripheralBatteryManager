"""Conservative insights inferred from already-recorded system battery history.

These helpers are pure and deliberately add no polling or persistence of their
own. They are called by the existing background History loader.
"""
from __future__ import annotations

from statistics import median


def infer_system_charge_target(samples, configured_target: int | None = None) -> dict:
    """Infer a laptop charge ceiling from repeated AC charging plateaus.

    A non-100% cap is accepted only when at least three separate charging
    sessions end at a tightly clustered plateau, each preceded by meaningful
    charging. Otherwise the safe target is 100%. A configured target always
    takes precedence.
    """
    if configured_target is not None:
        if isinstance(configured_target, bool) or not isinstance(configured_target, int) or not 50 <= configured_target <= 100:
            raise ValueError("configured_target must be between 50 and 100")
        return {
            "target_percent": configured_target,
            "source": "configured",
            "confidence": "high",
            "evidence_sessions": 0,
            "candidate_targets": (),
        }

    rows = sorted(tuple(samples or ()), key=lambda item: item.observed_at)
    candidates: list[int] = []
    active_start = None
    previous = None
    for index, sample in enumerate(rows):
        state = str(getattr(sample, "charging_state", "unknown")).casefold()
        ac = int(getattr(sample, "ac_line_status", -1))
        level = int(sample.level)
        if ac != 1:
            active_start = None
            previous = sample
            continue
        if state == "charging":
            if active_start is None:
                active_start = sample
            previous = sample
            continue
        if active_start is not None and state in ("not_charging", "full"):
            elapsed = (sample.observed_at - active_start.observed_at).total_seconds()
            gain = level - int(active_start.level)
            # A stop below 60% or at 100% is not evidence of a configured
            # charge cap. The latter is the ordinary full-charge endpoint.
            if elapsed >= 600 and gain >= 3 and 60 <= level <= 98 and state == "not_charging":
                plateau = [sample]
                prior_at = sample.observed_at
                prior_level = level
                for later in rows[index + 1:]:
                    later_state = str(getattr(later, "charging_state", "unknown")).casefold()
                    later_ac = int(getattr(later, "ac_line_status", -1))
                    gap = (later.observed_at - prior_at).total_seconds()
                    if gap <= 0 or gap > 2700 or later_ac != 1 or later_state not in ("not_charging", "full"):
                        break
                    if abs(int(later.level) - prior_level) > 1:
                        break
                    plateau.append(later)
                    prior_at = later.observed_at
                    prior_level = int(later.level)
                span = (plateau[-1].observed_at - plateau[0].observed_at).total_seconds()
                values = [int(item.level) for item in plateau]
                if len(plateau) >= 3 and span >= 600 and max(values) - min(values) <= 1:
                    candidates.append(int(round(median(values))))
            active_start = None
        previous = sample

    if len(candidates) < 3 or max(candidates, default=100) - min(candidates, default=100) > 3:
        return {
            "target_percent": 100,
            "source": "default",
            "confidence": "insufficient evidence",
            "evidence_sessions": len(candidates),
            "candidate_targets": tuple(candidates),
        }

    target = int(round(median(candidates)))
    # Avoid learning a ceiling effectively equal to full charge.
    if target >= 99:
        target = 100
    return {
        "target_percent": target,
        "source": "history",
        "confidence": "high",
        "evidence_sessions": len(candidates),
        "candidate_targets": tuple(candidates),
    }
