"""Bridge connecting Plane Alerts v7 user_profiles to the live deterministic ADS-B monitor.

Maps active v7 user profiles (location, radius, chosen aircraft categories,
custom ICAO types, disabled types, and altitude/elevation bounds) into the
proven shared-region deterministic 3D CPA & Route Oracle monitor loop without
requiring Telegram, then dispatches qualifying alerts to Native Web Push
(plus opt-in Legacy Telegram) and records passes into `spotted_passes`.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import math
import time
from typing import Any
from urllib.parse import urlencode

from app.aircraft.categories import AIRCRAFT_CATEGORIES, validate_icao_code
from app.bot.flight_links import adsb_fi_url, adsb_lol_url, flightradar24_url
from app.intelligence.solar_conditions import cached_cloud_cover_pct, evaluate_spotting_conditions
from app.v7.alert_books import alert_books, read
from app.v7.channels.base import FlightAlertPayload
from app.v7.channels.dispatcher import notification_dispatcher
from app.v7.db import V7Database, utc_now_iso, v7_db
from app.v7.profile_rules import coerce_profile_rules
from app.v7.rarity import INSERT_PASS_SQL, infer_category, prepare_spotted_pass

logger = logging.getLogger(__name__)

_PER_AIRCRAFT_PUSH_COOLDOWN_S = 600.0
_OWN_PASSES_MAX = 20_000
_LIVE_ALERT_STAGES = frozenset({"prepare", "camera_ready", "photo_now"})
_STARTED = time.monotonic()


class _Recent(dict):
    """What only matters for the length of one pass. The oldest entries leave first, so a busy server
    never forgets an alert that was sent a minute ago."""

    def put(self, key: Any, value: Any = True) -> None:
        now = time.monotonic()
        self.pop(key, None)
        self[key] = (now, value)
        while now - next(iter(self.values()))[0] >= _PER_AIRCRAFT_PUSH_COOLDOWN_S:
            del self[next(iter(self))]

    def fresh(self, key: Any) -> Any:
        entry = self.get(key)
        return entry[1] if entry is not None and time.monotonic() - entry[0] < _PER_AIRCRAFT_PUSH_COOLDOWN_S else None


# Deterministic negative synthetic user IDs never collide with positive Telegram user IDs.
_synthetic_to_v7: dict[int, dict[str, Any]] = {}
_known_profiles: dict[str, tuple[dict[str, Any], tuple[dict[str, Any], dict[str, Any]] | None]] = {}
# An alert is identified by the account and the notification id.
_recorded_pass_keys = _Recent()
_dispatched_push_keys = _Recent()
_dispatched_icao_cooldown = _Recent()
_suppressed_push_keys = _Recent()
_partly_served = _Recent()  # alerts that some devices have and others could not get yet
_own_passes: dict[str, None] = {}  # passes this process has handled; others in the database are from before a restart


def v7_synthetic_user_id(v7_user_id: str) -> int:
    digest = hashlib.blake2b(str(v7_user_id).encode("utf-8"), digest_size=6).hexdigest()
    return -(int(digest, 16) + 10_000)


def is_v7_synthetic_user(user_id: int) -> bool:
    return int(user_id) < 0 and int(user_id) in _synthetic_to_v7


def get_v7_binding(user_id: int) -> dict[str, Any] | None:
    return _synthetic_to_v7.get(int(user_id))


def invalidate_live_v7_monitor_cache() -> None:
    """Trigger immediate refresh of the in-process v4.8 storage runtime when v7 profiles change."""
    try:
        from app.storage_runtime_v48 import storage_runtime

        storage_runtime.invalidate_user_config()
    except Exception:
        logger.debug("v7_storage_runtime_invalidate_skipped", exc_info=True)


def persist_v7_observer_elevation(
    synthetic_user_id: int,
    expected_lat: float,
    expected_lon: float,
    elevation_m: float,
    *,
    source: str = "open-meteo-terrain",
    db: V7Database | None = None,
) -> bool:
    """Persist resolved terrain elevation on the active v7 profile with coordinate guard."""
    target_db = db if db is not None else v7_db
    binding = get_v7_binding(synthetic_user_id)
    if not binding:
        return False
    profile_id = str(binding.get("profile_id") or "")
    if not profile_id or not target_db.path.is_file():
        return False
    if abs(binding["latitude"] - float(expected_lat)) > 1e-6 or abs(binding["longitude"] - float(expected_lon)) > 1e-6:
        return False
    values = (float(elevation_m), str(source), utc_now_iso(), profile_id, float(expected_lat), float(expected_lon))

    def write(conn: Any) -> int:
        updated = conn.execute(
            """
            UPDATE user_profiles
            SET elevation_m = ?, elevation_source = ?, elevation_updated_at = ?
            WHERE id = ?
              AND latitude IS NOT NULL
              AND longitude IS NOT NULL
              AND ABS(latitude - ?) <= 1e-6
              AND ABS(longitude - ?) <= 1e-6
            """,
            values,
        ).rowcount
        if updated > 0:
            invalidate_live_v7_monitor_cache()
        return updated

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        with target_db.connection(write=True) as conn:
            return write(conn) > 0
    alert_books.add(target_db, write)  # the event loop does not wait for the database
    return True


def normalize_profile_filter(raw: dict[str, Any] | None, *, default_all: bool = False) -> dict[str, list[str]]:
    """Normalize a v7 profile aircraft filter into canonical categories/custom/disabled lists."""
    src = raw if isinstance(raw, dict) else {}
    valid_cats = set(AIRCRAFT_CATEGORIES.keys())

    raw_cats = src.get("selected_categories")
    if not isinstance(raw_cats, list):
        raw_cats = src.get("categories") if isinstance(src.get("categories"), list) else []
    selected_categories: list[str] = []
    seen_cats: set[str] = set()
    for item in raw_cats:
        name = str(item or "").strip()
        if name in valid_cats and name not in seen_cats:
            selected_categories.append(name)
            seen_cats.add(name)

    raw_custom = src.get("custom_aircraft")
    if not isinstance(raw_custom, list):
        raw_custom = []
    custom_aircraft: list[str] = []
    seen_custom: set[str] = set()
    for item in raw_custom:
        code = str(item or "").strip().upper()
        if validate_icao_code(code) and code not in seen_custom:
            custom_aircraft.append(code)
            seen_custom.add(code)

    raw_disabled = src.get("disabled_types")
    if not isinstance(raw_disabled, list):
        raw_disabled = []
    disabled_types: list[str] = []
    seen_disabled: set[str] = set()
    for item in raw_disabled:
        code = str(item or "").strip().upper()
        if validate_icao_code(code) and code not in seen_disabled:
            disabled_types.append(code)
            seen_disabled.add(code)

    if "All Aircraft" in seen_cats:
        selected_categories = ["All Aircraft"]
    elif default_all and not selected_categories and not custom_aircraft:
        selected_categories = ["All Aircraft"]

    return {
        "selected_categories": selected_categories,
        "custom_aircraft": custom_aircraft,
        "disabled_types": disabled_types,
    }


def _monitor_user_from_row(row: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """The worker's user record and the delivery details for one stored profile, or None when it has no channel."""
    has_channel = (
        int(row.get("active_push_count") or 0) > 0
        or int(row.get("active_tg_count") or 0) > 0
        or int(row.get("summary_enabled") or 0) > 0
    )
    if not has_channel:
        return None
    try:
        raw_filter = json.loads(row.get("filter_json") or "{}")
    except Exception:
        raw_filter = {}
    # A profile saved with nothing selected means "nothing". Only a profile that never
    # stored a selection falls back to every aircraft.
    chose = isinstance(raw_filter, dict) and "selected_categories" in raw_filter
    flt = normalize_profile_filter(raw_filter, default_all=not chose)
    if not flt["selected_categories"] and not flt["custom_aircraft"]:
        return None

    try:
        raw_rules = coerce_profile_rules(json.loads(row.get("rules_json") or "{}"))
    except ValueError:
        raw_rules = coerce_profile_rules({})
    poor_mode = raw_rules["poor_conditions_mode"]
    poor_cloud_pct = float(raw_rules.get("poor_cloud_threshold_pct", 80.0))

    v7_uid = str(row["user_id"])
    synth_uid = v7_synthetic_user_id(v7_uid)
    binding = {
        "v7_user_id": v7_uid,
        "profile_id": str(row["profile_id"]),
        "profile_name": str(row["profile_name"] or "Default"),
        "latitude": float(row["latitude"]),
        "longitude": float(row["longitude"]),
        "elevation_m": None,
        "min_alt_ft": row.get("min_alt_ft"),
        "max_alt_ft": row.get("max_alt_ft"),
        "min_elevation_deg": row.get("min_elevation_deg"),
        "poor_conditions_mode": poor_mode,
        "poor_cloud_threshold_pct": poor_cloud_pct,
    }

    rev = str(row.get("updated_at") or "v7")
    is_all = "All Aircraft" in flt["selected_categories"]
    disabled_set = {c.upper() for c in flt["disabled_types"]}
    expanded_selected_types: set[str] = set()
    if not is_all:
        for code in flt["custom_aircraft"]:
            expanded_selected_types.add(code.upper())
        for cat_name in flt["selected_categories"]:
            for code in AIRCRAFT_CATEGORIES.get(cat_name, []):
                expanded_selected_types.add(str(code).upper())
        expanded_selected_types -= disabled_set
    explicit_filter = {
        "mode": "all" if is_all else "selected",
        "selected_categories": [],
        "selected_types": sorted(expanded_selected_types),
        "excluded_types": sorted(disabled_set),
    }
    filter_rules: dict[str, Any] = {
        "profile": {
            "min_altitude_ft": row.get("min_alt_ft"),
            "max_altitude_ft": row.get("max_alt_ft"),
        },
        "categories": {},
        "aircraft": {},
        "excluded_airlines": list(raw_rules.get("excluded_airlines") or []),
        "excluded_airlines_by_type": dict(raw_rules.get("excluded_airlines_by_type") or {}),
        "custom_predicates": list(raw_rules.get("custom_predicates") or []),
    }
    loc_payload: dict[str, Any] = {
        "user_id": synth_uid,
        "latitude": float(row["latitude"]),
        "longitude": float(row["longitude"]),
        "radius_km": float(row.get("radius_km") or 15.0),
        "config_revision": rev,
    }
    if row.get("elevation_m") is not None:
        try:
            binding["elevation_m"] = loc_payload["elevation_m"] = float(row["elevation_m"])
        except (TypeError, ValueError):
            pass
    return (
        {
            "user_id": synth_uid,
            "v7_user_id": v7_uid,
            "location": loc_payload,
            "preferences": {
                "user_id": synth_uid,
                "active_profile_id": str(row["profile_id"]),
                "selected_categories": flt["selected_categories"],
                "custom_aircraft": flt["custom_aircraft"],
                "disabled_types": flt["disabled_types"],
                "aircraft_filter": explicit_filter,
                "filter_rules": filter_rules,
                "min_alt_ft": row.get("min_alt_ft"),
                "max_alt_ft": row.get("max_alt_ft"),
                "min_elevation_deg": row.get("min_elevation_deg"),
                "use_receiver": raw_rules.get("use_receiver", True),
                "config_revision": rev,
            },
            "admin_control": {},
        },
        binding,
    )


