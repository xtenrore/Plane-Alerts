"""Local cached airframe manufacture-year & age lookup (zero paid APIs).

Supports deterministic custom profile rules such as
"don't alert me on B737s younger than 5 years" without blocking the live
monitoring loop. Reads from an in-memory LRU + v7 SQLite `airframe_metadata`
cache and can optionally enrich missing ICAO24 airframes asynchronously from
free public endpoints (HexDB).
"""
from __future__ import annotations

from datetime import datetime, timezone
import logging
import re
import time
from typing import Any

from app.v7.db import V7Database, utc_now_iso, v7_db

logger = logging.getLogger(__name__)

_MEM_CACHE: dict[str, tuple[float, dict[str, Any] | None]] = {}
_MEM_TTL_S = 3600.0
_MAX_MEM_ENTRIES = 8192
_YEAR_RE = re.compile(r"\b(19[5-9]\d|20[0-3]\d)\b")

# Common family aliases so rules like "B737" match all 737 variants seamlessly.
AIRCRAFT_FAMILY_ALIASES: dict[str, frozenset[str]] = {
    "B737": frozenset({"B731", "B732", "B733", "B734", "B735", "B736", "B737", "B738", "B739", "B37M", "B38M", "B39M", "B3XM"}),
    "A320": frozenset({"A318", "A319", "A320", "A321", "A19N", "A20N", "A21N"}),
    "B777": frozenset({"B772", "B773", "B77L", "B77W", "B778", "B779"}),
    "B787": frozenset({"B788", "B789", "B78X"}),
    "B747": frozenset({"B741", "B742", "B743", "B744", "B748", "B74S", "BLCF"}),
    "A330": frozenset({"A332", "A333", "A338", "A339"}),
    "A350": frozenset({"A359", "A35K"}),
    "A380": frozenset({"A388"}),
    "E190": frozenset({"E170", "E175", "E190", "E195", "E290", "E295"}),
}


def expand_aircraft_type_patterns(codes: list[str] | tuple[str, ...] | set[str]) -> frozenset[str]:
    """Expand family shorthands (e.g. B737, A320) into full ICAO type sets."""
    out: set[str] = set()
    for raw in codes or ():
        code = str(raw or "").strip().upper()
        if not code:
            continue
        out.add(code)
        if code in AIRCRAFT_FAMILY_ALIASES:
            out.update(AIRCRAFT_FAMILY_ALIASES[code])
    return frozenset(out)


def parse_built_year(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, int) and 1940 <= value <= 2040:
        return value
    m = _YEAR_RE.search(str(value))
    if not m:
        return None
    yr = int(m.group(1))
    return yr if 1940 <= yr <= 2040 else None


def get_cached_airframe(icao_hex: str, *, db: V7Database | None = None) -> dict[str, Any] | None:
    """Fast synchronous lookup from memory cache -> v7 SQLite `airframe_metadata`."""
    clean = str(icao_hex or "").strip().upper()
    if not clean:
        return None
    now = time.monotonic()
    hit = _MEM_CACHE.get(clean)
    if hit and hit[0] > now:
        return hit[1]

    target_db = db if db is not None else v7_db
    row: dict[str, Any] | None = None
    try:
        if target_db.path.is_file():
            row = target_db.fetch_one(
                "SELECT * FROM airframe_metadata WHERE icao_hex = ?",
                (clean,),
            )
    except Exception:
        row = None

    if len(_MEM_CACHE) >= _MAX_MEM_ENTRIES:
        _MEM_CACHE.clear()
    _MEM_CACHE[clean] = (now + _MEM_TTL_S, row)
    return row


