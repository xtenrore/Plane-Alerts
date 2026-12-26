"""Fast deterministic profile/category/aircraft filtering for Plane Alerts v4.3."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from functools import lru_cache
import json
import re
from typing import Any

from app.aircraft.airframe_age import expand_aircraft_type_patterns, resolve_aircraft_age_years
from app.aircraft.operators import operator_from_aircraft
from app.aircraft.registry import categories_for, primary_category


_SYSTEM_RULE: dict[str, Any] = {
    "enabled": True,
    "min_altitude_ft": None,
    "max_altitude_ft": None,
    "airline_mode": "all",
    "airlines": (),
    "radius_km": None,
}

# These airlines run both passenger and cargo operations under the same ICAO
# operator identity. Callsign alone cannot safely classify an individual flight
# as cargo, so role inference deliberately does not add the Cargo category for
# them. Dedicated cargo operators can still add Cargo deterministically.
_MIXED_PASSENGER_CARGO_OPERATORS = frozenset({"THY", "KAL", "ETD"})
MAX_RULE_RADIUS_KM = 150.0
_MAX_USERS_REMEMBERED = 20_000


def _role_operator(operator_icao: str | None) -> str | None:
    return None if operator_icao in _MIXED_PASSENGER_CARGO_OPERATORS else operator_icao


@dataclass(frozen=True, slots=True)
class EffectiveRule:
    enabled: bool
    min_altitude_ft: float | None
    max_altitude_ft: float | None
    airline_mode: str
    airlines: frozenset[str]
    radius_km: float | None


@dataclass(frozen=True, slots=True)
class FilterDecision:
    matched: bool
    radius_km: float
    category: str
    operator_icao: str | None
    reason: str = ""


@dataclass(frozen=True, slots=True)
class CompiledAircraftFilter:
    mode: str
    selected_categories: frozenset[str]
    selected_types: frozenset[str]
    excluded_types: frozenset[str]
    profile_rule: dict[str, Any]
    category_rules: dict[str, dict[str, Any]]
    aircraft_rules: dict[str, dict[str, Any]]
    excluded_airlines: frozenset[str] = frozenset()
    excluded_airlines_by_type: tuple[tuple[frozenset[str], frozenset[str]], ...] = ()
    custom_predicates: tuple[dict[str, Any], ...] = ()
    # What applies to a type flown by an operator never changes for one compiled filter, so it is worked out once.
    _known: dict[tuple[str, str | None], tuple[str, EffectiveRule | None]] = field(default_factory=dict, compare=False, repr=False)

    @property
    def empty_selection(self) -> bool:
        return self.mode != "all" and not self.selected_categories and not self.selected_types

    def widest_radius_km(self, base_radius_km: float) -> float:
        """The largest radius any rule can give an aircraft. Nothing farther away can matter to this user."""
        widest = float(base_radius_km)
        for rule in (self.profile_rule, *self.category_rules.values(), *self.aircraft_rules.values()):
            radius = _number_or_none(rule.get("radius_km"))
            if radius is not None:
                widest = max(widest, min(MAX_RULE_RADIUS_KM, radius))
        return widest

    def _category_and_rule(self, code: str, operator: str | None) -> tuple[str, EffectiveRule | None]:
        """The category of this type and operator, and its rule, or None when it is not wanted at all."""
        known = self._known.get((code, operator))
        if known is None:
            rule = self.resolved_rule(code, operator) if self.type_selected(code, operator) else None
            known = primary_category(code, _role_operator(operator)), rule
            if len(self._known) >= 4096:
                self._known.clear()
            self._known[code, operator] = known
        return known

    def type_selected(self, code: str, operator_icao: str | None) -> bool:
        if code in self.excluded_types:
            return False
        if self.mode == "all":
            return True
        if code in self.selected_types:
            return True
        return bool(self.selected_categories.intersection(categories_for(code, _role_operator(operator_icao))))

    def resolved_rule(self, code: str, operator_icao: str | None) -> EffectiveRule:
        merged = dict(_SYSTEM_RULE)
        _apply(merged, self.profile_rule)
        category = primary_category(code, _role_operator(operator_icao))
        _apply(merged, self.category_rules.get(category, {}))
        _apply(merged, self.aircraft_rules.get(code, {}))
        return EffectiveRule(
            enabled=bool(merged.get("enabled", True)),
            min_altitude_ft=_number_or_none(merged.get("min_altitude_ft")),
            max_altitude_ft=_number_or_none(merged.get("max_altitude_ft")),
            airline_mode=str(merged.get("airline_mode") or "all").lower(),
            airlines=frozenset(str(v).upper() for v in (merged.get("airlines") or ())),
            radius_km=_number_or_none(merged.get("radius_km")),
        )

    def evaluate(self, aircraft: Any, base_radius_km: float) -> FilterDecision:
        code = str(getattr(aircraft, "aircraft_type", "") or "UNKNOWN").strip().upper() or "UNKNOWN"
        operator = operator_from_aircraft(aircraft)
        category, rule = self._category_and_rule(code, operator)
        radius = float(base_radius_km)
        if rule is None:
            return FilterDecision(False, radius, category, operator, "aircraft")

        if rule.radius_km is not None:
            radius = rule.radius_km
        if not rule.enabled:
            return FilterDecision(False, radius, category, operator, "disabled")

        if rule.min_altitude_ft is not None or rule.max_altitude_ft is not None:
            altitude_m = getattr(aircraft, "altitude", None)
            if altitude_m is None:
                return FilterDecision(False, radius, category, operator, "altitude_missing")
            altitude_ft = float(altitude_m) * 3.280839895
            if rule.min_altitude_ft is not None and altitude_ft < rule.min_altitude_ft:
                return FilterDecision(False, radius, category, operator, "altitude_low")
            if rule.max_altitude_ft is not None and altitude_ft > rule.max_altitude_ft:
                return FilterDecision(False, radius, category, operator, "altitude_high")

        if rule.airline_mode == "whitelist":
            if operator is None or operator not in rule.airlines:
                return FilterDecision(False, radius, category, operator, "airline_whitelist")
        elif rule.airline_mode == "blacklist":
            if operator is not None and operator in rule.airlines:
                return FilterDecision(False, radius, category, operator, "airline_blacklist")

        if operator is not None and self.excluded_airlines and operator in self.excluded_airlines:
            return FilterDecision(False, radius, category, operator, "excluded_airline")

        if operator is not None and self.excluded_airlines_by_type:
            for type_set, airline_set in self.excluded_airlines_by_type:
                if code in type_set and operator in airline_set:
                    return FilterDecision(False, radius, category, operator, "excluded_airline_for_type")

        if self.custom_predicates:
            ok, pred_reason = _evaluate_custom_predicates(
                self.custom_predicates,
                aircraft=aircraft,
                code=code,
                operator=operator,
                category=category,
            )
            if not ok:
                return FilterDecision(False, radius, category, operator, pred_reason)

        return FilterDecision(True, radius, category, operator)


def _number_or_none(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _apply(target: dict[str, Any], override: dict[str, Any]) -> None:
    # Missing keys mean "Use Parent Setting". Explicit None at the profile
    # level is meaningful (for example no altitude ceiling), so it is retained.
    for key in _SYSTEM_RULE:
        if key in override:
            target[key] = override[key]


def _legacy_filter(preferences: dict[str, Any]) -> dict[str, Any]:
    from app.aircraft.categories import AIRCRAFT_CATEGORIES

    selected_categories = list(preferences.get("selected_categories") or [])
    disabled = {str(v).upper() for v in (preferences.get("disabled_types") or [])}
    custom = {str(v).upper() for v in (preferences.get("custom_aircraft") or [])}
    if "All Aircraft" in selected_categories:
        return {"mode": "all", "selected_categories": [], "selected_types": [], "excluded_types": []}
    selected_types = set(custom)
    for category in selected_categories:
        selected_types.update(str(v).upper() for v in AIRCRAFT_CATEGORIES.get(category, []) if str(v).upper() not in disabled)
    return {
        "mode": "selected",
        "selected_categories": [],
        "selected_types": sorted(selected_types),
        "excluded_types": sorted(disabled),
    }


def normalized_filter_config(preferences: dict[str, Any]) -> dict[str, Any]:
    raw = preferences.get("aircraft_filter")
    if not isinstance(raw, dict):
        raw = _legacy_filter(preferences)
    mode = "all" if str(raw.get("mode")).lower() == "all" else "selected"
    return {
        "mode": mode,
        "selected_categories": sorted({str(v) for v in (raw.get("selected_categories") or [])}),
        "selected_types": sorted({str(v).upper() for v in (raw.get("selected_types") or [])}),
        "excluded_types": sorted({str(v).upper() for v in (raw.get("excluded_types") or [])}),
    }


def _predicate_matches_aircraft(
    pred: dict[str, Any],
    *,
    aircraft: Any,
    code: str,
    operator: str | None,
    category: str,
) -> bool:
    """Return True if all specified conditions in a custom predicate match this aircraft."""
    raw_types = pred.get("aircraft_types") or []
    if raw_types:
        expanded = expand_aircraft_type_patterns(list(raw_types))
        if code not in expanded:
            return False

    raw_airlines = [str(v).strip().upper() for v in (pred.get("airlines") or []) if str(v).strip()]
    if raw_airlines:
        if operator is None or operator not in raw_airlines:
            return False

    raw_cats = [str(v).strip() for v in (pred.get("categories") or []) if str(v).strip()]
    if raw_cats:
        ac_cats = set(categories_for(code, _role_operator(operator)))
        ac_cats.add(category)
        if not ac_cats.intersection(raw_cats):
            return False

    min_age = _number_or_none(pred.get("min_age_years"))
    max_age = _number_or_none(pred.get("max_age_years"))
    if min_age is not None or max_age is not None:
        age = resolve_aircraft_age_years(aircraft)
        if age is None:
            return False
        if min_age is not None and age < min_age:
            return False
        if max_age is not None and age > max_age:
            return False

    min_alt = _number_or_none(pred.get("min_altitude_ft"))
    max_alt = _number_or_none(pred.get("max_altitude_ft"))
    if min_alt is not None or max_alt is not None:
        alt_m = getattr(aircraft, "altitude", None)
        if alt_m is None:
            return False
        alt_ft = float(alt_m) * 3.280839895
        if min_alt is not None and alt_ft < min_alt:
            return False
        if max_alt is not None and alt_ft > max_alt:
            return False

    min_spd = _number_or_none(pred.get("min_speed_kt"))
    max_spd = _number_or_none(pred.get("max_speed_kt"))
    if min_spd is not None or max_spd is not None:
        gs = getattr(aircraft, "ground_speed", None)
        if gs is None:
            return False
        gs_kt = float(gs)
        if min_spd is not None and gs_kt < min_spd:
            return False
        if max_spd is not None and gs_kt > max_spd:
            return False

    reg_prefixes = [str(v).strip().upper() for v in (pred.get("registration_prefixes") or []) if str(v).strip()]
    if reg_prefixes:
        reg = str(getattr(aircraft, "registration", "") or "").strip().upper()
        if not reg or not any(reg.startswith(p) for p in reg_prefixes):
            return False

    cs_prefixes = [str(v).strip().upper() for v in (pred.get("callsign_prefixes") or []) if str(v).strip()]
    if cs_prefixes:
        cs = str(getattr(aircraft, "callsign", "") or "").strip().upper()
        if not cs or not any(cs.startswith(p) for p in cs_prefixes):
            return False

    cs_regex = str(pred.get("callsign_regex") or "").strip()
    if cs_regex:
        cs = str(getattr(aircraft, "callsign", "") or "").strip().upper()
        try:
            if not re.search(cs_regex, cs, re.IGNORECASE):
                return False
        except re.error:
            return False

    if pred.get("military_only") is True and category != "Military":
        return False
    if pred.get("gov_only") is True and category != "Government":
        return False

    return True


def _evaluate_custom_predicates(
    predicates: tuple[dict[str, Any], ...],
    *,
    aircraft: Any,
    code: str,
    operator: str | None,
    category: str,
) -> tuple[bool, str]:
    require_preds = [p for p in predicates if str(p.get("action") or "exclude").lower() == "require"]
    exclude_preds = [p for p in predicates if str(p.get("action") or "exclude").lower() != "require"]

    for pred in exclude_preds:
        if _predicate_matches_aircraft(pred, aircraft=aircraft, code=code, operator=operator, category=category):
            return False, "custom_predicate_exclude"

    if require_preds:
        if not any(
            _predicate_matches_aircraft(pred, aircraft=aircraft, code=code, operator=operator, category=category)
            for pred in require_preds
        ):
            return False, "custom_predicate_require"

    return True, ""


def normalized_rule_config(preferences: dict[str, Any]) -> dict[str, Any]:
    raw = preferences.get("filter_rules") if isinstance(preferences.get("filter_rules"), dict) else {}
    raw_ex_airlines = raw.get("excluded_airlines") or preferences.get("excluded_airlines") or []
    raw_ex_by_type = raw.get("excluded_airlines_by_type") or preferences.get("excluded_airlines_by_type") or {}
    clean_by_type: dict[str, list[str]] = {}
    if isinstance(raw_ex_by_type, dict):
        for tcode, airlines in raw_ex_by_type.items():
            key = str(tcode or "").strip().upper()
            vals = sorted({str(a).strip().upper() for a in (airlines or []) if str(a).strip()})
            if key and vals:
                clean_by_type[key] = vals
    raw_preds = raw.get("custom_predicates") or preferences.get("custom_predicates") or []
    clean_preds = [dict(p) for p in raw_preds if isinstance(p, dict)]
    return {
        "profile": dict(raw.get("profile") or {}),
        "categories": {str(k): dict(v) for k, v in dict(raw.get("categories") or {}).items() if isinstance(v, dict)},
        "aircraft": {str(k).upper(): dict(v) for k, v in dict(raw.get("aircraft") or {}).items() if isinstance(v, dict)},
        "excluded_airlines": sorted({str(a).strip().upper() for a in raw_ex_airlines if str(a).strip()}),
        "excluded_airlines_by_type": clean_by_type,
        "custom_predicates": clean_preds,
    }


def compile_filter(preferences: dict[str, Any]) -> CompiledAircraftFilter:
    """Compile a preference document once per distinct filter fingerprint."""
    payload = {
        "filter": normalized_filter_config(preferences),
        "rules": normalized_rule_config(preferences),
    }
    fingerprint = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return _compile_fingerprint(fingerprint)


@lru_cache(maxsize=512)
def _compile_fingerprint(fingerprint: str) -> CompiledAircraftFilter:
    payload = json.loads(fingerprint)
    selection = payload["filter"]
    rules = payload["rules"]
    ex_by_type = tuple(
        (expand_aircraft_type_patterns([tcode]), frozenset(airlines))
        for tcode, airlines in (rules.get("excluded_airlines_by_type") or {}).items()
    )
    return CompiledAircraftFilter(
        mode=selection["mode"],
        selected_categories=frozenset(selection["selected_categories"]),
        selected_types=frozenset(selection["selected_types"]),
        excluded_types=frozenset(selection["excluded_types"]),
        profile_rule=dict(rules["profile"]),
        category_rules={str(k): dict(v) for k, v in rules["categories"].items()},
        aircraft_rules={str(k).upper(): dict(v) for k, v in rules["aircraft"].items()},
        excluded_airlines=frozenset(rules.get("excluded_airlines") or ()),
        excluded_airlines_by_type=ex_by_type,
        custom_predicates=tuple(rules.get("custom_predicates") or ()),
    )


_filter_by_user: dict[int, tuple[dict[str, Any], CompiledAircraftFilter]] = {}


def filter_of(user: dict[str, Any]) -> CompiledAircraftFilter:
    """The filter of one user, compiled once per version of their profile. Comparing is far cheaper than compiling."""
    uid, preferences = int(user["user_id"]), user.get("preferences") or {}
    known = _filter_by_user.get(uid)
    if known is None or known[0] != preferences:
        if len(_filter_by_user) >= _MAX_USERS_REMEMBERED:
            _filter_by_user.clear()
        known = _filter_by_user[uid] = deepcopy(preferences), compile_filter(preferences)
    return known[1]


def clear_filter_cache() -> None:
    _filter_by_user.clear()
    _compile_fingerprint.cache_clear()
