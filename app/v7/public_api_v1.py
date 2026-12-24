"""Plane Alerts Public No-Auth Developer API (`/api/v1/*`) with Generous Per-IP Rate Limits.

Designed to be exposed at `api.planealerts.xtenrore.com` and `planealerts.xtenrore.com/api/v1`.
Requires zero account or API key — limits are tracked strictly per client IP with generous
burst and daily allowances.
"""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import asdict
from datetime import datetime, timezone
import logging
import threading
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from app.aircraft.airframe_age import get_cached_airframe, resolve_aircraft_age_years
from app.intelligence.solar_conditions import cached_cloud_cover_pct, evaluate_spotting_conditions
from app.intelligence.trajectory import haversine_km
from app.v7.db import v7_db
from app.v7.rarity import infer_category
from app.v7.security import client_ip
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
    ip = client_ip(request)
    status_info = public_rate_limiter.check_and_consume(ip)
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


@router.get("/stats")
async def public_api_stats(
    _rl: dict[str, Any] = Depends(enforce_public_rate_limit),
) -> dict[str, Any]:
    from app.v7.node_routes import public_local_hosters_leaderboard

    lb = await public_local_hosters_leaderboard(sort="score", limit=10)
    return {
        "version": APP_VERSION,
        "summary": lb["summary"],
        "top_nodes": lb["leaders"][:5],
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/visibility")
async def public_api_visibility(
    lat: float = Query(..., ge=-90.0, le=90.0),
    lon: float = Query(..., ge=-180.0, le=180.0),
    _rl: dict[str, Any] = Depends(enforce_public_rate_limit),
) -> dict[str, Any]:
    cloud = cached_cloud_cover_pct(lat, lon)
    assessment = evaluate_spotting_conditions(lat, lon, cloud_cover_pct=cloud)
    return {
        "latitude": lat,
        "longitude": lon,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        **assessment.to_dict(),
    }


@router.get("/overhead")
async def public_api_overhead(
    lat: float = Query(..., ge=-90.0, le=90.0),
    lon: float = Query(..., ge=-180.0, le=180.0),
    radius_km: float = Query(default=25.0, ge=1.0, le=150.0),
    _rl: dict[str, Any] = Depends(enforce_public_rate_limit),
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    try:
        from app.intelligence.next60_engine_v61 import recent_live_aircraft

        for acs in (recent_live_aircraft(),):
            for ac in acs:
                icao = str(getattr(ac, "icao24", "") or "").strip().upper()
                if not icao or icao in seen:
                    continue
                ac_lat = getattr(ac, "latitude", None)
                ac_lon = getattr(ac, "longitude", None)
                if ac_lat is None or ac_lon is None:
                    continue
                dist = haversine_km(lat, lon, float(ac_lat), float(ac_lon))
                if dist > radius_km:
                    continue
                seen.add(icao)
                alt_m = getattr(ac, "altitude", None)
                alt_ft = int(round(float(alt_m) * 3.28084)) if alt_m is not None else None
                ac_type = str(getattr(ac, "aircraft_type", "") or "").strip().upper()
                rows.append(
                    {
                        "icao_hex": icao,
                        "callsign": str(getattr(ac, "callsign", "") or "").strip().upper(),
                        "aircraft_type": ac_type,
                        "category": infer_category(ac_type) if ac_type else "Commercial",
                        "distance_km": round(dist, 2),
                        "altitude_ft": alt_ft,
                        "ground_speed_kt": getattr(ac, "ground_speed", None),
                        "heading_deg": getattr(ac, "heading", None),
                        "age_years": resolve_aircraft_age_years(ac),
                    }
                )
    except Exception:
        rows = []

    rows.sort(key=lambda r: r["distance_km"])
    return {
        "latitude": lat,
        "longitude": lon,
        "radius_km": radius_km,
        "count": len(rows[:50]),
        "aircraft": rows[:50],
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


_FORECAST_TTL_S = 30.0
_FORECAST_CACHE_MAX = 256
_forecasts: dict[tuple[float, float, float], tuple[float, asyncio.Task[list[dict[str, Any]]]]] = {}
_forecast_slots = asyncio.Semaphore(2)


async def _compute_forecast(lat: float, lon: float, radius_km: float, now: datetime) -> list[dict[str, Any]]:
    from app.intelligence.next60_engine_v61 import build_next60_engine_docs_for_location

    async with _forecast_slots:
        try:
            return await asyncio.wait_for(
                build_next60_engine_docs_for_location(
                    ulat=lat,
                    ulon=lon,
                    radius=radius_km,
                    prefs={"selected_categories": ["All Aircraft"], "custom_aircraft": [], "disabled_types": []},
                    now=now,
                ),
                timeout=20.0,
            )
        except Exception:
            logger.warning("public_next60_failed", exc_info=True)
            return []


async def _shared_forecast(lat: float, lon: float, radius_km: float, now: datetime) -> list[dict[str, Any]]:
    """One forecast per place for 30 seconds, however many callers ask, and two at a time overall."""
    key = (round(lat, 3), round(lon, 3), round(radius_km, 1))
    clock = time.monotonic()
    loop = asyncio.get_running_loop()
    entry = _forecasts.get(key)
    if entry is None or entry[0] <= clock or entry[1].get_loop() is not loop:
        for stale in [k for k, v in _forecasts.items() if v[0] <= clock and v[1].done()]:
            del _forecasts[stale]
        if len(_forecasts) >= _FORECAST_CACHE_MAX:
            raise HTTPException(status_code=503, detail="Too many forecasts are running. Try again shortly.", headers={"Retry-After": "10"})
        entry = (clock + _FORECAST_TTL_S, loop.create_task(_compute_forecast(lat, lon, radius_km, now)))
        _forecasts[key] = entry
    # A caller that hangs up must not cancel the work the others are waiting for.
    return await asyncio.shield(entry[1])


@router.get("/next60")
async def public_api_next60(
    lat: float = Query(..., ge=-90.0, le=90.0),
    lon: float = Query(..., ge=-180.0, le=180.0),
    radius_km: float = Query(default=20.0, ge=2.0, le=100.0),
    _rl: dict[str, Any] = Depends(enforce_public_rate_limit),
) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    docs = await _shared_forecast(lat, lon, radius_km, now)

    rows = []
    for doc in docs:
        cpa_at = doc.get("predicted_cpa_at")
        if not isinstance(cpa_at, datetime):
            continue
        cpa_utc = cpa_at.replace(tzinfo=timezone.utc) if cpa_at.tzinfo is None else cpa_at.astimezone(timezone.utc)
        eta_s = (cpa_utc - now).total_seconds()
        if eta_s <= 0 or eta_s > 3600:
            continue
        rows.append(
            {
                "callsign": str(doc.get("callsign") or doc.get("aircraft_icao24") or "").upper(),
                "icao_hex": str(doc.get("aircraft_icao24") or "").upper(),
                "aircraft_type": str(doc.get("aircraft_type") or "").upper(),
                "eta_seconds": int(round(eta_s)),
                "closest_km": doc.get("predicted_closest_km"),
                "confidence": doc.get("confidence") or "Low",
                "source": doc.get("source") or "history",
                "predicted_cpa_at": cpa_utc.isoformat(),
            }
        )
    rows.sort(key=lambda r: r["eta_seconds"])
    return {
        "latitude": lat,
        "longitude": lon,
        "radius_km": radius_km,
        "count": len(rows[:30]),
        "rows": rows[:30],
        "generated_at": now.isoformat(),
    }


@router.get("/aircraft/{icao_hex}")
async def public_api_aircraft(
    icao_hex: str,
    _rl: dict[str, Any] = Depends(enforce_public_rate_limit),
) -> dict[str, Any]:
    clean = icao_hex.strip().upper()
    if len(clean) != 6 or any(ch not in "0123456789ABCDEF" for ch in clean):
        raise HTTPException(status_code=400, detail="icao_hex must be a 6-character hex code.")
    cached = get_cached_airframe(clean)
    recent_pass = await v7_db.afetch_one(
        """
        SELECT callsign, registration, aircraft_type, operator, category, rarity_score, spotted_at_utc
        FROM spotted_passes WHERE UPPER(icao_hex) = ? ORDER BY spotted_at_utc DESC LIMIT 1
        """,
        (clean,),
    )
    ac_type = (cached or {}).get("aircraft_type") or (recent_pass or {}).get("aircraft_type") or ""
    built_year = (cached or {}).get("built_year")
    age_years = round(max(0.0, datetime.now(timezone.utc).year - int(built_year)), 1) if built_year else None
    return {
        "icao_hex": clean,
        "registration": (cached or {}).get("registration") or (recent_pass or {}).get("registration") or "",
        "aircraft_type": ac_type,
        "category": infer_category(ac_type) if ac_type else ((recent_pass or {}).get("category") or ""),
        "operator": (cached or {}).get("operator_icao") or (recent_pass or {}).get("operator") or "",
        "manufacturer": (cached or {}).get("manufacturer") or "",
        "built_year": built_year,
        "age_years": age_years,
        "last_spotted": recent_pass,
    }


async def _lookup_route(callsign: str) -> dict[str, Any] | None:
    """Route of a flight that is in the air near a watched place, or one looked up recently."""
    from app.intelligence.next60_engine_v61 import recent_live_aircraft
    from app.intelligence.route_history import route_history_service

    live = next(
        (ac for ac in recent_live_aircraft() if str(getattr(ac, "callsign", "") or "").strip().upper() == callsign), None
    )
    info = await route_history_service.resolve_route(live) if live is not None else route_history_service.cached_route(callsign)
    if info is None or (info.origin is None and info.destination is None):
        return None
    return {
        "origin": asdict(info.origin) if info.origin else None,
        "destination": asdict(info.destination) if info.destination else None,
        "plausible": info.plausible,
    }


@router.get("/routes/{callsign}")
async def public_api_route(
    callsign: str,
    _rl: dict[str, Any] = Depends(enforce_public_rate_limit),
) -> dict[str, Any]:
    clean = callsign.strip().upper()[:16]
    if not clean:
        raise HTTPException(status_code=400, detail="Callsign is required.")
    route_info: dict[str, Any] | None = None
    try:
        route_info = await asyncio.wait_for(_lookup_route(clean), timeout=6.0)
    except Exception:
        logger.warning("public_route_lookup_failed callsign=%s", clean, exc_info=True)
    return {
        "callsign": clean,
        "found": bool(route_info),
        "route": route_info,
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
      <div class="card"><div class="ep">GET /api/v1/stats</div><p class="desc">Live community + server spotting totals and rare catch counts.</p></div>
      <div class="card"><div class="ep">GET /api/v1/overhead?lat=0&amp;lon=0&amp;radius_km=25</div><p class="desc">Real-time cached aircraft overhead with distance, altitude, category, and age.</p></div>
      <div class="card"><div class="ep">GET /api/v1/next60?lat=0&amp;lon=0&amp;radius_km=20</div><p class="desc">Live + corridor Next 60 minute pass forecast for any coordinates.</p></div>
      <div class="card"><div class="ep">GET /api/v1/aircraft/{icao_hex}</div><p class="desc">Airframe type, operator, manufacture year, age, and latest spotted pass.</p></div>
      <div class="card"><div class="ep">GET /api/v1/visibility?lat=0&amp;lon=0</div><p class="desc">Deterministic NOAA solar elevation (daylight/twilight/night) + cloud cover assessment.</p></div>
      <div class="card"><div class="ep">GET /api/v1/routes/{callsign}</div><p class="desc">Historical flight route lookup via the Route History Oracle.</p></div>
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