def upsert_airframe_metadata(
    icao_hex: str,
    *,
    registration: str = "",
    aircraft_type: str = "",
    operator_icao: str = "",
    manufacturer: str = "",
    built_year: int | None = None,
    first_flight_date: str = "",
    source: str = "local",
    db: V7Database | None = None,
) -> dict[str, Any]:
    """Persist airframe metadata in v7 SQLite and update memory cache."""
    clean = str(icao_hex or "").strip().upper()
    yr = parse_built_year(built_year) or parse_built_year(first_flight_date)
    now_iso = utc_now_iso()
    record = {
        "icao_hex": clean,
        "registration": str(registration or "").strip().upper(),
        "aircraft_type": str(aircraft_type or "").strip().upper(),
        "operator_icao": str(operator_icao or "").strip().upper(),
        "manufacturer": str(manufacturer or "").strip(),
        "built_year": yr,
        "first_flight_date": str(first_flight_date or "").strip(),
        "source": str(source or "local"),
        "updated_at": now_iso,
    }
    target_db = db if db is not None else v7_db
    try:
        if target_db.path.is_file():
            target_db.execute(
                """
                INSERT INTO airframe_metadata (
                    icao_hex, registration, aircraft_type, operator_icao,
                    manufacturer, built_year, first_flight_date, source, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(icao_hex) DO UPDATE SET
                    registration = CASE WHEN excluded.registration != '' THEN excluded.registration ELSE airframe_metadata.registration END,
                    aircraft_type = CASE WHEN excluded.aircraft_type != '' THEN excluded.aircraft_type ELSE airframe_metadata.aircraft_type END,
                    operator_icao = CASE WHEN excluded.operator_icao != '' THEN excluded.operator_icao ELSE airframe_metadata.operator_icao END,
                    manufacturer = CASE WHEN excluded.manufacturer != '' THEN excluded.manufacturer ELSE airframe_metadata.manufacturer END,
                    built_year = COALESCE(excluded.built_year, airframe_metadata.built_year),
                    first_flight_date = CASE WHEN excluded.first_flight_date != '' THEN excluded.first_flight_date ELSE airframe_metadata.first_flight_date END,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                (
                    clean,
                    record["registration"],
                    record["aircraft_type"],
                    record["operator_icao"],
                    record["manufacturer"],
                    record["built_year"],
                    record["first_flight_date"],
                    record["source"],
                    now_iso,
                ),
            )
    except Exception:
        logger.debug("airframe_metadata_upsert_failed hex=%s", clean, exc_info=True)
    _MEM_CACHE[clean] = (time.monotonic() + _MEM_TTL_S, record)
    return record


def resolve_aircraft_age_years(
    aircraft: Any,
    *,
    now_utc: datetime | None = None,
    db: V7Database | None = None,
) -> float | None:
    """Return estimated airframe age in years from aircraft attrs or local cache."""
    dt = now_utc or datetime.now(timezone.utc)
    current_year = float(dt.year) + (dt.timetuple().tm_yday - 1) / 365.25

    direct_age = getattr(aircraft, "age_years", None)
    if direct_age is not None:
        try:
            return max(0.0, float(direct_age))
        except (TypeError, ValueError):
            pass

    direct_year = parse_built_year(getattr(aircraft, "built_year", None))
    if direct_year is None:
        direct_year = parse_built_year(getattr(aircraft, "first_flight_date", None))
    if direct_year is not None:
        return round(max(0.0, current_year - float(direct_year)), 2)

    icao_hex = str(getattr(aircraft, "icao24", "") or getattr(aircraft, "icao_hex", "") or "").strip().upper()
    if not icao_hex:
        return None
    cached = get_cached_airframe(icao_hex, db=db)
    if cached and cached.get("built_year"):
        return round(max(0.0, current_year - float(cached["built_year"])), 2)
    return None


async def fetch_and_cache_airframe_async(icao_hex: str, *, db: V7Database | None = None) -> dict[str, Any] | None:
    """Best-effort free HexDB lookup for airframe metadata (registration/type/operator/year)."""
    clean = str(icao_hex or "").strip().upper()
    if not re.fullmatch(r"[0-9A-F]{6}", clean):
        return None
    existing = get_cached_airframe(clean, db=db)
    if existing and existing.get("built_year"):
        return existing
    try:
        import httpx

        async with httpx.AsyncClient(timeout=4.0) as client:
            resp = await client.get(f"https://hexdb.io/api/v1/aircraft/{clean.lower()}")
            if resp.status_code != 200:
                return existing
            data = resp.json()
            if not isinstance(data, dict):
                return existing
            yr = (
                parse_built_year(data.get("Built"))
                or parse_built_year(data.get("FirstFlightDate"))
                or parse_built_year(data.get("Year"))
            )
            return upsert_airframe_metadata(
                clean,
                registration=str(data.get("Registration") or ""),
                aircraft_type=str(data.get("ICAOTypeCode") or ""),
                operator_icao=str(data.get("OperatorFlagCode") or ""),
                manufacturer=str(data.get("Manufacturer") or ""),
                built_year=yr,
                first_flight_date=str(data.get("FirstFlightDate") or ""),
                source="hexdb",
                db=db,
            )
    except Exception:
        return existing
