"""AI Natural-Language Profile Builder for Plane Alerts v7.9+.

Compiles free-form user instructions (e.g. "Don't alert me of B737s if they're
younger than 5y", "Only military and widebodies below 25,000 ft, no Turkish
Airlines B738s") into validated Plane Alerts profile filters + custom rule
predicates using the free multi-provider AI pool with a deterministic aviation
fallback compiler.

Strict capability honesty:
- If the request requires data unavailable from ADS-B / airframe / weather /
  solar sources (e.g. passenger names, ticket prices, cabin Wi-Fi), returns
  status="unsupported" with an explicit "I can't do that because..." explanation.
- If the user did not supply a profile name, returns status="needs_clarification"
  asking what name they want for the profile before saving.
"""
from __future__ import annotations

import json
import logging
import os
import re
from typing import Any

from app.aircraft.categories import AIRCRAFT_CATEGORIES, validate_icao_code
from app.v7.live_bridge import normalize_profile_filter

logger = logging.getLogger(__name__)

# Requests mentioning concepts outside ADS-B / aviation registry / weather / solar telemetry
_UNSUPPORTED_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"\b(passenger|celebrity|vip\s+person|who\s+is\s+on\s+board|pilot\s+name|crew\s+name|tail\s+owner\s+net\s+worth)\b", re.I),
        "live ADS-B and public aviation databases do not include passenger manifests, crew identities, or who is on board.",
    ),
    (
        re.compile(r"\b(ticket\s+price|fare|seat\s+availability|empty\s+seats|wifi|in-?flight\s+meal|baggage|gate\s+number|boarding\s+time)\b", re.I),
        "live ADS-B telemetry does not include airline ticket prices, seat loads, gate assignments, or cabin services.",
    ),
    (
        re.compile(r"\b(fuel\s+remaining|engine\s+temperature|cockpit\s+audio|atc\s+voice|black\s+box|maintenance\s+log)\b", re.I),
        "public ADS-B transponders do not broadcast internal fuel levels, engine sensors, maintenance logs, or ATC audio.",
    ),
)

_COMMON_AIRLINE_NAME_TO_ICAO: dict[str, str] = {
    "turkish airlines": "THY",
    "turkish": "THY",
    "pegasus": "PGT",
    "sunexpress": "SXS",
    "ajet": "VFJ",
    "anadolujet": "THY",
    "lufthansa": "DLH",
    "ryanair": "RYR",
    "easyjet": "EZY",
    "wizz": "WZZ",
    "wizzair": "WZZ",
    "british airways": "BAW",
    "air france": "AFR",
    "klm": "KLM",
    "emirates": "UAE",
    "qatar": "QTR",
    "etihad": "ETD",
    "delta": "DAL",
    "united": "UAL",
    "american airlines": "AAL",
    "southwest": "SWA",
    "fedex": "FDX",
    "ups": "UPS",
    "dhl": "BCS",
}

_AIRCRAFT_ALIAS_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:boeing\s*)?b?737(?:\s*max|\s*-\s*\d{3}|s)?\b", re.I), "B737"),
    (re.compile(r"\b(?:airbus\s*)?a320(?:\s*neo|s)?\b", re.I), "A320"),
    (re.compile(r"\b(?:boeing\s*)?b?747s?\b", re.I), "B747"),
    (re.compile(r"\b(?:boeing\s*)?b?777s?\b", re.I), "B777"),
    (re.compile(r"\b(?:boeing\s*)?b?787s?\b", re.I), "B787"),
    (re.compile(r"\b(?:airbus\s*)?a330s?\b", re.I), "A330"),
    (re.compile(r"\b(?:airbus\s*)?a350s?\b", re.I), "A350"),
    (re.compile(r"\b(?:airbus\s*)?a380s?\b", re.I), "A380"),
)

_SUPPORTED_PREDICATE_KEYS = frozenset({
    "action",
    "label",
    "aircraft_types",
    "airlines",
    "categories",
    "min_age_years",
    "max_age_years",
    "min_altitude_ft",
    "max_altitude_ft",
    "min_speed_kt",
    "max_speed_kt",
    "registration_prefixes",
    "callsign_prefixes",
    "callsign_regex",
    "military_only",
    "gov_only",
})