def load_active_v7_monitor_users(db: V7Database = v7_db) -> list[dict[str, Any]]:
    """Return active v7 profiles formatted for the deterministic monitor worker.

    Reads the database, so call it from a worker thread. The records are shared between calls and only
    replaced when a profile changes: treat them as read-only.
    """
    global _known_profiles
    try:
        if not db.path.is_file():
            return []
        rows = db.fetch_all(
            """
            SELECT p.id AS profile_id, p.user_id, p.name AS profile_name,
                   p.latitude, p.longitude, p.radius_km, p.elevation_m,
                   p.min_alt_ft, p.max_alt_ft, p.min_elevation_deg,
                   p.filter_json, p.rules_json, p.notifications_enabled, p.updated_at,
                   u.username, u.timezone,
                   (SELECT COUNT(*) FROM push_subscriptions ps WHERE ps.user_id = u.id AND ps.is_active = 1) AS active_push_count,
                   (SELECT COUNT(*) FROM legacy_telegram_links tg WHERE tg.user_id = u.id AND tg.enabled = 1) AS active_tg_count,
                   (SELECT COALESCE(ds.enabled, 0) FROM daily_summary_settings ds WHERE ds.user_id = u.id) AS summary_enabled
            FROM user_profiles p
            JOIN users u ON u.id = p.user_id
            WHERE u.is_suspended = 0
              AND p.is_active = 1
              AND p.notifications_enabled = 1
              AND p.latitude IS NOT NULL
              AND p.longitude IS NOT NULL
            """
        )
    except Exception:
        logger.exception("v7_live_bridge_load_failed action=keep_previous_users")
        raise

    out: list[dict[str, Any]] = []
    active_uids: set[int] = set()
    profiles: dict[str, tuple[dict[str, Any], tuple[dict[str, Any], dict[str, Any]] | None]] = {}
    for row in rows:
        profile_id = str(row.get("profile_id"))
        known = _known_profiles.get(profile_id)
        if known is None or known[0] != row:
            # One unreadable profile must never silence everybody else's alerts.
            try:
                known = (row, _monitor_user_from_row(row))
            except Exception:
                logger.exception("v7_live_bridge_profile_skipped profile=%s", profile_id)
                continue
        profiles[profile_id] = known
        if known[1] is not None:
            user, binding = known[1]
            _synthetic_to_v7[user["user_id"]] = binding
            active_uids.add(user["user_id"])
            out.append(user)
    _known_profiles = profiles

    # Prune bindings for removed/deactivated v7 profiles
    for existing_uid in list(_synthetic_to_v7):
        if existing_uid not in active_uids:
            _synthetic_to_v7.pop(existing_uid, None)

    return out


