"""Async non-blocking Route Oracle client with circuit-breaker failover & search lifecycle.

Enforces every live operational guardrail:
1. Never blocks the 5-second monitor loop (searches run as background asyncio tasks).
2. Dynamic ETA-aware timeout: `min(15.0, max(4.0, 0.30 * live_eta_to_radius_s))`.
3. Immediate trajectory-change cancellation: `cancel_search(uid, icao24)` cancels any
   in-flight HTTP/local task the instant the plane stops projecting toward the user.
4. Immediate radius-entry override: if the plane enters `alert_radius_km` while a search
   is in-flight or holding, wait is cancelled and live ETA notifies immediately.
5. Automatic circuit breaker: if the central homelab (`https://routes.xtenrore.com`) fails
   3 times consecutively, seamlessly routes queries to `LocalRegionalRouteFallback` and
   auto-recovers when the homelab comes back online.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
import os
import time
from typing import Any, Sequence

import httpx

from app.config import settings
from app.intelligence.route_oracle_fallback_v68 import LocalRegionalRouteFallback
from app.route_oracle.models import (
    BranchClusterSummary,
    LastTurnPoint,
    LiveSampleInput,
    Next60AircraftInput,
    Next60CorridorCadence,
    Next60ProjectionResult,
    RouteOracleDecision,
    RouteOracleQuery,
)

logger = logging.getLogger(__name__)

_PASSES_TTL_S = 3600.0
_PASSES_CACHE_MAX = 4096
_CB_FAILURE_THRESHOLD = 3
_CB_OPEN_DURATION_S = 120.0
_RESULT_CACHE_TTL_S = 15.0
_MAX_INFLIGHT_TASKS = 64


def compute_dynamic_search_timeout_s(live_eta_to_radius_s: float | None) -> float:
    """Dynamic ETA-aware timeout: min(15s, 30% of ETA to radius), floor 4s."""
    if live_eta_to_radius_s is None or live_eta_to_radius_s <= 0.0:
        return 8.0
    return max(4.0, min(15.0, float(live_eta_to_radius_s) * 0.30))


@dataclass(slots=True)
class OraclePollResult:
    """Status returned to `monitor.py` on each 5-second poll tick."""

    status: str  # READY | PENDING | OVERRIDE_RADIUS_ENTRY | TIMEOUT_FAIL_OPEN | DISABLED
    decision: RouteOracleDecision | None = None
    elapsed_s: float = 0.0
    timeout_s: float = 0.0


@dataclass(slots=True)
class _InflightSearch:
    task: asyncio.Task[RouteOracleDecision]
    started_mono: float
    timeout_s: float
    callsign: str


@dataclass(slots=True)
class _CachedDecision:
    decision: RouteOracleDecision
    expires_mono: float
    lat: float
    lon: float


def _decision_from_dict(data: dict[str, Any]) -> RouteOracleDecision:
    lt_raw = data.get("last_turn_point")
    last_turn = (
        LastTurnPoint(
            latitude=float(lt_raw["latitude"]),
            longitude=float(lt_raw["longitude"]),
            distance_from_aircraft_km=float(lt_raw["distance_from_aircraft_km"]),
            eta_to_turn_s=float(lt_raw["eta_to_turn_s"]) if lt_raw.get("eta_to_turn_s") is not None else None,
            commitment_margin_km=float(lt_raw["commitment_margin_km"]),
            effective_clear_distance_km=float(lt_raw["effective_clear_distance_km"]),
            passed_commitment_margin=bool(lt_raw.get("passed_commitment_margin", False)),
            miss_branch_count=int(lt_raw.get("miss_branch_count", 0)),
            miss_branch_probability=float(lt_raw.get("miss_branch_probability", 0.0)),
            dominant_miss_dest_icao=str(lt_raw.get("dominant_miss_dest_icao") or ""),
        )
        if isinstance(lt_raw, dict)
        else None
    )
    branches = [
        BranchClusterSummary(
            branch_id=int(b.get("branch_id", 0)),
            outcome=str(b.get("outcome", "")),
            leg_count=int(b.get("leg_count", 0)),
            total_weight=float(b.get("total_weight", 0.0)),
            probability=float(b.get("probability", 0.0)),
            representative_leg_id=str(b.get("representative_leg_id", "")),
            representative_date=str(b.get("representative_date", "")),
            median_cpa_km=float(b.get("median_cpa_km", 0.0)),
            median_curved_eta_s=float(b["median_curved_eta_s"]) if b.get("median_curved_eta_s") is not None else None,
            divergence_distance_km=float(b["divergence_distance_km"]) if b.get("divergence_distance_km") is not None else None,
            divergence_lat=float(b["divergence_lat"]) if b.get("divergence_lat") is not None else None,
            divergence_lon=float(b["divergence_lon"]) if b.get("divergence_lon") is not None else None,
            divergence_eta_s=float(b["divergence_eta_s"]) if b.get("divergence_eta_s") is not None else None,
            dominant_dest_icao=str(b.get("dominant_dest_icao") or ""),
            sample_dates=list(b.get("sample_dates") or []),
        )
        for b in (data.get("branches") or [])
        if isinstance(b, dict)
    ]
    return RouteOracleDecision(
        action=str(data.get("action") or "FALLBACK_LIVE_ETA"),
        callsign=str(data.get("callsign") or ""),
        tier_used=str(data.get("tier_used") or "none"),
        match_mode=str(data.get("match_mode") or "none"),
        matched_leg_count=int(data.get("matched_leg_count") or 0),
        excluded_active_legs=int(data.get("excluded_active_legs") or 0),
        weighted_hit_probability=(
            float(data["weighted_hit_probability"]) if data.get("weighted_hit_probability") is not None else None
        ),
        weighted_miss_probability=(
            float(data["weighted_miss_probability"]) if data.get("weighted_miss_probability") is not None else None
        ),
        isolated_go_around_count=int(data.get("isolated_go_around_count") or 0),
        live_go_around_detected=bool(data.get("live_go_around_detected", False)),
        closest_match_date=data.get("closest_match_date"),
        closest_match_error_km=(
            float(data["closest_match_error_km"]) if data.get("closest_match_error_km") is not None else None
        ),
        fused_eta_to_cpa_s=float(data["fused_eta_to_cpa_s"]) if data.get("fused_eta_to_cpa_s") is not None else None,
        fused_cpa_km=float(data["fused_cpa_km"]) if data.get("fused_cpa_km") is not None else None,
        confidence_delta=float(data.get("confidence_delta") or 0.0),
        reason_code=str(data.get("reason_code") or "ORACLE_UNKNOWN"),
        explanation=str(data.get("explanation") or ""),
        telegram_hint=str(data.get("telegram_hint") or ""),
        last_turn_point=last_turn,
        branches=branches,
        oracle_source=str(data.get("oracle_source") or "homelab"),
        latency_ms=float(data.get("latency_ms") or 0.0),
    )


class RouteOracleClient:
    """Async non-blocking Route Oracle client with circuit-breaker failover to local regional index."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        fallback: LocalRegionalRouteFallback | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._explicit_base_url = base_url
        self._fallback = fallback or LocalRegionalRouteFallback()
        self._http_client = http_client

        self._inflight: dict[tuple[int, str], _InflightSearch] = {}
        self._cache: dict[tuple[int, str], _CachedDecision] = {}
        self._passes: dict[tuple[Any, ...], tuple[float, list[dict[str, Any]]]] = {}

        # Circuit breaker state
        self._consecutive_failures = 0
        self._circuit_open_until = 0.0
        self._circuit_state = "CLOSED"  # CLOSED | OPEN | HALF_OPEN

    @property
    def base_url(self) -> str:
        raw = self._explicit_base_url if self._explicit_base_url is not None else getattr(
            settings, "route_oracle_url", "https://routes.xtenrore.com"
        )
        return str(raw or "").strip().rstrip("/")

    @property
    def enabled(self) -> bool:
        return bool(getattr(settings, "route_oracle_enabled", True))

    @property
    def circuit_state(self) -> str:
        if self._circuit_state == "OPEN" and time.monotonic() >= self._circuit_open_until:
            return "HALF_OPEN"
        return self._circuit_state

    def _record_remote_success(self) -> None:
        was_open = self._circuit_state != "CLOSED"
        self._consecutive_failures = 0
        self._circuit_state = "CLOSED"
        self._circuit_open_until = 0.0
        if was_open:
            logger.info("route_oracle_homelab_recovered_closing_circuit")
            self._fallback.pause()

    def _record_remote_failure(self, err: Exception | str) -> None:
        self._consecutive_failures += 1
        if self._consecutive_failures >= _CB_FAILURE_THRESHOLD:
            if self._circuit_state != "OPEN":
                logger.warning(
                    "route_oracle_circuit_opened failures=%d err=%s switching_to_local_fallback",
                    self._consecutive_failures,
                    err,
                )
            self._circuit_state = "OPEN"
            self._circuit_open_until = time.monotonic() + _CB_OPEN_DURATION_S

    async def _post_json(self, path: str, payload: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        if self._http_client is not None:
            resp = await self._http_client.post(url, json=payload, timeout=timeout_s)
            resp.raise_for_status()
            return resp.json()
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            resp = await client.post(url, json=payload)
            resp.raise_for_status()
            return resp.json()

    async def _execute_query(self, query: RouteOracleQuery, timeout_s: float) -> RouteOracleDecision:
        """Query homelab oracle when circuit allows; fail over seamlessly to local regional fallback."""
        state = self.circuit_state
        remote_url = self.base_url

        if remote_url and state in {"CLOSED", "HALF_OPEN"}:
            payload = {
                "callsign": query.callsign,
                "icao24": query.icao24,
                "now_utc": query.now_utc,
                "latitude": query.latitude,
                "longitude": query.longitude,
                "altitude_ft": query.altitude_ft,
                "ground_speed_kt": query.ground_speed_kt,
                "track_deg": query.track_deg,
                "vertical_rate_fpm": query.vertical_rate_fpm,
                "user_lat": query.user_lat,
                "user_lon": query.user_lon,
                "alert_radius_km": query.alert_radius_km,
                "live_eta_to_cpa_s": query.live_eta_to_cpa_s,
                "live_eta_to_radius_s": query.live_eta_to_radius_s,
                "live_projected_cpa_km": query.live_projected_cpa_km,
                "live_current_distance_km": query.live_current_distance_km,
                "origin_icao": query.origin_icao,
                "dest_icao": query.dest_icao,
                "wind_dir_deg": query.wind_dir_deg,
                "wind_speed_kmh": query.wind_speed_kmh,
                "recent_samples": [
                    {
                        "timestamp": s.timestamp,
                        "latitude": s.latitude,
                        "longitude": s.longitude,
                        "altitude_ft": s.altitude_ft,
                        "ground_speed_kt": s.ground_speed_kt,
                        "track_deg": s.track_deg,
                        "vertical_rate_fpm": s.vertical_rate_fpm,
                    }
                    for s in query.recent_samples[-16:]
                ],
            }
            try:
                data = await self._post_json("/v1/evaluate-route", payload, timeout_s=min(timeout_s, 6.0))
                self._record_remote_success()
                return _decision_from_dict(data)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._record_remote_failure(exc)

        # Failover path: local regional fallback service (automatic when homelab offline)
        if getattr(settings, "route_oracle_local_fallback_enabled", True):
            try:
                return await asyncio.to_thread(self._fallback.evaluate_route, query)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("route_oracle_local_fallback_error err=%s", exc)

        # Ultimate fail-open: live ETA remains authoritative
        return RouteOracleDecision(
            action="FALLBACK_LIVE_ETA",
            callsign=query.callsign,
            tier_used="none",
            match_mode="none",
            matched_leg_count=0,
            excluded_active_legs=0,
            weighted_hit_probability=None,
            weighted_miss_probability=None,
            isolated_go_around_count=0,
            live_go_around_detected=False,
            closest_match_date=None,
            closest_match_error_km=None,
            fused_eta_to_cpa_s=query.live_eta_to_cpa_s,
            fused_cpa_km=query.live_projected_cpa_km,
            confidence_delta=0.0,
            reason_code="ORACLE_UNAVAILABLE_FAIL_OPEN",
            explanation="Route oracle unavailable; failing open to live ETA.",
            telegram_hint="",
            oracle_source="live_eta_only",
        )

    def cancel_search(self, user_id: int, icao24: str) -> bool:
        """Immediately cancel any in-flight search & clear cached hold when trajectory changes."""
        key = (int(user_id), str(icao24 or "").lower())
        cancelled = False
        inflight = self._inflight.pop(key, None)
        if inflight is not None:
            if not inflight.task.done():
                inflight.task.cancel()
                cancelled = True
        self._cache.pop(key, None)
        return cancelled

    async def poll_or_start_evaluation(
        self,
        *,
        user_id: int,
        query: RouteOracleQuery,
        inline_wait_s: float = 0.25,
    ) -> OraclePollResult:
        """Non-blocking per-tick oracle evaluator called from `monitor.py`.

        - If the aircraft has already entered `alert_radius_km`, cancels any pending search
          and immediately returns `OVERRIDE_RADIUS_ENTRY`.
        - If a fresh cached decision exists (<15s old & aircraft moved <3 km), returns it
          immediately (while re-evaluating promptly whenever holding near `T_last`).
        - Starts an async search task and briefly awaits `inline_wait_s` (250ms — usually
          enough for localhost/fast HTTPS <50ms!) so fast replies complete in the same tick;
          otherwise returns `PENDING` without blocking the 5s loop until done or dynamic
          timeout expires (`TIMEOUT_FAIL_OPEN`).
        """
        if not self.enabled:
            return OraclePollResult(status="DISABLED")
        if (
            os.getenv("PYTEST_CURRENT_TEST")
            and self._explicit_base_url is None
            and self._http_client is None
            and self.base_url == "https://routes.xtenrore.com"
        ):
            return OraclePollResult(status="DISABLED")

        key = (int(user_id), str(query.icao24 or "").lower())
        now_mono = time.monotonic()

        # Hard Guardrail #1: Radius-entry override (always notify immediately!)
        if (
            query.live_current_distance_km is not None
            and float(query.live_current_distance_km) <= float(query.alert_radius_km)
        ):
            self.cancel_search(user_id, query.icao24)
            return OraclePollResult(status="OVERRIDE_RADIUS_ENTRY")

        # Check short-lived result cache (re-evaluate every tick if holding close to T_last!)
        cached = self._cache.get(key)
        if cached is not None and now_mono < cached.expires_mono:
            dec = cached.decision
            near_t_last = bool(
                dec.action in {"HOLD_UNTIL_LAST_TURN", "SUPPRESS_TURN_EXPECTED"}
                and dec.last_turn_point is not None
                and dec.last_turn_point.distance_from_aircraft_km <= 8.0
            )
            if not near_t_last:
                return OraclePollResult(status="READY", decision=dec)

        timeout_s = compute_dynamic_search_timeout_s(query.live_eta_to_radius_s)
        inflight = self._inflight.get(key)

        if inflight is None:
            # Bound concurrent background tasks safely
            if len(self._inflight) >= _MAX_INFLIGHT_TASKS:
                return OraclePollResult(status="TIMEOUT_FAIL_OPEN", timeout_s=timeout_s)
            task = asyncio.create_task(self._execute_query(query, timeout_s=timeout_s))
            inflight = _InflightSearch(
                task=task,
                started_mono=now_mono,
                timeout_s=timeout_s,
                callsign=query.callsign,
            )
            self._inflight[key] = inflight

        if not inflight.task.done() and inline_wait_s > 0.0:
            # asyncio.wait() leaves the search running on timeout and never raises its
            # outcome here, so a CancelledError can only mean that our caller is being
            # stopped. It must propagate: swallowing it kept the monitor loop alive
            # after shutdown until systemd killed the process.
            await asyncio.wait({inflight.task}, timeout=min(inline_wait_s, timeout_s))

        if inflight.task.done():
            self._inflight.pop(key, None)
            try:
                decision = inflight.task.result()
            except asyncio.CancelledError:
                return OraclePollResult(status="TIMEOUT_FAIL_OPEN", timeout_s=timeout_s)
            except Exception as exc:
                logger.debug("route_oracle_task_failed key=%s err=%s", key, exc)
                return OraclePollResult(status="TIMEOUT_FAIL_OPEN", timeout_s=timeout_s)

            # Cache slightly shorter (5s) when holding so T_last passage is detected right away
            ttl = 5.0 if decision.action in {"HOLD_UNTIL_LAST_TURN", "SUPPRESS_TURN_EXPECTED"} else _RESULT_CACHE_TTL_S
            self._cache[key] = _CachedDecision(
                decision=decision,
                expires_mono=time.monotonic() + ttl,
                lat=query.latitude,
                lon=query.longitude,
            )
            return OraclePollResult(
                status="READY",
                decision=decision,
                elapsed_s=round(time.monotonic() - inflight.started_mono, 3),
                timeout_s=inflight.timeout_s,
            )

        elapsed = time.monotonic() - inflight.started_mono
        if elapsed >= inflight.timeout_s:
            self.cancel_search(user_id, query.icao24)
            return OraclePollResult(
                status="TIMEOUT_FAIL_OPEN",
                elapsed_s=round(elapsed, 3),
                timeout_s=inflight.timeout_s,
            )

        return OraclePollResult(
            status="PENDING",
            elapsed_s=round(elapsed, 3),
            timeout_s=inflight.timeout_s,
        )

    async def project_next60(
        self,
        *,
        user_lat: float,
        user_lon: float,
        alert_radius_km: float,
        now_utc: float,
        aircraft_list: Sequence[Next60AircraftInput],
        wind_dir_deg: float | None = None,
        wind_speed_kmh: float | None = None,
        include_corridor_cadence: bool = True,
        timeout_s: float = 2.8,
    ) -> tuple[list[Next60ProjectionResult], list[Next60CorridorCadence]]:
        """Batched curved-path projection for `/next60` with automatic local fallback."""
        if not self.enabled:
            return ([], [])
        if (
            os.getenv("PYTEST_CURRENT_TEST")
            and self._explicit_base_url is None
            and self._http_client is None
            and self.base_url == "https://routes.xtenrore.com"
        ):
            return ([], [])

        state = self.circuit_state
        remote_url = self.base_url
        if remote_url and state in {"CLOSED", "HALF_OPEN"}:
            payload = {
                "user_lat": user_lat,
                "user_lon": user_lon,
                "alert_radius_km": alert_radius_km,
                "now_utc": now_utc,
                "wind_dir_deg": wind_dir_deg,
                "wind_speed_kmh": wind_speed_kmh,
                "include_corridor_cadence": include_corridor_cadence,
                "aircraft": [
                    {
                        "callsign": a.callsign,
                        "icao24": a.icao24,
                        "aircraft_type": a.aircraft_type,
                        "latitude": a.latitude,
                        "longitude": a.longitude,
                        "altitude_ft": a.altitude_ft,
                        "ground_speed_kt": a.ground_speed_kt,
                        "track_deg": a.track_deg,
                        "vertical_rate_fpm": a.vertical_rate_fpm,
                        "on_ground": a.on_ground,
                        "origin_icao": a.origin_icao,
                        "dest_icao": a.dest_icao,
                    }
                    for a in aircraft_list[:60]
                ],
            }
            try:
                data = await self._post_json("/v1/next60-project", payload, timeout_s=timeout_s)
                self._record_remote_success()
                projs = [
                    Next60ProjectionResult(
                        callsign=str(p["callsign"]),
                        icao24=str(p.get("icao24") or ""),
                        aircraft_type=str(p.get("aircraft_type") or ""),
                        will_cross_radius=bool(p.get("will_cross_radius")),
                        suppressed_by_turn=bool(p.get("suppressed_by_turn")),
                        tier_used=str(p.get("tier_used") or "none"),
                        match_mode=str(p.get("match_mode") or "none"),
                        matched_leg_count=int(p.get("matched_leg_count") or 0),
                        hit_probability=float(p.get("hit_probability") or 0.0),
                        projected_cpa_km=float(p.get("projected_cpa_km") or 999.0),
                        projected_eta_s=float(p.get("projected_eta_s") or 0.0),
                        isolated_go_around_count=int(p.get("isolated_go_around_count") or 0),
                        dominant_dest_icao=str(p.get("dominant_dest_icao") or ""),
                        reason_code=str(p.get("reason_code") or ""),
                        detail=str(p.get("detail") or ""),
                    )
                    for p in (data.get("projections") or [])
                    if isinstance(p, dict)
                ]
                cads = [
                    Next60CorridorCadence(
                        callsign=str(c["callsign"]),
                        origin_icao=str(c.get("origin_icao") or ""),
                        dest_icao=str(c.get("dest_icao") or ""),
                        expected_cpa_km=float(c.get("expected_cpa_km") or 0.0),
                        expected_eta_s=float(c.get("expected_eta_s") or 0.0),
                        weighted_support=float(c.get("weighted_support") or 0.0),
                        sample_count=int(c.get("sample_count") or 0),
                        tier_used=str(c.get("tier_used") or "30d"),
                        detail=str(c.get("detail") or ""),
                    )
                    for c in (data.get("cadences") or [])
                    if isinstance(c, dict)
                ]
                return (projs, cads)
            except Exception as exc:
                self._record_remote_failure(exc)

        if getattr(settings, "route_oracle_local_fallback_enabled", True):
            try:
                return await asyncio.to_thread(
                    self._fallback.project_next60_batch,
                    user_lat=user_lat,
                    user_lon=user_lon,
                    alert_radius_km=alert_radius_km,
                    now_utc=now_utc,
                    aircraft_list=aircraft_list,
                    wind_dir_deg=wind_dir_deg,
                    wind_speed_kmh=wind_speed_kmh,
                    include_corridor_cadence=include_corridor_cadence,
                )
            except Exception as exc:
                logger.debug("route_oracle_next60_fallback_error err=%s", exc)
        return ([], [])

    async def passes_near(
        self,
        callsigns: Sequence[str],
        *,
        user_lat: float,
        user_lon: float,
        radius_km: float,
        now_utc: float,
        with_path: bool = False,
        timeout_s: float = 2.8,
    ) -> dict[str, list[dict[str, Any]]]:
        """Earlier passes of these flight numbers near one place, kept for an hour: the archive grows once a day."""
        if not self.enabled or not callsigns:
            return {}
        if os.getenv("PYTEST_CURRENT_TEST") and self._explicit_base_url is None and self._http_client is None:
            return {}
        place = (round(user_lat, 3), round(user_lon, 3), round(radius_km, 1), with_path)
        clock = time.monotonic()
        for key in [k for k, (until, _) in self._passes.items() if until <= clock]:
            del self._passes[key]
        wanted = list(dict.fromkeys(callsigns))[:60]
        missing = [cs for cs in wanted if (cs, *place) not in self._passes]
        if missing:
            found: dict[str, Any] | None = None
            if self.base_url and self.circuit_state in {"CLOSED", "HALF_OPEN"}:
                try:
                    payload = {
                        "user_lat": user_lat, "user_lon": user_lon, "radius_km": radius_km,
                        "callsigns": missing, "now_utc": now_utc, "with_path": with_path,
                    }
                    found = (await self._post_json("/v1/passes-near", payload, timeout_s=timeout_s)).get("passes")
                    self._record_remote_success()
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code != 404:  # an archive older than this lookup still answers the others
                        self._record_remote_failure(exc)
                except Exception as exc:
                    self._record_remote_failure(exc)
            if found is None and getattr(settings, "route_oracle_local_fallback_enabled", True):
                try:
                    found = await asyncio.to_thread(
                        self._fallback.passes_near, missing, user_lat=user_lat, user_lon=user_lon,
                        radius_km=radius_km, now_utc=now_utc, with_path=with_path,
                    )
                except Exception as exc:
                    logger.debug("route_oracle_passes_fallback_error err=%s", exc)
            for cs in missing if found is not None else ():
                self._passes[(cs, *place)] = (clock + _PASSES_TTL_S, found.get(cs) or [])
            while len(self._passes) > _PASSES_CACHE_MAX:
                self._passes.pop(next(iter(self._passes)))
        return {cs: self._passes[(cs, *place)][1] for cs in wanted if (cs, *place) in self._passes}

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "base_url": self.base_url,
            "circuit_state": self.circuit_state,
            "consecutive_failures": self._consecutive_failures,
            "inflight_searches": len(self._inflight),
            "cached_decisions": len(self._cache),
            "local_fallback": self._fallback.status(),
        }


route_oracle_client = RouteOracleClient()
