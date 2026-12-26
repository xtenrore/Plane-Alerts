"""Plane Alerts Public No-Auth Developer API (`/api/v1/*`) with Generous Per-IP Rate Limits.

Designed to be exposed at `api.planealerts.xtenrore.com` and `planealerts.xtenrore.com/api/v1`.
Requires zero account or API key — limits are tracked strictly per client IP with generous
burst and daily allowances.

No answer here may tell where a user lives, neither by what it says nor by being there at all. So nothing is read
that exists because of a user: not the pictures the alert loop takes, not recorded tracks or passes, not weather or
airframes that were looked up for somebody. What is asked for here is looked up for the asker, once for everybody
who asks the same, and kept apart from the rest.
"""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import asdict
from datetime import datetime, timezone
import logging
import threading
import time
from types import SimpleNamespace
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from app.aircraft.airframe_age import parse_built_year, resolve_aircraft_age_years
from app.aircraft.providers import DailyAllowance, get_http_client
from app.intelligence.next60_desk import Desk, NotNow
from app.intelligence.solar_conditions import evaluate_spotting_conditions
from app.intelligence.trajectory import haversine_km
from app.storage_pressure import extras_paused
from app.v7.rarity import infer_category
from app.v7.security import client_network
from app.version import VERSION as APP_VERSION

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["public-api-v1"])

# Generous public per-IP limits (no account required)
PUBLIC_API_LIMIT_PER_MINUTE = 120
PUBLIC_API_LIMIT_PER_DAY = 5000


