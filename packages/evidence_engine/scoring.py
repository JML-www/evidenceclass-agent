"""Pure sourced-rubric scoring rules."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def normalize_weights(weights: Mapping[str, float]) -> dict[str, float]:
    """Normalize non-negative weights; an all-zero mapping has no scoring meaning."""
    clean: dict[str, float] = {}
    for key, value in weights.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise ValueError("weights must contain non-negative numbers")
        clean[str(key)] = float(value)
    total = sum(clean.values())
    if total <= 0:
        return {}
    return {key: value / total for key, value in clean.items()}


def weighted_score(
    metrics: Mapping[str, float | None], weights: Mapping[str, float]
) -> float | None:
    """Calculate a 0..100 score only when every positively weighted metric is known."""
    normalized = normalize_weights(weights)
    if not normalized or any(
        metrics.get(key) is None and weight > 0 for key, weight in normalized.items()
    ):
        return None
    score = sum(float(metrics[key]) * weight for key, weight in normalized.items())
    return round(max(0.0, min(100.0, score)), 1)


#: The only keys a target rule may carry.  ``packages/contracts/rubric.py`` spells them
#: ``minimum`` / ``maximum``; reading ``min`` / ``max`` here silently disabled every range
#: check, so an unknown key now raises instead of yielding an empty missed list.
_TARGET_KEYS = ("minimum", "maximum")


def missed_targets(metrics: Mapping[str, float | None], targets: Mapping[str, Any]) -> list[str]:
    """Return target keys whose observed values fall outside an explicit range."""
    missed = []
    for metric, rule in targets.items():
        if not isinstance(rule, Mapping):
            raise ValueError(f"target rule for {metric} must be a mapping")
        unknown = set(rule) - set(_TARGET_KEYS)
        if unknown:
            raise ValueError(
                f"target rule for {metric} has unsupported keys {sorted(unknown)}; "
                f"allowed keys are {list(_TARGET_KEYS)}"
            )
        value = metrics.get(metric)
        # An unknown metric cannot be compared, so it is neither met nor missed.  Treating
        # it as a miss would invent a judgement from missing evidence.
        if value is None:
            continue
        minimum = rule.get("minimum")
        maximum = rule.get("maximum")
        below_minimum = minimum is not None and value < float(minimum)
        above_maximum = maximum is not None and value > float(maximum)
        if below_minimum or above_maximum:
            missed.append(metric)
    return missed
