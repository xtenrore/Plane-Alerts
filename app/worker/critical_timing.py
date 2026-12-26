"""Critical live-alert timing guards."""
from __future__ import annotations

import logging
import time
from dataclasses import replace
from typing import Any, Iterable

from app.intelligence import trajectory as trajectory_mod
from app.intelligence.prediction_v46 import freshness_limit_s

logger = logging.getLogger(__name__)
_MISSING_SPEED_FRESHNESS_S = 12.0
_INSTALLED = False
_ORIGINAL_PREDICT_TRAJECTORY = trajectory_mod.predict_trajectory


def _latest_sample(samples: Iterable[Any]) -> Any | None:
    values = list(samples)
    if not values:
        return None
    return max(values, key=lambda item: float(getattr(item, "timestamp", 0.0) or 0.0))


def _effective_latest_age(samples: Iterable[Any], *, now: float | None = None) -> float | None:
    latest = _latest_sample(samples)
    if latest is None:
        return None
    now = time.time() if now is None else float(now)
    try:
        timestamp = float(getattr(latest, "timestamp", now) or now)
        provider_age = float(getattr(latest, "position_age_s", 0.0) or 0.0)
    except (TypeError, ValueError):
        return None
    return max(0.0, provider_age, now - timestamp)


def _live_freshness_limit(samples: Iterable[Any]) -> float:
    """Return the final defensive freshness limit for the latest observation.

    Uses latest valid speed, falling back to recent valid contiguous sample speeds
    when a single ADS-B message drops velocity, and keeping the conservative 12s
    cutoff when no valid speed evidence exists at all.
    """
    ordered = sorted(list(samples), key=lambda item: float(getattr(item, "timestamp", 0.0) or 0.0))
    if not ordered:
        return _MISSING_SPEED_FRESHNESS_S
    for candidate in reversed(ordered[-5:]):
        try:
            raw_speed = getattr(candidate, "speed_kts", None)
            if raw_speed is None:
                continue
            speed = float(raw_speed)
            if 0.0 <= speed <= 1400.0:
                return float(freshness_limit_s(speed))
        except (TypeError, ValueError):
            continue
    return _MISSING_SPEED_FRESHNESS_S


def _harden_prediction_freshness(prediction: Any, samples: Iterable[Any], *, now: float | None = None):
    sample_list = list(samples)
    age = _effective_latest_age(sample_list, now=now)
    limit = _live_freshness_limit(sample_list)
    if age is None or age <= limit:
        return prediction
    changes: dict[str, Any] = {
        "state": "Prediction uncertain",
        "confidence": "Uncertain",
        "confidence_score": min(0.25, float(getattr(prediction, "confidence_score", 0.0) or 0.0)),
        "enters_alert_radius": False,
        "stale": True,
        "reason": f"ADS-B position age {age:.1f}s exceeds the {limit:.1f}s speed-dependent live-alert freshness limit",
    }
    for opt_field, opt_val in (
        ("time_to_cpa_s", None),
        ("radius_entry_s", None),
        ("already_passed", False),
        ("turning_away", False),
        ("path", []),
    ):
        if hasattr(prediction, opt_field):
            changes[opt_field] = opt_val
    return replace(prediction, **changes)


def _critical_predict_trajectory(samples, user_lat, user_lon, alert_radius_km, **kwargs):
    sample_list = list(samples)
    call_kwargs = dict(kwargs)
    try:
        prediction = _ORIGINAL_PREDICT_TRAJECTORY(sample_list, user_lat, user_lon, alert_radius_km, **call_kwargs)
    except TypeError as exc:
        # v5.1 added altitude_relevance to the base trajectory API, while the
        # installed v4.6 confidence wrapper can still expose the older keyword
        # surface. Keep the live predictor running with its safe default rather
        # than dropping every aircraft from CPA processing. Do not swallow any
        # unrelated TypeError: those remain visible as real predictor failures.
        if "altitude_relevance" not in call_kwargs or "unexpected keyword argument 'altitude_relevance'" not in str(exc):
            raise
        call_kwargs.pop("altitude_relevance")
        prediction = _ORIGINAL_PREDICT_TRAJECTORY(sample_list, user_lat, user_lon, alert_radius_km, **call_kwargs)
    return _harden_prediction_freshness(prediction, sample_list, now=kwargs.get("now"))


def install_critical_timing_guards() -> None:
    global _INSTALLED
    if _INSTALLED:
        return
    trajectory_mod.predict_trajectory = _critical_predict_trajectory
    _INSTALLED = True
    logger.info(
        "Critical alert timing guards enabled: speed_dependent_live_freshness=true missing_speed_fallback=%.0fs",
        _MISSING_SPEED_FRESHNESS_S,
    )