class PublicIPRateLimiter:
    """Thread-safe sliding-window per-IP rate limiter (1-minute + 24-hour buckets)."""

    def __init__(
        self,
        *,
        per_minute: int = PUBLIC_API_LIMIT_PER_MINUTE,
        per_day: int = PUBLIC_API_LIMIT_PER_DAY,
    ) -> None:
        self.per_minute = int(per_minute)
        self.per_day = int(per_day)
        self._lock = threading.Lock()
        self._minute_hits: dict[str, deque[float]] = {}
        self._day_hits: dict[str, deque[float]] = {}
        self._last_sweep = 0.0

    def reset(self) -> None:
        with self._lock:
            self._minute_hits.clear()
            self._day_hits.clear()

    def check_and_consume(self, ip: str, *, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        key = (ip or "unknown").strip()[:64]
        with self._lock:
            if len(self._day_hits) > 20_000 and ts - self._last_sweep >= 60.0:
                # Forget only addresses that have been idle; clearing everyone reset all quotas.
                self._last_sweep = ts
                for hits, window in ((self._minute_hits, 60.0), (self._day_hits, 86400.0)):
                    for idle in [k for k, q in hits.items() if not q or q[-1] <= ts - window]:
                        del hits[idle]

            mq = self._minute_hits.setdefault(key, deque())
            dq = self._day_hits.setdefault(key, deque())

            min_cutoff = ts - 60.0
            day_cutoff = ts - 86400.0
            while mq and mq[0] <= min_cutoff:
                mq.popleft()
            while dq and dq[0] <= day_cutoff:
                dq.popleft()

            if len(mq) >= self.per_minute:
                retry_after = max(1, int(round(60.0 - (ts - mq[0]))))
                return {
                    "allowed": False,
                    "retry_after": retry_after,
                    "limit_minute": self.per_minute,
                    "remaining_minute": 0,
                    "limit_day": self.per_day,
                    "remaining_day": max(0, self.per_day - len(dq)),
                    "reset_epoch": int(ts + retry_after),
                    "reason": "minute_limit_exceeded",
                }
            if len(dq) >= self.per_day:
                retry_after = max(1, int(round(86400.0 - (ts - dq[0]))))
                return {
                    "allowed": False,
                    "retry_after": retry_after,
                    "limit_minute": self.per_minute,
                    "remaining_minute": max(0, self.per_minute - len(mq)),
                    "limit_day": self.per_day,
                    "remaining_day": 0,
                    "reset_epoch": int(ts + retry_after),
                    "reason": "daily_limit_exceeded",
                }

            mq.append(ts)
            dq.append(ts)
            return {
                "allowed": True,
                "retry_after": 0,
                "limit_minute": self.per_minute,
                "remaining_minute": max(0, self.per_minute - len(mq)),
                "limit_day": self.per_day,
                "remaining_day": max(0, self.per_day - len(dq)),
                "reset_epoch": int(ts + 60),
                "reason": "ok",
            }


public_rate_limiter = PublicIPRateLimiter()


def enforce_public_rate_limit(request: Request, response: Response) -> dict[str, Any]:
    status_info = public_rate_limiter.check_and_consume(client_network(request))
    headers = {
        "X-RateLimit-Limit-Minute": str(status_info["limit_minute"]),
        "X-RateLimit-Remaining-Minute": str(status_info["remaining_minute"]),
        "X-RateLimit-Limit-Day": str(status_info["limit_day"]),
        "X-RateLimit-Remaining-Day": str(status_info["remaining_day"]),
        "X-RateLimit-Reset": str(status_info["reset_epoch"]),
    }
    for k, v in headers.items():
        response.headers[k] = v
    if not status_info["allowed"]:
        headers["Retry-After"] = str(status_info["retry_after"])
        raise HTTPException(
            status_code=429,
            detail={
                "error": "rate_limit_exceeded",
                "reason": status_info["reason"],
                "retry_after_seconds": status_info["retry_after"],
                "limits": {
                    "per_minute": status_info["limit_minute"],
                    "per_day": status_info["limit_day"],
                },
            },
            headers=headers,
        )
    return status_info


def _for_everybody(response: Response, seconds: int) -> None:
    """Caches on the way may keep this answer for a moment, so what is meant for one caller only stays out of it."""
    for name in [name for name in response.headers if name.lower().startswith("x-ratelimit-")]:
        del response.headers[name]
    response.headers["Cache-Control"] = f"public, max-age={seconds}"


@router.get("/health")
async def public_api_health(
    _rl: dict[str, Any] = Depends(enforce_public_rate_limit),
) -> dict[str, Any]:
    return {
        "ok": True,
        "service": "Plane Alerts Public API",
        "version": APP_VERSION,
        "auth_required": False,
        "rate_limits": {
            "per_minute": public_rate_limiter.per_minute,
            "per_day": public_rate_limiter.per_day,
        },
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/limits")
async def public_api_limits(
    rl: dict[str, Any] = Depends(enforce_public_rate_limit),
) -> dict[str, Any]:
    return {
        "auth_required": False,
        "limit_per_minute": rl["limit_minute"],
        "remaining_this_minute": rl["remaining_minute"],
        "limit_per_day": rl["limit_day"],
        "remaining_today": rl["remaining_day"],
        "reset_epoch": rl["reset_epoch"],
    }


# The totals grow with every alert somebody gets. Counted once an hour, they do not give away when that was.
_totals = Desk("public-totals", at_once=1, in_line=1, fresh_s=3600.0, usable_s=86400.0, kept=1)
_forecasts = Desk("public-next60", at_once=1, in_line=6, fresh_s=30.0, usable_s=90.0)
_airframes = Desk("public-airframes", at_once=2, in_line=10, fresh_s=86400.0, usable_s=7 * 86400.0, kept=4096)
_routes = Desk("public-routes", at_once=2, in_line=4, fresh_s=900.0, usable_s=86400.0, kept=4096)
_airframe_allowance, _route_allowance = DailyAllowance(2000), DailyAllowance(2000)


async def _ask_register(url: str, allowance: DailyAllowance) -> dict[str, Any]:
    """The answer of a free public register, or an empty one when it does not know. ``NotNow`` when it does not answer."""
    wait_s = allowance.wait_s()
    if wait_s > 0.0:
        raise NotNow("Too many of these have been looked up.", wait_s)
    allowance.left -= 1.0
    try:
        answer = await (await get_http_client()).get(url, timeout=4.0)
        if answer.status_code == 404:
            return {}
        answer.raise_for_status()
        found = answer.json()
    except Exception as exc:
        logger.warning("public_register_failed host=%s error=%s", url.split("/")[2], type(exc).__name__)
        raise NotNow("The public register does not answer.", 30.0) from None
    return found if isinstance(found, dict) else {}


async def _count_totals() -> dict[str, Any]:
    from app.v7.node_routes import public_local_hosters_leaderboard

    lb = await public_local_hosters_leaderboard(sort="score", limit=10)
    return {
        "version": APP_VERSION,
        "summary": lb["summary"],
        "top_nodes": lb["leaders"][:5],
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/stats")
async def public_api_stats(
    response: Response,
    _rl: dict[str, Any] = Depends(enforce_public_rate_limit),
) -> dict[str, Any]:
    totals = await _totals.get("totals", _count_totals)
    _for_everybody(response, 600)
    return totals


@router.get("/visibility")
async def public_api_visibility(
    response: Response,
    lat: float = Query(..., ge=-90.0, le=90.0),
    lon: float = Query(..., ge=-180.0, le=180.0),
    _rl: dict[str, Any] = Depends(enforce_public_rate_limit),
) -> dict[str, Any]:
    # Clouds are only known where a user lives, so they are not mentioned here.
    assessment = evaluate_spotting_conditions(lat, lon)
    _for_everybody(response, 60)
    return {
        "latitude": lat,
        "longitude": lon,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        **assessment.to_dict(),
    }


@router.get("/overhead")
async def public_api_overhead(
    response: Response,
    lat: float = Query(..., ge=-90.0, le=90.0),
    lon: float = Query(..., ge=-180.0, le=180.0),
    radius_km: float = Query(default=25.0, ge=1.0, le=150.0),
    _rl: dict[str, Any] = Depends(enforce_public_rate_limit),
) -> dict[str, Any]:
    from app.intelligence.next60_public_sky import public_picture

    aircraft = await public_picture(lat, lon, radius_km)
    near = sorted(((haversine_km(lat, lon, ac.latitude, ac.longitude), ac) for ac in aircraft), key=lambda row: row[0])
    rows = [_overhead_row(km, ac) for km, ac in near[:50] if km <= radius_km]
    _for_everybody(response, 10)
    return {
        "latitude": lat,
        "longitude": lon,
        "radius_km": radius_km,
        "count": len(rows),
        "aircraft": rows,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def _overhead_row(km: float, ac: Any) -> dict[str, Any]:
    kind = "" if ac.aircraft_type == "UNKNOWN" else ac.aircraft_type
    return {
        "icao_hex": ac.icao24.upper(),
        "callsign": ac.callsign.strip().upper(),
        "aircraft_type": kind,
        "category": infer_category(kind) if kind else "Commercial",
        "distance_km": round(km, 2),
        "altitude_ft": int(round(ac.altitude * 3.28084)) if ac.altitude is not None else None,
        "ground_speed_kt": round(ac.ground_speed, 1) if ac.ground_speed is not None else None,
        "heading_deg": ac.heading,
        "age_years": resolve_aircraft_age_years(SimpleNamespace(built_year=ac.built_year)),
    }


async def _forecast(lat: float, lon: float, radius_km: float) -> list[dict[str, Any]]:
    from app.intelligence import next60_engine_v61 as engine

    if extras_paused():
        raise NotNow("The server is busy with alerts.", 60.0)
    try:
        async with asyncio.timeout(20.0):
            return await engine.build_next60_engine_docs_for_location(
                ulat=lat, ulon=lon, radius=radius_km, prefs=engine.EVERYTHING, now=datetime.now(timezone.utc), public=True
            )
    except TimeoutError:
        raise NotNow("The forecast took too long.", 30.0) from None


async def _shared_forecast(lat: float, lon: float, radius_km: float) -> list[dict[str, Any]]:
    """One forecast per place, however many callers ask, and only a few places at a time."""
    place = round(lat, 3), round(lon, 3), round(radius_km, 1)
    return await _forecasts.get(place, lambda: _forecast(*place))


@router.get("/next60")
async def public_api_next60(
    response: Response,
    lat: float = Query(..., ge=-90.0, le=90.0),
    lon: float = Query(..., ge=-180.0, le=180.0),
    radius_km: float = Query(default=20.0, ge=2.0, le=100.0),
    _rl: dict[str, Any] = Depends(enforce_public_rate_limit),
) -> dict[str, Any]:
    docs = await _shared_forecast(lat, lon, radius_km)
    now = datetime.now(timezone.utc)
    rows = [row for doc in docs if 0 < (row := _forecast_row(doc, now))["eta_seconds"] <= 3600]
    rows.sort(key=lambda r: r["eta_seconds"])
    _for_everybody(response, 20)
    return {
        "latitude": lat,
        "longitude": lon,
        "radius_km": radius_km,
        "count": len(rows),
        "rows": rows,
        "generated_at": now.isoformat(),
    }


def _forecast_row(doc: dict[str, Any], now: datetime) -> dict[str, Any]:
    passes_at = doc["predicted_cpa_at"].astimezone(timezone.utc)
    return {
        "callsign": str(doc.get("callsign") or doc.get("aircraft_icao24") or "").upper(),
        "icao_hex": str(doc.get("aircraft_icao24") or "").upper(),
        "aircraft_type": str(doc.get("aircraft_type") or "").upper(),
        "eta_seconds": int(round((passes_at - now).total_seconds())),
        "closest_km": doc.get("predicted_closest_km"),
        "confidence": doc.get("confidence") or "Low",
        "source": doc.get("source") or "history",
        "predicted_cpa_at": passes_at.isoformat(),
    }


@router.get("/aircraft/{icao_hex}")
async def public_api_aircraft(
    icao_hex: str,
    response: Response,
    _rl: dict[str, Any] = Depends(enforce_public_rate_limit),
) -> dict[str, Any]:
    clean = icao_hex.strip().upper()
    if len(clean) != 6 or any(ch not in "0123456789ABCDEF" for ch in clean):
        raise HTTPException(status_code=400, detail="icao_hex must be a 6-character hex code.")
    # Not a word about where or whether a user has seen it: with public tracks at hand that would point to their home.
    found = await _airframes.get(clean, lambda: _ask_register(f"https://hexdb.io/api/v1/aircraft/{clean.lower()}", _airframe_allowance))
    kind = str(found.get("ICAOTypeCode") or "").strip().upper()
    built_year = parse_built_year(found.get("Built")) or parse_built_year(found.get("FirstFlightDate")) or parse_built_year(found.get("Year"))
    _for_everybody(response, 3600)
    return {
        "icao_hex": clean,
        "registration": str(found.get("Registration") or "").strip().upper(),
        "aircraft_type": kind,
        "category": infer_category(kind) if kind else "",
        "operator": str(found.get("RegisteredOwners") or found.get("OperatorFlagCode") or "").strip(),
        "manufacturer": str(found.get("Manufacturer") or "").strip(),
        "built_year": built_year,
        "age_years": round(max(0.0, datetime.now(timezone.utc).year - built_year), 1) if built_year else None,
    }


async def _look_up_route(callsign: str) -> dict[str, Any] | None:
    from app.intelligence.route_guard import _route_from_adsbdb

    route = _route_from_adsbdb(callsign, await _ask_register(f"https://api.adsbdb.com/v0/callsign/{callsign}", _route_allowance))
    if route is None or (route.origin is None and route.destination is None):
        return None
    return {
        "origin": asdict(route.origin) if route.origin else None,
        "destination": asdict(route.destination) if route.destination else None,
    }


@router.get("/routes/{callsign}")
async def public_api_route(
    callsign: str,
    response: Response,
    _rl: dict[str, Any] = Depends(enforce_public_rate_limit),
) -> dict[str, Any]:
    clean = callsign.strip().upper()
    if not clean.isascii() or not clean.isalnum() or not 3 <= len(clean) <= 8:
        raise HTTPException(status_code=400, detail="callsign must have 3 to 8 letters and digits.")
    route = await _routes.get(clean, lambda: _look_up_route(clean))
    _for_everybody(response, 900)
    return {
        "callsign": clean,
        "found": route is not None,
        "route": route,
    }


_API_DOCS_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>Plane Alerts Public API v1</title>
  <style>
    :root { --bg:#09090b; --card:#11131a; --border:#232736; --text:#f4f4f8; --muted:#9aa3b8; --accent:#7c6cff; --cyan:#38bdf8; }
    * { box-sizing:border-box; }
    body { margin:0; font-family:ui-sans-serif,system-ui,-apple-system,sans-serif; background:var(--bg); color:var(--text); line-height:1.55; }
    .wrap { max-width:920px; margin:0 auto; padding:48px 20px 80px; }
    .pill { display:inline-block; padding:4px 10px; border-radius:999px; border:1px solid rgba(124,108,255,.45); background:rgba(124,108,255,.12); color:#c4bcff; font-size:12px; font-family:ui-monospace,monospace; }
    h1 { font-size:34px; margin:14px 0 8px; letter-spacing:-0.02em; }
    p.lead { color:var(--muted); margin:0 0 28px; max-width:680px; }
    .grid { display:grid; gap:14px; }
    .card { background:var(--card); border:1px solid var(--border); border-radius:14px; padding:18px 20px; }
    .ep { font-family:ui-monospace,monospace; font-size:14px; color:var(--cyan); font-weight:600; }
    .desc { color:var(--muted); font-size:14px; margin:6px 0 0; }
    pre { background:#06070a; border:1px solid var(--border); border-radius:10px; padding:12px 14px; overflow-x:auto; font-size:12.5px; color:#d8e3f4; margin:10px 0 0; }
  </style>
</head>
<body>
  <div class="wrap">
    <span class="pill">NO ACCOUNT REQUIRED · 120 REQ/MIN · 5,000 REQ/DAY PER IP</span>
    <h1>Plane Alerts Public API v1</h1>
    <p class="lead">Aircraft overhead, Next 60 forecasts, sky conditions, airframe details and spotting statistics. No key or account needed.</p>
    <div class="grid">
      <div class="card"><div class="ep">GET /api/v1/health</div><p class="desc">Service status, active version, and rate-limit policy.</p></div>
      <div class="card"><div class="ep">GET /api/v1/limits</div><p class="desc">Inspect your IP's live remaining per-minute and daily quota.</p></div>
      <div class="card"><div class="ep">GET /api/v1/stats</div><p class="desc">Community and server spotting totals, counted once an hour.</p></div>
      <div class="card"><div class="ep">GET /api/v1/overhead?lat=0&amp;lon=0&amp;radius_km=25</div><p class="desc">Aircraft around any point right now, with distance, altitude, category and age.</p></div>
      <div class="card"><div class="ep">GET /api/v1/next60?lat=0&amp;lon=0&amp;radius_km=20</div><p class="desc">Aircraft expected to pass any point within the next 60 minutes.</p></div>
      <div class="card"><div class="ep">GET /api/v1/aircraft/{icao_hex}</div><p class="desc">Airframe type, operator, manufacturer and age from the public register.</p></div>
      <div class="card"><div class="ep">GET /api/v1/visibility?lat=0&amp;lon=0</div><p class="desc">Sun height and light (daylight, twilight or night) at any point.</p></div>
      <div class="card"><div class="ep">GET /api/v1/routes/{callsign}</div><p class="desc">Where a flight comes from and where it goes.</p></div>
    </div>
  </div>
</body>
</html>
"""


@router.get("/docs", response_class=HTMLResponse)
async def public_api_docs_portal() -> Response:
    from app.v7.frontend_routes import has_built_frontend

    if has_built_frontend():
        return RedirectResponse("/developers", status_code=302)
    return HTMLResponse(content=_API_DOCS_HTML)