def _extract_profile_name(prompt: str, explicit_name: str | None = None) -> str:
    if explicit_name and explicit_name.strip():
        return explicit_name.strip()[:40]
    m = re.search(
        r"(?:call\s+it|name\s+(?:it|this\s+profile|the\s+profile)|profile\s+named?)\s+[\"']?([A-Za-z0-9 _\-]{2,36})[\"']?",
        prompt,
        re.I,
    )
    if m:
        return m.group(1).strip().rstrip(".,;:")[:40]
    return ""


def _check_unsupported_request(prompt: str) -> str | None:
    for pattern, reason in _UNSUPPORTED_PATTERNS:
        if pattern.search(prompt):
            return f"I can't do that because {reason}"
    return None


def _sanitize_draft(draft: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize any AI- or parser-produced profile draft."""
    flt = normalize_profile_filter(draft.get("filter") if isinstance(draft.get("filter"), dict) else {}, default_all=True)
    raw_rules = draft.get("rules") if isinstance(draft.get("rules"), dict) else {}

    ex_airlines = sorted({
        str(a).strip().upper()[:8]
        for a in (raw_rules.get("excluded_airlines") or [])
        if re.fullmatch(r"[A-Z0-9]{2,5}", str(a).strip().upper())
    })
    ex_by_type_clean: dict[str, list[str]] = {}
    raw_by_type = raw_rules.get("excluded_airlines_by_type") or {}
    if isinstance(raw_by_type, dict):
        for tcode, airlines in raw_by_type.items():
            tk = str(tcode or "").strip().upper()[:8]
            vals = sorted({
                str(a).strip().upper()[:8]
                for a in (airlines or [])
                if re.fullmatch(r"[A-Z0-9]{2,5}", str(a).strip().upper())
            })
            if tk and vals:
                ex_by_type_clean[tk] = vals

    clean_preds: list[dict[str, Any]] = []
    for p in (raw_rules.get("custom_predicates") or []):
        if not isinstance(p, dict):
            continue
        item = {k: v for k, v in p.items() if k in _SUPPORTED_PREDICATE_KEYS and v not in (None, "", [])}
        if not item:
            continue
        item["action"] = "require" if str(item.get("action") or "exclude").lower() == "require" else "exclude"
        clean_preds.append(item)

    poor_mode = str(raw_rules.get("poor_conditions_mode") or "alert_with_warning").strip().lower()
    if poor_mode not in {"suppress", "alert_with_warning"}:
        poor_mode = "alert_with_warning"

    is_custom = bool(clean_preds or ex_by_type_clean or ex_airlines or raw_rules.get("is_custom_profile"))
    custom_summary: list[str] = []
    for p in clean_preds:
        if p.get("label"):
            custom_summary.append(str(p["label"]))
        else:
            custom_summary.append(f"{p['action'].title()} custom rule")
    for tcode, airlines in ex_by_type_clean.items():
        custom_summary.append(f"Mute {', '.join(airlines)} on {tcode}")
    if ex_airlines:
        custom_summary.append(f"Mute airlines: {', '.join(ex_airlines)}")
    if poor_mode == "suppress":
        custom_summary.append("Suppress alerts in poor weather / darkness")

    rules_out: dict[str, Any] = {
        "excluded_airlines": ex_airlines,
        "excluded_airlines_by_type": ex_by_type_clean,
        "custom_predicates": clean_preds,
        "poor_conditions_mode": poor_mode,
        "is_custom_profile": is_custom,
        "custom_summary": custom_summary,
    }

    min_alt = draft.get("min_alt_ft")
    max_alt = draft.get("max_alt_ft")
    radius_km = draft.get("radius_km")
    return {
        "name": str(draft.get("name") or "").strip()[:40],
        "radius_km": max(1.0, min(250.0, float(radius_km))) if radius_km is not None else None,
        "min_alt_ft": max(0, min(65000, int(min_alt))) if min_alt is not None else None,
        "max_alt_ft": max(0, min(65000, int(max_alt))) if max_alt is not None else None,
        "filter": flt,
        "rules": rules_out,
        "is_custom_profile": is_custom,
    }


def deterministic_compile_profile(prompt: str, *, profile_name: str | None = None) -> dict[str, Any]:
    """Deterministic aviation NLP compiler used as instant validator and offline fallback."""
    text = str(prompt or "").strip()
    lower = text.lower()

    unsupported = _check_unsupported_request(text)
    if unsupported:
        return {
            "status": "unsupported",
            "message": unsupported,
            "draft": None,
            "missing_fields": [],
            "engine": "deterministic",
        }

    detected_cats: list[str] = []
    cat_keywords = {
        "Military": ("military", "fighter", "tanker", "awacs", "air force", "bomber"),
        "Large Airliners": ("widebody", "widebodies", "large airliner", "heavy airliner", "jumbo"),
        "Cargo": ("cargo", "freighter", "freight"),
        "Business Jets": ("business jet", "private jet", "bizjet", "gulfstream", "global 7500"),
        "Helicopters": ("helicopter", "heli", "chopper", "rotorcraft"),
        "Government": ("government", "state aircraft", "air force one", "executive gov"),
        "Experimental": ("experimental", "test plane", "nasa", "u-2"),
        "VIP Aircraft": ("vip aircraft", "bbj", "acj"),
    }
    for cat, kws in cat_keywords.items():
        if any(kw in lower for kw in kws):
            detected_cats.append(cat)

    # Detect explicit aircraft family / ICAO mentions
    mentioned_types: list[str] = []
    for pat, code in _AIRCRAFT_ALIAS_PATTERNS:
        if pat.search(text) and code not in mentioned_types:
            mentioned_types.append(code)
    for tok in re.findall(r"\b([ABCEFGHLMPST][A-Z0-9]{2,3})\b", text.upper()):
        if validate_icao_code(tok) and tok not in mentioned_types and tok not in {"FROM", "WITH", "ONLY", "LESS", "MORE", "THAN", "THIS", "THAT", "ALSO", "NAME", "CALL", "STOP", "MUTE"}:
            if any(tok in codes for codes in AIRCRAFT_CATEGORIES.values()):
                mentioned_types.append(tok)

    # Detect airline mentions
    mentioned_airlines: list[str] = []
    for name, icao in _COMMON_AIRLINE_NAME_TO_ICAO.items():
        if name in lower and icao not in mentioned_airlines:
            mentioned_airlines.append(icao)
    for m in re.finditer(r"\bairline\s+([A-Z]{3})\b", text, re.I):
        code = m.group(1).upper()
        if code not in mentioned_airlines:
            mentioned_airlines.append(code)

    predicates: list[dict[str, Any]] = []
    excluded_airlines: list[str] = []
    excluded_by_type: dict[str, list[str]] = {}
    disabled_types: list[str] = []
    custom_aircraft: list[str] = []

    # Age rule detection: e.g. "don't alert me of B737s if they're younger than 5y" or "older than 20 years"
    younger_m = re.search(r"(?:younger|newer|less)\s+than\s+(\d+(?:\.\d+)?)\s*(?:y|yr|yrs|year|years)\b", lower)
    older_m = re.search(r"(?:older|more)\s+than\s+(\d+(?:\.\d+)?)\s*(?:y|yr|yrs|year|years)\b", lower)
    is_negated = bool(re.search(r"\b(don'?t|do\s+not|no|exclude|mute|ignore|skip|hide|never)\b", lower))

    if younger_m:
        yrs = float(younger_m.group(1))
        if is_negated:
            pred: dict[str, Any] = {
                "action": "exclude",
                "max_age_years": yrs,
                "label": f"Exclude {'/'.join(mentioned_types) or 'aircraft'} younger than {yrs:g}y",
            }
            if mentioned_types:
                pred["aircraft_types"] = list(mentioned_types)
            if mentioned_airlines:
                pred["airlines"] = list(mentioned_airlines)
            predicates.append(pred)
        else:
            pred = {
                "action": "require",
                "max_age_years": yrs,
                "label": f"Only {'/'.join(mentioned_types) or 'aircraft'} younger than {yrs:g}y",
            }
            if mentioned_types:
                pred["aircraft_types"] = list(mentioned_types)
            predicates.append(pred)
    elif older_m:
        yrs = float(older_m.group(1))
        if is_negated:
            pred = {
                "action": "exclude",
                "min_age_years": yrs,
                "label": f"Exclude {'/'.join(mentioned_types) or 'aircraft'} older than {yrs:g}y",
            }
            if mentioned_types:
                pred["aircraft_types"] = list(mentioned_types)
            predicates.append(pred)
        else:
            pred = {
                "action": "require",
                "min_age_years": yrs,
                "label": f"Only {'/'.join(mentioned_types) or 'aircraft'} older than {yrs:g}y",
            }
            if mentioned_types:
                pred["aircraft_types"] = list(mentioned_types)
            predicates.append(pred)
    elif is_negated and mentioned_airlines and mentioned_types:
        for t in mentioned_types:
            excluded_by_type[t] = list(mentioned_airlines)
    elif is_negated and mentioned_airlines:
        excluded_airlines.extend(mentioned_airlines)
    elif is_negated and mentioned_types and not detected_cats:
        for t in mentioned_types:
            if t in {"B737", "A320", "B747", "B777", "B787", "A330", "A350", "A380"}:
                predicates.append({
                    "action": "exclude",
                    "aircraft_types": [t],
                    "label": f"Exclude {t} family",
                })
            else:
                disabled_types.append(t)
    elif mentioned_types and not is_negated:
        for t in mentioned_types:
            if validate_icao_code(t):
                custom_aircraft.append(t)

    # Altitude bounds
    max_alt = None
    min_alt = None
    below_m = re.search(r"(?:below|under|max(?:imum)?\s+alt(?:itude)?)\s+(\d{3,5})\s*(?:ft|feet)?", lower)
    above_m = re.search(r"(?:above|over|min(?:imum)?\s+alt(?:itude)?)\s+(\d{3,5})\s*(?:ft|feet)?", lower)
    if below_m:
        max_alt = int(below_m.group(1))
    if above_m:
        min_alt = int(above_m.group(1))

    # Radius
    radius_km = None
    rad_m = re.search(r"(\d{1,3})\s*km\b", lower)
    if rad_m:
        radius_km = float(rad_m.group(1))

    # Weather / night condition mode
    poor_mode = "alert_with_warning"
    if re.search(r"\b(suppress|no\s+alerts?|mute|skip).{0,35}\b(cloud|cloudy|night|dark|sunset|bad\s+weather)\b", lower) or re.search(
        r"\b(only\s+daylight|daytime\s+only|clear\s+sky\s+only)\b", lower
    ):
        poor_mode = "suppress"

    selected_cats = detected_cats if detected_cats else ([] if custom_aircraft else ["All Aircraft"])
    resolved_name = _extract_profile_name(text, profile_name)

    raw_draft = {
        "name": resolved_name,
        "radius_km": radius_km,
        "min_alt_ft": min_alt,
        "max_alt_ft": max_alt,
        "filter": {
            "selected_categories": selected_cats,
            "custom_aircraft": custom_aircraft,
            "disabled_types": disabled_types,
        },
        "rules": {
            "excluded_airlines": excluded_airlines,
            "excluded_airlines_by_type": excluded_by_type,
            "custom_predicates": predicates,
            "poor_conditions_mode": poor_mode,
        },
    }
    draft = _sanitize_draft(raw_draft)

    if not draft["name"]:
        return {
            "status": "needs_clarification",
            "question": "What would you like to name this profile?",
            "missing_fields": ["name"],
            "draft": draft,
            "message": "I built your rule configuration. What would you like to name this profile?",
            "engine": "deterministic",
        }

    return {
        "status": "ready",
        "message": f"Profile '{draft['name']}' is ready to save.",
        "draft": draft,
        "missing_fields": [],
        "engine": "deterministic",
    }


async def _try_free_ai_compile(prompt: str, profile_name: str | None = None) -> dict[str, Any] | None:
    """Best-effort free Gemini Flash JSON compilation (uses existing free keys, zero cost)."""
    api_key = ""
    for env_name in ("GEMINI_API_KEY", "GEMINI_API_KEY_2", "GEMINI_API_KEY_3"):
        val = os.getenv(env_name, "").strip()
        if val:
            api_key = val
            break
    if not api_key:
        return None

    system_instruction = (
        "You are Plane Alerts' strict JSON Profile Compiler. Convert the user's plane spotting "
        "request into valid JSON with keys: status ('ready'|'needs_clarification'|'unsupported'), "
        "message, question (if needs_clarification), draft ({name, radius_km, min_alt_ft, max_alt_ft, "
        "filter: {selected_categories, custom_aircraft, disabled_types}, rules: {excluded_airlines, "
        "excluded_airlines_by_type, custom_predicates: [{action: 'exclude'|'require', label, aircraft_types, "
        "airlines, min_age_years, max_age_years, min_altitude_ft, max_altitude_ft, min_speed_kt, max_speed_kt, "
        "registration_prefixes, callsign_prefixes}], poor_conditions_mode: 'suppress'|'alert_with_warning'}}). "
        "Valid categories: All Aircraft, Military, Large Airliners, Cargo, Business Jets, Helicopters, "
        "Government, Experimental, VIP Aircraft. If the request asks for data impossible from ADS-B/airframe "
        "age/weather/solar (e.g. passenger names, fares, seats, cockpit audio), return status='unsupported' "
        "with a clear 'I can't do that because...' message. If no profile name is given and profile_name is empty, "
        "return status='needs_clarification' asking for the profile name. Return JSON ONLY."
    )
    user_payload = json.dumps({"prompt": prompt, "profile_name": profile_name or ""})
    try:
        import httpx

        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
        body = {
            "systemInstruction": {"parts": [{"text": system_instruction}]},
            "contents": [{"role": "user", "parts": [{"text": user_payload}]}],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
                "maxOutputTokens": 900,
            },
        }
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(url, json=body)
            if resp.status_code != 200:
                return None
            data = resp.json()
            text = (
                data.get("candidates", [{}])[0]
                .get("content", {})
                .get("parts", [{}])[0]
                .get("text", "")
            )
            parsed = json.loads(text)
            if not isinstance(parsed, dict):
                return None
            status_val = str(parsed.get("status") or "ready")
            if status_val == "unsupported":
                return {
                    "status": "unsupported",
                    "message": str(parsed.get("message") or "I can't do that with available aviation data."),
                    "draft": None,
                    "missing_fields": [],
                    "engine": "gemini-flash",
                }
            draft = _sanitize_draft(parsed.get("draft") or {})
            if profile_name and profile_name.strip() and not draft["name"]:
                draft["name"] = profile_name.strip()[:40]
            if not draft["name"]:
                return {
                    "status": "needs_clarification",
                    "question": str(parsed.get("question") or "What would you like to name this profile?"),
                    "missing_fields": ["name"],
                    "draft": draft,
                    "message": str(parsed.get("message") or "What would you like to name this profile?"),
                    "engine": "gemini-flash",
                }
            return {
                "status": "ready",
                "message": str(parsed.get("message") or f"Profile '{draft['name']}' is ready."),
                "draft": draft,
                "missing_fields": [],
                "engine": "gemini-flash",
            }
    except Exception:
        logger.debug("ai_profile_builder_gemini_fallback", exc_info=True)
        return None


async def build_ai_profile_draft(
    prompt: str,
    *,
    profile_name: str | None = None,
    use_remote_ai: bool = True,
) -> dict[str, Any]:
    """Compile a natural-language spotting request into a validated profile draft."""
    clean_prompt = str(prompt or "").strip()
    if not clean_prompt:
        return {
            "status": "needs_clarification",
            "question": "Describe which planes you want to track or exclude.",
            "missing_fields": ["prompt"],
            "draft": None,
            "message": "Tell me what kind of planes or rules you want.",
            "engine": "deterministic",
        }

    unsupported = _check_unsupported_request(clean_prompt)
    if unsupported:
        return {
            "status": "unsupported",
            "message": unsupported,
            "draft": None,
            "missing_fields": [],
            "engine": "deterministic",
        }

    if use_remote_ai:
        ai_res = await _try_free_ai_compile(clean_prompt, profile_name=profile_name)
        if ai_res is not None:
            return ai_res

    return deterministic_compile_profile(clean_prompt, profile_name=profile_name)
