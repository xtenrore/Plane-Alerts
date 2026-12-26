"""Per-user Aircraft Rarity Engine & Spotted Passes recorder for Plane Alerts v7.0."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
from typing import Any
from uuid import uuid4

from app.aircraft.categories import AIRCRAFT_CATEGORIES
from app.v7.alert_books import OneConnection
from app.v7.db import V7Database, utc_now_iso, v7_db

ULTRA_RARE_TYPES: set[str] = {
    "A225", "A124", "AN24", "B74S", "B742", "B743", "VC25", "B2", "B1", "B1B", "B52",
    "U2", "E3CF", "E3TF", "E4", "E6", "E8", "C5", "C5M", "A3ST", "A337", "BLCF",
    "IL76", "IL96", "TU95", "TU160", "MD11", "DC10", "L101", "V22", "F22", "F35",
    "RQ4", "MQ9", "RC35", "SR71",
}

HIGH_RARITY_TYPES: set[str] = {
    "A380", "A388", "B744", "B748", "C17", "C130", "C30J", "A400", "KC35", "K35R",
    "KC46", "K46", "KC10", "P8", "F16", "F18", "FA18", "EUFI", "RFAL", "GRIP",
    "A10", "CH47", "H47", "H60", "S70", "A346", "A345", "B77L", "B77F", "B779",
    "A306", "A338",
}

NOTABLE_TYPES: set[str] = {
    "A35K", "A359", "A343", "B78X", "B789", "B77W", "GL7T", "GA7C", "GLF6", "GLF5",
    "F8X", "F7X", "C32", "C40", "C37A", "T38", "PC24", "AW18", "S92",
}

COMMON_TYPES: set[str] = {
    "A320", "A20N", "A321", "A21N", "A319", "A318", "B738", "B38M", "B737", "B739",
    "B39M", "E190", "E195", "E170", "E175", "CRJ9", "CRJ7", "AT76", "AT75", "DH8D",
}

# Types that exist as VIP jets or freighters but nearly always fly as ordinary airliners.
# The type code alone cannot tell them apart, so it must not label them.
_ORDINARY_AIRLINER_TYPES: frozenset[str] = frozenset({
    "A318", "A319", "A320", "B737", "B738", "B39M", "B762", "B763", "A332", "A338",
})

_TYPE_TO_CATEGORY: dict[str, str] = {}
for _cat_name, _codes in AIRCRAFT_CATEGORIES.items():
    if _cat_name == "All Aircraft":
        continue
    for _code in _codes:
        if _code.upper() in _ORDINARY_AIRLINER_TYPES:
            continue
        _TYPE_TO_CATEGORY.setdefault(_code.upper(), _cat_name)


def infer_category(aircraft_type: str, *, is_military: bool = False, is_gov: bool = False) -> str:
    if is_gov:
        return "Government"
    if is_military:
        return "Military"
    code = str(aircraft_type or "").strip().upper()
    if code in _TYPE_TO_CATEGORY:
        return _TYPE_TO_CATEGORY[code]
    for prefix, cat in _TYPE_TO_CATEGORY.items():
        if len(prefix) >= 3 and code.startswith(prefix):
            return cat
    return "Commercial"


@dataclass(slots=True)
class RarityAssessment:
    score: int
    reasons: list[str] = field(default_factory=list)
    category: str = "Commercial"
    qualifies: bool = False


def get_user_rarity_config(user_id: str, db: V7Database | OneConnection = v7_db) -> dict[str, Any]:
    row = db.fetch_one("SELECT * FROM user_rarity_settings WHERE user_id = ?", (user_id,))
    if not row:
        return {
            "preset": "rare_and_first_time",
            "min_rarity_score": 60,
            "categories": ["Military", "Government", "Cargo", "Large Airliners", "Experimental"],
            "always_rare_types": [],
            "always_rare_prefixes": [],
            "ignore_types": [],
            "novelty_window_days": 30,
        }

    def _load_list(raw: str | None) -> list[str]:
        try:
            parsed = json.loads(raw or "[]")
            return [str(x).strip() for x in parsed if str(x).strip()] if isinstance(parsed, list) else []
        except Exception:
            return []

    return {
        "preset": str(row.get("preset") or "rare_and_first_time"),
        "min_rarity_score": int(row["min_rarity_score"]) if row.get("min_rarity_score") is not None else 60,
        "categories": _load_list(row.get("categories_json")),
        "always_rare_types": [x.upper() for x in _load_list(row.get("always_rare_types_json"))],
        "always_rare_prefixes": [x.upper() for x in _load_list(row.get("always_rare_prefixes_json"))],
        "ignore_types": [x.upper() for x in _load_list(row.get("ignore_types_json"))],
        "novelty_window_days": max(1, min(365, int(row.get("novelty_window_days") or 30))),
    }


def evaluate_pass_rarity(
    *,
    user_id: str,
    icao_hex: str,
    aircraft_type: str,
    callsign: str = "",
    registration: str = "",
    operator: str = "",
    category: str = "",
    is_military: bool = False,
    is_gov: bool = False,
    cpa_km: float | None = None,
    max_elevation_deg: float | None = None,
    db: V7Database | OneConnection = v7_db,
) -> RarityAssessment:
    """Compute a transparent 0..100 rarity score tailored to the specific user's rules & history."""
    cfg = get_user_rarity_config(user_id, db=db)
    ac_type = str(aircraft_type or "").strip().upper()
    cs = str(callsign or "").strip().upper()
    hex_id = str(icao_hex or "").strip().lower()
    resolved_cat = category.strip() or infer_category(ac_type, is_military=is_military, is_gov=is_gov)
    reasons: list[str] = []

    if ac_type and ac_type in set(cfg["ignore_types"]):
        return RarityAssessment(score=0, reasons=[f"Ignored type ({ac_type})"], category=resolved_cat, qualifies=False)

    # 1. Base type rarity
    if ac_type in ULTRA_RARE_TYPES:
        score = 86
        reasons.append(f"Ultra-rare aircraft ({ac_type})")
    elif ac_type in HIGH_RARITY_TYPES:
        score = 68
        reasons.append(f"Rare heavy / military ({ac_type})")
    elif ac_type in NOTABLE_TYPES:
        score = 44
        reasons.append(f"Notable aircraft ({ac_type})")
    elif ac_type in COMMON_TYPES:
        score = 12
    else:
        score = 32 if ac_type else 20

    # 2. Special flags & category match
    if is_gov or resolved_cat == "Government":
        score = max(score, 78)
        reasons.append("Government / VIP flight")
    elif is_military or resolved_cat == "Military":
        score = max(score, 70)
        reasons.append("Military flight")
    elif resolved_cat in {"Cargo", "Experimental"}:
        score = max(score, score + 14)
        reasons.append(f"{resolved_cat} aircraft")

    preset = cfg["preset"]
    if preset == "military_heavy" and resolved_cat in {"Military", "Government", "Cargo", "Large Airliners"}:
        score += 15
        reasons.append("Matches Military & Heavy preset")

    preferred_cats = {c.lower() for c in cfg["categories"]}
    if resolved_cat.lower() in preferred_cats and score >= 35:
        score += 6

    # 3. User-pinned rare types / callsign prefixes
    if ac_type and ac_type in set(cfg["always_rare_types"]):
        score = max(score, 92)
        reasons.append(f"Pinned rare type ({ac_type})")
    for pref in cfg["always_rare_prefixes"]:
        if cs.startswith(pref) or (registration and registration.upper().startswith(pref)):
            score = max(score, 90)
            reasons.append(f"Pinned prefix ({pref})")
            break

    # 4. Local novelty at this user's location over novelty_window_days
    window_days = cfg["novelty_window_days"]
    cutoff = (datetime.now(timezone.utc) - timedelta(days=window_days)).isoformat()
    if ac_type and ac_type not in COMMON_TYPES:
        seen_type = int(
            db.fetch_scalar(
                "SELECT COUNT(*) FROM spotted_passes WHERE user_id = ? AND UPPER(aircraft_type) = ? AND spotted_at_utc >= ?",
                (user_id, ac_type, cutoff),
                0,
            )
            or 0
        )
        if seen_type == 0:
            score += 22
            reasons.append(f"First {ac_type} here in {window_days}d")

    if hex_id:
        seen_hex = int(
            db.fetch_scalar(
                "SELECT COUNT(*) FROM spotted_passes WHERE user_id = ? AND UPPER(icao_hex) = ? AND spotted_at_utc >= ?",
                (user_id, hex_id.upper(), cutoff),
                0,
            )
            or 0
        )
        if seen_hex == 0 and score >= 25:
            score += 8
            reasons.append(f"New airframe ({window_days}d)")

    # 5. Close overhead pass quality bonus
    if cpa_km is not None and cpa_km <= 3.0:
        score += 6
        reasons.append(f"Close pass ({cpa_km:.1f} km)")
    if max_elevation_deg is not None and max_elevation_deg >= 45.0:
        score += 5
        reasons.append(f"High overhead ({int(round(max_elevation_deg))}°)")

    final_score = max(0, min(100, int(round(score))))
    threshold = max(75, cfg["min_rarity_score"]) if preset == "ultra_rare" else cfg["min_rarity_score"]
    # Preserve unique reasons cleanly
    dedup_reasons: list[str] = []
    for r in reasons:
        if r not in dedup_reasons:
            dedup_reasons.append(r)

    return RarityAssessment(
        score=final_score,
        reasons=dedup_reasons[:5],
        category=resolved_cat,
        qualifies=final_score >= threshold,
    )


