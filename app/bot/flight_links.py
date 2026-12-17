"""User-facing external aircraft tracking links (v6.1 unfiltered adsb.fi globe).

Switches primary aircraft tracking links from Flightradar24 (which hides LADD/PIA
business jets such as GLEX and military/private aircraft) to `globe.adsb.fi`,
keyed directly by ICAO24 hex when available with callsign search fallback.
"""
from __future__ import annotations

import re
from urllib.parse import quote

ADSB_FI_GLOBE_URL = "https://globe.adsb.fi"
ADSB_LOL_GLOBE_URL = "https://globe.adsb.lol"
FLIGHTRADAR24_BASE_URL = "https://www.flightradar24.com"
FLIGHTRADAR24_DATA_URL = f"{FLIGHTRADAR24_BASE_URL}/data"


def _clean_callsign(value: str | None) -> str:
    """Return a URL-safe aircraft callsign token, or an empty string."""
    return re.sub(r"[^A-Z0-9]", "", str(value or "").strip().upper())[:24]


def _clean_icao24(value: str | None) -> str:
    """Return a normalized six-character ICAO24 address, or an empty string."""
    raw = str(value or "").strip().lower()
    return raw if re.fullmatch(r"[0-9a-f]{6}", raw) else ""


def adsb_fi_url(*, callsign: str | None = None, icao24: str | None = None) -> str | None:
    """Build an unfiltered `globe.adsb.fi` tracking URL for an aircraft.

    Prefers exact ICAO24 hex (`?icao=<hex>`) so private/blocked business jets
    (`GLEX`, LADD/PIA, military, hex-only frames) always resolve directly.
    Falls back to `?find_callsign=<CALLSIGN>` when only a callsign is known
    (e.g. historical `/next60` schedule forecasts).
    """
    clean_icao = _clean_icao24(icao24)
    if clean_icao:
        return f"{ADSB_FI_GLOBE_URL}/?icao={clean_icao}"
    clean_callsign = _clean_callsign(callsign)
    if clean_callsign:
        if re.fullmatch(r"[0-9A-F]{6}", clean_callsign):
            return f"{ADSB_FI_GLOBE_URL}/?icao={clean_callsign.lower()}"
        return f"{ADSB_FI_GLOBE_URL}/?find_callsign={quote(clean_callsign, safe='')}"
    return None


def adsb_lol_url(*, callsign: str | None = None, icao24: str | None = None) -> str | None:
    """Build an unfiltered `globe.adsb.lol` web tracking URL for an aircraft."""
    clean_icao = _clean_icao24(icao24)
    if clean_icao:
        return f"{ADSB_LOL_GLOBE_URL}/?icao={clean_icao}"
    clean_callsign = _clean_callsign(callsign)
    if clean_callsign:
        if re.fullmatch(r"[0-9A-F]{6}", clean_callsign):
            return f"{ADSB_LOL_GLOBE_URL}/?icao={clean_callsign.lower()}"
        return f"{ADSB_LOL_GLOBE_URL}/?find_callsign={quote(clean_callsign, safe='')}"
    return None


def flightradar24_url(
    *,
    callsign: str | None = None,
    icao24: str | None = None,
    registration: str | None = None,
) -> str | None:
    """Build a Flightradar24 Universal Link (opens the FR24 mobile app directly to the flight, or web on desktop)."""
    clean_icao = _clean_icao24(icao24)
    clean_callsign = _clean_callsign(callsign)
    if clean_callsign and clean_callsign.lower() != clean_icao:
        return f"{FLIGHTRADAR24_BASE_URL}/{quote(clean_callsign, safe='')}"
    clean_reg = re.sub(r"[^A-Z0-9-]", "", str(registration or "").strip().upper())[:20]
    if clean_reg:
        return f"{FLIGHTRADAR24_DATA_URL}/aircraft/{quote(clean_reg, safe='-')}"
    if clean_icao:
        return FLIGHTRADAR24_DATA_URL
    return None