def _fmt_eta(seconds: float | None) -> str:
    if seconds is None:
        return "now"
    s = max(0, int(round(seconds)))
    return f"{s // 60:02d}:{s % 60:02d}"


def _stage_title(stage: str, callsign: str, ac_type: str) -> str:
    ident = f"{callsign} ({ac_type})" if callsign and ac_type and callsign != ac_type else (callsign or ac_type or "Aircraft")
    return {
        "prepare": f"{ident} approaching",
        "camera_ready": f"{ident} nearby",
        "photo_now": f"{ident} overhead",
        "passed": f"{ident} passed",
        "cancelled": f"{ident} turned away",
    }.get(stage, f"{ident}")[:48]


def _infer_category(aircraft_type: str) -> str:
    """Category label for a type, or an empty string for an ordinary airliner."""
    category = infer_category(aircraft_type) if aircraft_type else ""
    return "" if category == "Commercial" else category


async def _stored_pass(key: tuple[str, str], db: V7Database, **observed: Any) -> dict[str, Any]:
    """The pass behind an alert, for the list of passes and the daily summary, saved when it is new.

    It is saved before the push goes out, so that a server that crashed right after knows about the alert.
    A database that does not answer holds the alert up for a second at most.
    """
    known = _recorded_pass_keys.fresh(key)
    if known is not None:
        return known["spotted"]
    try:
        async with asyncio.timeout(1.0):
            spotted, row = await read(db, lambda reader: prepare_spotted_pass(reader, **observed))
    except Exception as exc:
        logger.warning("v7_pass_not_scored user=%s error=%s", key[0], type(exc).__name__)

        def score_and_save(conn: Any) -> None:
            late_row = prepare_spotted_pass(conn, **observed)[1]
            if late_row is not None:
                conn.execute(INSERT_PASS_SQL, late_row)

        alert_books.add(db, score_and_save)
        spotted, row = {}, None
    # Known, but not from before a restart: that is an earlier visit of the same aircraft a few minutes ago.
    earlier_visit = row is None and spotted.get("id") in _own_passes
    if row is not None:
        entry = alert_books.add(db, lambda conn: conn.execute(INSERT_PASS_SQL, row))
        await alert_books.wait(entry, 0.3)
        _own_passes[spotted["id"]] = None
        while len(_own_passes) > _OWN_PASSES_MAX:
            del _own_passes[next(iter(_own_passes))]
    _recorded_pass_keys.put(key, {"spotted": spotted, "row": row, "id": "" if earlier_visit else spotted.get("id") or ""})
    return spotted


