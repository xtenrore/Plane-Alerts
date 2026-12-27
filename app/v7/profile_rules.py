"""Shape checks for the free-form ``rules`` object of an alert profile.

``validate_profile_rules`` guards the API and refuses a wrong shape. ``coerce_profile_rules``
guards the alert worker: whatever is stored, it returns something the worker can evaluate.
"""
from __future__ import annotations

import math
import re
from typing import Any

POOR_CONDITION_MODES = frozenset({"suppress", "alert_with_warning"})
_LIST_KEYS = ("aircraft_types", "airlines", "categories", "registration_prefixes", "callsign_prefixes")
_NUMBER_KEYS = (
    "min_age_years", "max_age_years", "min_altitude_ft", "max_altitude_ft", "min_speed_kt", "max_speed_kt",
)
_FLAG_KEYS = ("military_only", "gov_only")
_TEXT_KEYS = ("action", "label", "callsign_regex")
_MAX_ITEMS = 100
_MAX_TEXT = 200


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _text_list(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [str(v).strip()[:_MAX_TEXT] for v in value if isinstance(v, (str, int)) and str(v).strip()][:_MAX_ITEMS]


def _predicate(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    for key in _LIST_KEYS:
        if values := _text_list(raw.get(key)):
            out[key] = values
    for key in _NUMBER_KEYS:
        if (number := _finite(raw.get(key))) is not None:
            out[key] = number
    for key in _FLAG_KEYS:
        if raw.get(key) is True:
            out[key] = True
    pattern = str(raw.get("callsign_regex") or "").strip()[:_MAX_TEXT]
    if pattern:
        try:
            re.compile(pattern)
            out["callsign_regex"] = pattern
        except re.error:
            pass
    if not out:
        # Nothing left to match on. An empty condition would match every aircraft.
        return None
    if label := str(raw.get("label") or "").strip()[:_MAX_TEXT]:
        out["label"] = label
    out["action"] = "require" if str(raw.get("action") or "").strip().lower() == "require" else "exclude"
    return out


def coerce_profile_rules(raw: Any) -> dict[str, Any]:
    """Return rules the worker can always evaluate; parts with a wrong shape are dropped."""
    source = raw if isinstance(raw, dict) else {}
    by_type = source.get("excluded_airlines_by_type")
    predicates = source.get("custom_predicates")
    mode = str(source.get("poor_conditions_mode") or "").strip().lower()
    cloud = _finite(source.get("poor_cloud_threshold_pct"))
    out = {
        **{k: v for k, v in source.items() if k in {"is_custom_profile", "custom_summary"}},
        "excluded_airlines": _text_list(source.get("excluded_airlines")),
        "excluded_airlines_by_type": {
            str(k).strip().upper()[:8]: values
            for k, v in (by_type.items() if isinstance(by_type, dict) else ())
            if str(k).strip() and (values := _text_list(v))
        },
        "custom_predicates": [
            p for p in map(_predicate, (predicates if isinstance(predicates, list) else [])[:_MAX_ITEMS]) if p
        ],
        "poor_conditions_mode": mode if mode in POOR_CONDITION_MODES else "alert_with_warning",
    }
    if source.get("use_receiver") is False:
        out["use_receiver"] = False
    if cloud is not None:
        out["poor_cloud_threshold_pct"] = max(0.0, min(100.0, cloud))
    return out


def validate_profile_rules(raw: Any) -> dict[str, Any]:
    """Refuse a malformed rules object with a message a person can act on."""
    if not isinstance(raw, dict):
        raise ValueError("rules must be an object.")

    def text_list(value: Any, name: str) -> None:
        if value is not None and not (isinstance(value, list) and all(isinstance(v, str) for v in value)):
            raise ValueError(f"{name} must be a list of text values.")
        if value and len(value) > _MAX_ITEMS:
            raise ValueError(f"{name} can hold at most {_MAX_ITEMS} values.")

    text_list(raw.get("excluded_airlines"), "excluded_airlines")
    by_type = raw.get("excluded_airlines_by_type")
    if by_type is not None:
        if not isinstance(by_type, dict):
            raise ValueError("excluded_airlines_by_type must be an object.")
        for key, value in by_type.items():
            text_list(value, f"excluded_airlines_by_type.{str(key)[:16]}")
    mode = raw.get("poor_conditions_mode")
    if mode not in (None, "") and not (isinstance(mode, str) and mode in POOR_CONDITION_MODES):
        raise ValueError("poor_conditions_mode must be suppress or alert_with_warning.")
    if not isinstance(raw.get("use_receiver", True), bool):
        raise ValueError("use_receiver must be true or false.")
    cloud = raw.get("poor_cloud_threshold_pct")
    if cloud is not None and (_finite(cloud) is None or not 0 <= float(cloud) <= 100):
        raise ValueError("poor_cloud_threshold_pct must be a number from 0 to 100.")
    predicates = raw.get("custom_predicates")
    if predicates is not None:
        if not isinstance(predicates, list) or len(predicates) > _MAX_ITEMS:
            raise ValueError(f"custom_predicates must be a list of at most {_MAX_ITEMS} conditions.")
        for i, item in enumerate(predicates):
            where = f"custom_predicates[{i}]"
            if not isinstance(item, dict):
                raise ValueError(f"{where} must be an object.")
            for key in _LIST_KEYS:
                text_list(item.get(key), f"{where}.{key}")
            for key in _NUMBER_KEYS:
                if item.get(key) not in (None, "") and _finite(item.get(key)) is None:
                    raise ValueError(f"{where}.{key} must be a number.")
            if pattern := item.get("callsign_regex"):
                try:
                    re.compile(str(pattern))
                except re.error:
                    raise ValueError(f"{where}.callsign_regex is not a valid pattern.") from None
            if _predicate(item) is None:
                raise ValueError(f"{where} has no condition to match on.")
    return coerce_profile_rules(raw)