def _find_recorded_pass(
    db: OneConnection, *, user_id: str, icao_hex: str, notification_id: str, window_s: float
) -> dict[str, Any] | None:
    columns = "id, rarity_score, rarity_reasons_json, category, spotted_at_utc, notification_id, notified_at"
    row = None
    if notification_id:
        row = db.fetch_one(
            f"SELECT {columns} FROM spotted_passes WHERE user_id = ? AND notification_id = ? AND notification_id != ''",
            (user_id, str(notification_id)[:128]),
        )
    hex_id = str(icao_hex or "").strip().lower()[:16]
    if row is None and window_s > 0 and hex_id not in {"", "000000"}:
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=window_s)).isoformat()
        row = db.fetch_one(
            f"SELECT {columns} FROM spotted_passes WHERE user_id = ? AND icao_hex = ? AND spotted_at_utc >= ? "
            "ORDER BY spotted_at_utc DESC LIMIT 1",
            (user_id, hex_id, cutoff),
        )
    if not row:
        return None
    score = int(row.get("rarity_score") or 0)
    return {
        "id": row["id"],
        "rarity_score": score,
        "rarity_reasons": json.loads(row.get("rarity_reasons_json") or "[]"),
        "category": row.get("category") or "",
        "qualifies": score >= int(get_user_rarity_config(user_id, db=db)["min_rarity_score"]),
        "spotted_at_utc": row["spotted_at_utc"],
        "notification_id": row.get("notification_id") or "",
        "notified_at": row.get("notified_at"),
    }