def finish_v7_pass(
    synthetic_user_id: int,
    notification_id: str,
    *,
    came: bool,
    closest_km: float | None = None,
    closest_at: datetime | None = None,
    db: V7Database = v7_db,
) -> None:
    """Put the real closest approach into the stored pass, or remove it when the aircraft turned away."""
    binding = get_v7_binding(synthetic_user_id)
    if not binding or not notification_id:
        return
    v7_user_id, at = str(binding["v7_user_id"]), (closest_at or datetime.now(timezone.utc)).isoformat()
    recorded = _recorded_pass_keys.fresh((v7_user_id, notification_id)) or {}
    row = recorded.get("row")
    which = (v7_user_id, recorded.get("id") or "", notification_id)

    def write(conn: Any) -> None:
        if not came:
            conn.execute("DELETE FROM spotted_passes WHERE user_id = ? AND (id = ? OR (notification_id = ? AND notification_id != ''))", which)
            return
        found = conn.execute(
            "UPDATE spotted_passes SET spotted_at_utc = ?, cpa_km = COALESCE(?, cpa_km) "
            "WHERE user_id = ? AND (id = ? OR (notification_id = ? AND notification_id != ''))",
            (at, closest_km, *which),
        ).rowcount
        if not found and row is not None:  # it had turned away and then came after all
            conn.execute(INSERT_PASS_SQL, row)
            conn.execute(
                "UPDATE spotted_passes SET spotted_at_utc = ?, cpa_km = COALESCE(?, cpa_km) WHERE id = ?",
                (at, closest_km, row[0]),
            )

    alert_books.add(db, write)


def _was_told_before_restart(spotted: dict[str, Any]) -> bool:
    if not spotted.get("notified_at") or spotted["id"] in _own_passes:
        return False
    since = datetime.now(timezone.utc) - timedelta(seconds=_PER_AIRCRAFT_PUSH_COOLDOWN_S)
    return str(spotted["notified_at"]) >= since.isoformat()


async def dispatch_v7_approach_notification(
    synthetic_user_id: int,
    aircraft: Any,
    prediction: Any,
    stage: str,
    notification_id: str,
    message_id: int | None = None,
    *,
    db: V7Database = v7_db,
) -> int | None:
    """One try to tell the devices of a web account about an aircraft.

    Web Push cannot silently edit lock-screen messages every 5 s, so there is one crisp notification per
    pass. With a `message_id` that one is out, and only devices that could not be reached yet are served.
    """
    from app.worker.notifications import note_delivery

    binding = get_v7_binding(synthetic_user_id)
    if not binding:
        note_delivery(suppressed="not_watched", again=False)
        return None

    v7_user_id = str(binding["v7_user_id"])
    icao_hex = str(getattr(aircraft, "icao24", "") or "").strip().upper()
    key = (v7_user_id, notification_id or f"{icao_hex}:{stage}")
    served: frozenset[str] = _partly_served.fresh(key) or frozenset()
    if message_id is not None and (not served or stage not in _LIVE_ALERT_STAGES):
        note_delivery(again=False)
        return int(message_id)
    if stage not in _LIVE_ALERT_STAGES:
        note_delivery(suppressed="non_live_stage", again=False)
        return None
    suppressed = _suppressed_push_keys.fresh(key)
    if suppressed is not None:
        note_delivery(suppressed=suppressed, again=False)
        return None

    callsign = str(getattr(aircraft, "callsign", "") or "").strip().upper()
    ac_type = str(getattr(aircraft, "aircraft_type", "") or getattr(aircraft, "display_type", "") or "Aircraft").strip().upper()
    alt_m = getattr(aircraft, "altitude", None)
    alt_ft = int(round(float(alt_m) * 3.28084)) if alt_m is not None else None
    gs_kt = int(round(float(aircraft.ground_speed))) if getattr(aircraft, "ground_speed", None) is not None else None
    cpa_km = getattr(prediction, "projected_closest_km", None)
    eta_s = getattr(prediction, "time_to_cpa_s", None)

    # Evaluate local solar + cloud spotting conditions (nighttime / heavy clouds)
    obs_lat, obs_lon = float(binding["latitude"]), float(binding["longitude"])
    conditions = evaluate_spotting_conditions(
        obs_lat,
        obs_lon,
        cloud_cover_pct=cached_cloud_cover_pct(obs_lat, obs_lon),
        cloud_threshold_pct=float(binding.get("poor_cloud_threshold_pct") or 80.0),
    )
    if message_id is None and conditions.conditions_poor and binding.get("poor_conditions_mode") == "suppress":
        _suppressed_push_keys.put(key, "poor_conditions")
        note_delivery(suppressed="poor_conditions", again=False)
        logger.info(
            "v7_alert_suppressed_poor_conditions user=%s callsign=%s reasons=%s", v7_user_id, callsign, conditions.reasons
        )
        return None

    now = datetime.now(timezone.utc)
    passes_at = now + timedelta(seconds=max(0.0, float(eta_s or 0.0)))
    cat = _infer_category(ac_type)
    registration = str(getattr(aircraft, "registration", "") or "").strip().upper()
    operator = str(getattr(aircraft, "operator", "") or "").strip()
    max_elev = None
    if alt_m is not None and cpa_km is not None and cpa_km > 0:
        above_m = max(0.0, float(alt_m) - float(binding.get("elevation_m") or 0.0))
        max_elev = round(math.degrees(math.atan2(above_m, float(cpa_km) * 1000.0)), 1)
    icao_key = (v7_user_id, icao_hex)
    told_lately = bool(icao_hex and _dispatched_icao_cooldown.fresh(icao_key))
    # Under another notification id the aircraft may be in the list already: after a restart nobody else
    # knows, and an aircraft that was announced minutes ago is still on the same pass.
    maybe_known = told_lately or time.monotonic() - _STARTED < _PER_AIRCRAFT_PUSH_COOLDOWN_S
    spotted = await _stored_pass(
        key,
        db,
        user_id=v7_user_id,
        icao_hex=icao_hex or "000000",
        callsign=callsign,
        registration=registration,
        aircraft_type=ac_type,
        operator=operator,
        category=cat,
        is_military=(cat == "Military"),
        is_gov=(cat == "Government"),
        cpa_km=float(cpa_km) if cpa_km is not None else None,
        min_alt_ft=alt_ft,
        max_elevation_deg=max_elev,
        profile_id=binding.get("profile_id"),
        spotted_at_utc=passes_at.isoformat(),
        notification_id=notification_id,
        same_pass_window_s=_PER_AIRCRAFT_PUSH_COOLDOWN_S if maybe_known else 0.0,
    )
    pass_id = str(spotted.get("id") or "")
    own_message_id = int(message_id or abs(hash(notification_id or icao_hex)) % 2_000_000_000 + 1)
    if message_id is None and (_dispatched_push_keys.fresh(key) or told_lately or _was_told_before_restart(spotted)):
        note_delivery(again=False)
        return own_message_id

    parts: list[str] = []
    if cpa_km is not None:
        parts.append(f"CPA {float(cpa_km):.1f} km")
    if eta_s is not None:
        parts.append(f"ETA {_fmt_eta(float(eta_s))}")
    if alt_ft is not None:
        parts.append(f"{alt_ft:,} ft")
    if gs_kt is not None:
        parts.append(f"{gs_kt} kt")
    parts.append(f"Profile: {binding['profile_name']}")
    if conditions.conditions_poor:
        parts.append(f"Warning: {conditions.badge_text}")

    deep_link_params: dict[str, str] = {"plane": "1"}
    if pass_id:
        deep_link_params["pass_id"] = pass_id
    if icao_hex:
        deep_link_params["icao"] = icao_hex
    if callsign:
        deep_link_params["callsign"] = callsign
    if ac_type:
        deep_link_params["type"] = ac_type
    if registration:
        deep_link_params["reg"] = registration
    if cpa_km is not None:
        deep_link_params["cpa"] = f"{float(cpa_km):.1f}"
    if alt_ft is not None:
        deep_link_params["alt"] = str(alt_ft)
    if gs_kt is not None:
        deep_link_params["gs"] = str(gs_kt)
    if eta_s is not None:
        # "eta" counts from the moment of sending; "at" stays right however late the message is opened.
        deep_link_params["eta"] = str(max(0, int(round(float(eta_s)))))
        deep_link_params["at"] = str(int(passes_at.timestamp()))

    fi_url = adsb_fi_url(callsign=callsign, icao24=icao_hex) or ""
    # A copy that went out just before a crash is replaced without a second sound, so it keeps its tag.
    before_restart = bool(pass_id) and pass_id not in _own_passes
    tag_id = (spotted.get("notification_id") if before_restart else "") or notification_id
    payload = FlightAlertPayload(
        title=_stage_title(stage, callsign, ac_type),
        body=" · ".join(parts),
        kind="flight_alert",
        callsign=callsign,
        icao_hex=icao_hex,
        aircraft_type=ac_type,
        registration=registration,
        category=cat,
        state=str(getattr(prediction, "state", "") or stage),
        confidence=str(getattr(prediction, "confidence", "") or ""),
        eta_seconds=float(eta_s) if eta_s is not None else None,
        cpa_km=float(cpa_km) if cpa_km is not None else None,
        altitude_ft=alt_ft,
        rarity_score=spotted.get("rarity_score"),
        rarity_reasons=list(spotted.get("rarity_reasons") or []),
        url=f"/app?{urlencode(deep_link_params)}",
        adsb_url=fi_url,
        # One notification per pass: a later pass of the same aircraft must make a sound again.
        tag="-".join(filter(None, ("plane-pass", icao_hex, tag_id))),
        urgency="high",
        # A phone without a connection still gets it when it is back before the aircraft has passed.
        ttl_seconds=max(60, min(600, int(float(eta_s or 0.0)) + 10)),
        renotify=False,
        extra={
            "stage": stage,
            "notification_id": notification_id,
            "pass_id": pass_id,
            "passes_at": int(passes_at.timestamp()) if eta_s is not None else None,
            "registration": registration,
            "operator": operator,
            "ground_speed_kt": gs_kt,
            "fr24_url": flightradar24_url(callsign=callsign, icao24=icao_hex, registration=registration) or "",
            "adsb_fi_url": fi_url,
            "adsb_lol_url": adsb_lol_url(callsign=callsign, icao24=icao_hex) or "",
            "spotting_conditions": conditions.to_dict(),
        },
    )
    try:
        res = await notification_dispatcher.dispatch_to_user(v7_user_id, payload, **({"skip": served} if served else {}))
    except Exception:
        logger.exception("v7_push_dispatch_failed user=%s", v7_user_id)
        note_delivery(again=True, reason="error")
        return message_id

    failed = int(res.get("total_failed") or 0)
    delivered = int(res.get("total_delivered") or 0) > 0 or bool(res.get("ok"))
    again = bool(res.get("again", failed > 0 and not delivered))
    retry_after_s, busy = float(res.get("retry_after_s") or 0.0), bool(res.get("busy"))
    if delivered:
        _dispatched_push_keys.put(key)
        if icao_hex:
            _dispatched_icao_cooldown.put(icao_key)
        if pass_id:
            alert_books.add(db, lambda conn: conn.execute(
                "UPDATE spotted_passes SET notified_at = ? WHERE id = ?", (now.isoformat(), pass_id)
            ))
    if delivered or message_id is not None:
        if again:
            _partly_served.put(key, served | frozenset(res.get("served") or ()))
        else:
            _partly_served.pop(key, None)
        note_delivery(again=again, busy=busy, retry_after_s=retry_after_s)
        return own_message_id
    if not failed and not int(res.get("total_expired") or 0):
        _suppressed_push_keys.put(key, "no_active_channel")
        note_delivery(suppressed="no_active_channel", again=False)
        return None
    note_delivery(again=again, busy=busy, reason="" if again else "refused", retry_after_s=retry_after_s)
    return None


async def dispatch_v7_basic_notification(
    synthetic_user_id: int,
    aircraft: Any,
    distance_km: float,
    notification_id: str = "",
    eta_seconds: float | None = None,
    *,
    db: V7Database = v7_db,
) -> bool:
    """Fallback v7 Web Push dispatch when basic send_aircraft_notification is invoked."""
    from types import SimpleNamespace

    pred = SimpleNamespace(
        projected_closest_km=float(distance_km),
        current_distance_km=float(distance_km),
        time_to_cpa_s=eta_seconds,
        state="Approaching",
        confidence="High",
    )
    msg_id = await dispatch_v7_approach_notification(
        synthetic_user_id,
        aircraft,
        pred,
        "prepare",
        notification_id or f"basic-{getattr(aircraft, 'icao24', '')}",
        None,
        db=db,
    )
    return msg_id is not None