INSERT_PASS_SQL = """
    INSERT OR IGNORE INTO spotted_passes (
        id, user_id, profile_id, node_id, icao_hex, callsign, registration,
        aircraft_type, operator, category, is_military, is_gov,
        cpa_km, min_alt_ft, max_elevation_deg, rarity_score, rarity_reasons_json, spotted_at_utc,
        notification_id
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def prepare_spotted_pass(
    db: OneConnection,
    *,
    user_id: str,
    icao_hex: str,
    aircraft_type: str = "",
    callsign: str = "",
    registration: str = "",
    operator: str = "",
    category: str = "",
    is_military: bool = False,
    is_gov: bool = False,
    cpa_km: float | None = None,
    min_alt_ft: int | None = None,
    max_elevation_deg: float | None = None,
    profile_id: str | None = None,
    node_id: str | None = None,
    spotted_at_utc: str | None = None,
    notification_id: str = "",
    same_pass_window_s: float = 0.0,
) -> tuple[dict[str, Any], tuple[Any, ...] | None]:
    """The pass as already stored, or a newly scored one with the values for INSERT_PASS_SQL. Only reads."""
    known = _find_recorded_pass(
        db, user_id=user_id, icao_hex=icao_hex, notification_id=notification_id, window_s=same_pass_window_s
    )
    if known is not None:
        return known, None
    assessment = evaluate_pass_rarity(
        user_id=user_id,
        icao_hex=icao_hex,
        aircraft_type=aircraft_type,
        callsign=callsign,
        registration=registration,
        operator=operator,
        category=category,
        is_military=is_military,
        is_gov=is_gov,
        cpa_km=cpa_km,
        max_elevation_deg=max_elevation_deg,
        db=db,
    )
    pass_id = uuid4().hex
    ts = spotted_at_utc or utc_now_iso()
    row = (
        pass_id,
        user_id,
        profile_id,
        node_id,
        str(icao_hex or "").strip().lower()[:16],
        str(callsign or "").strip().upper()[:24],
        str(registration or "").strip().upper()[:24],
        str(aircraft_type or "").strip().upper()[:24],
        str(operator or "").strip()[:80],
        assessment.category[:40],
        1 if is_military else 0,
        1 if is_gov else 0,
        cpa_km,
        min_alt_ft,
        max_elevation_deg,
        assessment.score,
        json.dumps(assessment.reasons, separators=(",", ":")),
        ts,
        str(notification_id or "")[:128],
    )
    return {
        "id": pass_id,
        "rarity_score": assessment.score,
        "rarity_reasons": assessment.reasons,
        "category": assessment.category,
        "qualifies": assessment.qualifies,
        "spotted_at_utc": ts,
    }, row


def record_spotted_pass(*, db: V7Database = v7_db, **observed: Any) -> dict[str, Any]:
    """Score and persist an overhead pass into ``spotted_passes`` for daily rarity summaries.

    Takes the arguments of ``prepare_spotted_pass``. With ``notification_id`` or ``same_pass_window_s``
    the call is idempotent: a restart or a callsign change in the middle of a pass returns the row already
    stored. It blocks on the database: call it from a worker thread.
    """
    with db.connection() as conn:
        spotted, row = prepare_spotted_pass(OneConnection(conn), **observed)
    if row is not None:
        db.execute(INSERT_PASS_SQL, row)
    return spotted
