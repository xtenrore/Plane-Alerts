"""The client of the route archive: how did earlier flights go on from here?

What the alert loop can rely on:
1. A search runs in the background, and the next look at the aircraft finds the answer. While an answer is renewed the
   last one stays in force. The loop never waits, except for a held alert: that may have just passed its last turn, and
   for all of those together there is a quarter of a second in every round.
2. The first look at an aircraft only starts the search. It never sends an alert anyway, so nothing is held back for it.
   Later looks hold the alert until the answer is there, at most ``min(15, max(4, 0.30 * seconds to the radius))`` s.
3. An aircraft inside the alert radius is announced whatever the archive says.
4. Everybody at the same place shares one search per aircraft.
5. The archive takes 180 requests a minute from one address. This client stays below that, alerts first, and
   "too many requests" only means a pause.
6. After three failures in a row a kind of question goes to ``LocalRegionalRouteFallback`` for two minutes. Alerts and
   forecasts are counted apart, and the local archive downloads only while the real one answers nothing at all.
"""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
import logging
import math
import os
import time
from typing import Any, Sequence

import httpx

from app.aircraft.providers import get_http_client
from app.config import settings
from app.intelligence.route_oracle_fallback_v68 import LocalRegionalRouteFallback
from app.route_oracle.models import (
    BranchClusterSummary,
    LastTurnPoint,
    Next60AircraftInput,
    Next60CorridorCadence,
    Next60ProjectionResult,
    RouteOracleDecision,
    RouteOracleQuery,
)

logger = logging.getLogger(__name__)

_EVALUATE, _PROJECT, _PASSES = "/v1/evaluate-route", "/v1/next60-project", "/v1/passes-near"
_PASSES_TTL_S = 3600.0
_PASSES_CACHE_MAX = 4096
_CB_FAILURE_THRESHOLD = 3
_CB_OPEN_DURATION_S = 120.0
_RESULT_CACHE_TTL_S = 15.0
_HELD_CACHE_TTL_S = 5.0  # shorter while an alert is held back, so that passing the last turn is noticed at once
_IN_FORCE_S = 60.0  # how long an answer counts while a newer one is on its way
_MAX_INFLIGHT_TASKS = 64
_PATIENCE_S, _ROUND_S = 0.25, 5.0
_REQUESTS_A_MINUTE = {_EVALUATE: 165, _PROJECT: 110, _PASSES: 110}  # forecasts leave room for the alerts
_HOLDING_BACK = frozenset({"HOLD_UNTIL_LAST_TURN", "SUPPRESS_TURN_EXPECTED"})


def compute_dynamic_search_timeout_s(live_eta_to_radius_s: float | None) -> float:
    """Dynamic ETA-aware timeout: min(15s, 30% of ETA to radius), floor 4s."""
    if live_eta_to_radius_s is None or live_eta_to_radius_s <= 0.0:
        return 8.0
    return max(4.0, min(15.0, float(live_eta_to_radius_s) * 0.30))


class ArchiveBusy(RuntimeError):
    """No request is allowed right now. That says nothing about the health of the archive."""


@dataclass(slots=True)
class OraclePollResult:
    """Status returned to `monitor.py` for one look at an aircraft."""

    status: str  # READY | STARTED | PENDING | OVERRIDE_RADIUS_ENTRY | TIMEOUT_FAIL_OPEN | DISABLED
    decision: RouteOracleDecision | None = None
    elapsed_s: float = 0.0
    timeout_s: float = 0.0


@dataclass(slots=True)
class _InflightSearch:
    task: asyncio.Task[RouteOracleDecision]
    started_mono: float
    timeout_s: float
    asked_by: set[int] = field(default_factory=set)


@dataclass(slots=True)
class _CachedDecision:
    decision: RouteOracleDecision
    renew_at: float
    forget_at: float


@dataclass(slots=True)
class _Breaker:
    """Failures of one kind of question."""

    failures: int = 0
    open_until: float = 0.0
    is_open: bool = False

    @property
    def state(self) -> str:
        if not self.is_open:
            return "CLOSED"
        return "OPEN" if time.monotonic() < self.open_until else "HALF_OPEN"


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


def _projections_from_dict(data: dict[str, Any]) -> tuple[list[Next60ProjectionResult], list[Next60CorridorCadence]]:
    projections = [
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
        if isinstance(p, dict) and p.get("callsign")
    ]
    cadences = [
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
        if isinstance(c, dict) and c.get("callsign")
    ]
    return projections, cadences


def _retry_after_s(response: httpx.Response) -> float:
    try:
        return max(5.0, min(120.0, float(response.headers.get("Retry-After", ""))))
    except ValueError:
        return 20.0


class RouteOracleClient:
    """Asks the central route archive, and the local stand-in while that is away."""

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

        # Everybody at one place asks the same thing about an aircraft.
        self._inflight: dict[tuple[Any, ...], _InflightSearch] = {}
        self._cache: dict[tuple[Any, ...], _CachedDecision] = {}
        self._questions: dict[tuple[int, str], tuple[Any, ...]] = {}
        self._passes: dict[tuple[Any, ...], tuple[float, list[dict[str, Any]]]] = {}

        self._breakers = {path: _Breaker() for path in (_EVALUATE, _PROJECT, _PASSES)}
        self._last_answer = -math.inf
        self._sent: deque[float] = deque()
        self._paused_until = 0.0
        self._patience = _PATIENCE_S, time.monotonic()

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
        """The breaker of the alert loop's questions."""
        return self._breakers[_EVALUATE].state

    def _in_a_test(self) -> bool:
        """The test suite must never ask the real archive."""
        return bool(
            os.getenv("PYTEST_CURRENT_TEST")
            and self._explicit_base_url is None
            and self._http_client is None
            and self.base_url == "https://routes.xtenrore.com"
        )

    def _record_remote_success(self, path: str) -> None:
        if self._breakers[path].is_open:
            logger.info("route_oracle_homelab_recovered_closing_circuit path=%s", path)
        self._breakers[path] = _Breaker()
        self._last_answer = time.monotonic()
        if self._fallback.active:
            self._fallback.pause()

    def _record_remote_failure(self, path: str, err: Exception) -> None:
        breaker = self._breakers[path]
        breaker.failures += 1
        if breaker.failures >= _CB_FAILURE_THRESHOLD:
            if not breaker.is_open:
                logger.warning(
                    "route_oracle_circuit_opened path=%s failures=%d error=%s detail=%s switching_to_local_fallback",
                    path, breaker.failures, type(err).__name__, str(err)[:200],
                )
            breaker.is_open = True
            breaker.open_until = time.monotonic() + _CB_OPEN_DURATION_S

    def _archive_is_away(self) -> bool:
        """Whether the local archive should grow: there is no other, or the other one gives no answers at all."""
        return not self.base_url or (
            any(breaker.is_open for breaker in self._breakers.values()) and time.monotonic() - self._last_answer > _CB_OPEN_DURATION_S
        )

    def _book_request(self, path: str) -> None:
        now = time.monotonic()
        while self._sent and now - self._sent[0] >= 60.0:
            self._sent.popleft()
        if now < self._paused_until or len(self._sent) >= _REQUESTS_A_MINUTE[path]:
            raise ArchiveBusy
        self._sent.append(now)

    async def _ask(self, path: str, payload: dict[str, Any], timeout_s: float) -> dict[str, Any] | None:
        """The archive's answer, or None when it is away, busy or too old to know this question."""
        if not self.base_url or self._breakers[path].state == "OPEN":
            return None
        try:
            self._book_request(path)
            client = self._http_client or await get_http_client()
            resp = await client.post(f"{self.base_url}{path}", json=payload, timeout=timeout_s)
            if resp.status_code == 429:
                self._paused_until = time.monotonic() + _retry_after_s(resp)
                raise ArchiveBusy
            resp.raise_for_status()
            data = resp.json()
        except asyncio.CancelledError:
            raise
        except ArchiveBusy:
            return None
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:  # an archive older than this question still answers the others
                self._record_remote_failure(path, exc)
            return None
        except Exception as exc:
            self._record_remote_failure(path, exc)
            return None
        self._record_remote_success(path)
        return data if isinstance(data, dict) else {}

    async def _ask_local(self, question: str, *args: Any, **options: Any) -> Any | None:
        if not getattr(settings, "route_oracle_local_fallback_enabled", True):
            return None
        try:
            return await asyncio.to_thread(getattr(self._fallback, question), *args, download=self._archive_is_away(), **options)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("route_oracle_local_fallback_error question=%s err=%s", question, exc)
            return None

    async def _execute_query(self, query: RouteOracleQuery, timeout_s: float) -> RouteOracleDecision:
        """Query homelab oracle when circuit allows; fail over seamlessly to local regional fallback."""
        data = await self._ask(_EVALUATE, {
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
        }, timeout_s=min(timeout_s, 6.0))
        if data is not None:
            return _decision_from_dict(data)
        return await self._ask_local("evaluate_route", query) or RouteOracleDecision(
            # Ultimate fail-open: live ETA remains authoritative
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

    def _keep(self, key: tuple[Any, ...], task: asyncio.Task[RouteOracleDecision]) -> None:
        """A search is over: it frees its place, and its answer waits for whoever looks at the aircraft next."""
        search = self._inflight.get(key)
        if search is not None and search.task is task:
            del self._inflight[key]
        if task.cancelled():
            return
        if task.exception() is not None:
            logger.debug("route_oracle_task_failed err=%s", task.exception())
            return
        now, decision = time.monotonic(), task.result()
        for old in [k for k, cached in self._cache.items() if cached.forget_at <= now]:
            del self._cache[old]
        if len(self._questions) > 4 * (len(self._cache) + len(self._inflight)) + 256:
            self._questions = {who: k for who, k in self._questions.items() if k in self._cache or k in self._inflight}
        renew_at = now + (_HELD_CACHE_TTL_S if decision.action in _HOLDING_BACK else _RESULT_CACHE_TTL_S)
        self._cache[key] = _CachedDecision(decision, renew_at, renew_at + _IN_FORCE_S)

    async def _wait_for_news(self, task: asyncio.Task[RouteOracleDecision]) -> None:
        """Give a search the moment it usually needs, out of what the alert round can spare for all of them together."""
        left, at = self._patience
        now = time.monotonic()
        left = min(_PATIENCE_S, left + (now - at) * _PATIENCE_S / _ROUND_S)
        if left > 0.02:
            await asyncio.wait({task}, timeout=left)
            left -= time.monotonic() - now
        self._patience = left, time.monotonic()

    def cancel_search(self, user_id: int, icao24: str) -> bool:
        """The aircraft no longer comes towards this user: forget the answer, and stop the search unless others wait for it."""
        key = self._questions.pop((int(user_id), str(icao24 or "").lower()), None)
        if key is None:
            return False
        self._cache.pop(key, None)
        search = self._inflight.get(key)
        if search is None:
            return False
        search.asked_by.discard(int(user_id))
        if search.asked_by or search.task.done():
            return False
        search.task.cancel()
        del self._inflight[key]
        return True

    async def poll_or_start_evaluation(
        self,
        *,
        user_id: int,
        query: RouteOracleQuery,
        inline_wait_s: float | None = None,
    ) -> OraclePollResult:
        """What the archive knows about this aircraft and place by now. Called from `monitor.py` at every look.

        ``READY`` comes with an answer. Without one the search is started and ``STARTED`` returned: there is nothing to
        hold back for. A later look gets ``PENDING`` while the search still has time, or ``TIMEOUT_FAIL_OPEN``.
        ``inline_wait_s`` is for callers that would rather wait a moment themselves.
        """
        if not self.enabled or self._in_a_test():
            return OraclePollResult(status="DISABLED")

        who = int(user_id), str(query.icao24 or "").lower()
        # Hard Guardrail #1: Radius-entry override (always notify immediately!)
        if (
            query.live_current_distance_km is not None
            and float(query.live_current_distance_km) <= float(query.alert_radius_km)
        ):
            self.cancel_search(*who)
            return OraclePollResult(status="OVERRIDE_RADIUS_ENTRY")

        key = who[1], round(query.user_lat, 4), round(query.user_lon, 4), round(query.alert_radius_km, 2)
        now_mono = time.monotonic()
        timeout_s = compute_dynamic_search_timeout_s(query.live_eta_to_radius_s)
        self._questions[who] = key

        cached = self._cache.get(key)
        if cached is not None and now_mono >= cached.forget_at:
            cached = None
        held = cached is not None and cached.decision.action in _HOLDING_BACK
        if cached is not None and now_mono < cached.renew_at:
            turn = cached.decision.last_turn_point
            if not (held and turn is not None and turn.distance_from_aircraft_km <= 8.0):
                return OraclePollResult(status="READY", decision=cached.decision)

        search = self._inflight.get(key)
        if search is None:
            if len(self._inflight) >= _MAX_INFLIGHT_TASKS:
                return OraclePollResult(status="TIMEOUT_FAIL_OPEN", timeout_s=timeout_s)
            task = asyncio.create_task(self._execute_query(query, timeout_s=timeout_s), name="route-archive-search")
            search = self._inflight[key] = _InflightSearch(task, now_mono, timeout_s)
            task.add_done_callback(lambda done: self._keep(key, done))
            started = True
        else:
            started = False
        search.asked_by.add(who[0])

        if inline_wait_s:
            # asyncio.wait() leaves the search running on timeout and never raises its outcome here, so a CancelledError
            # can only mean that our caller is being stopped. It must propagate: swallowing it kept the monitor loop
            # alive after shutdown until systemd killed the process.
            await asyncio.wait({search.task}, timeout=min(inline_wait_s, timeout_s))
        elif held:
            await self._wait_for_news(search.task)
        elapsed = time.monotonic() - search.started_mono
        if search.task.done():
            if search.task.cancelled() or search.task.exception() is not None:
                return OraclePollResult(status="TIMEOUT_FAIL_OPEN", timeout_s=timeout_s)
            return OraclePollResult("READY", search.task.result(), round(elapsed, 3), search.timeout_s)
        if elapsed >= search.timeout_s:
            search.task.cancel()
            self._inflight.pop(key, None)
            self._cache.pop(key, None)
            return OraclePollResult("TIMEOUT_FAIL_OPEN", None, round(elapsed, 3), search.timeout_s)
        if cached is not None:
            return OraclePollResult("READY", cached.decision, round(elapsed, 3), search.timeout_s)
        return OraclePollResult("STARTED" if started and inline_wait_s is None else "PENDING", None, round(elapsed, 3), search.timeout_s)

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
        if not self.enabled or self._in_a_test():
            return ([], [])
        data = await self._ask(_PROJECT, {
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
        }, timeout_s=timeout_s)
        if data is not None:
            return _projections_from_dict(data)
        return await self._ask_local(
            "project_next60_batch",
            user_lat=user_lat,
            user_lon=user_lon,
            alert_radius_km=alert_radius_km,
            now_utc=now_utc,
            aircraft_list=aircraft_list,
            wind_dir_deg=wind_dir_deg,
            wind_speed_kmh=wind_speed_kmh,
            include_corridor_cadence=include_corridor_cadence,
        ) or ([], [])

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
        """Earlier passes of these flight numbers near one place. The archive grows once a day, so its answers are kept for an hour."""
        if not self.enabled or not callsigns or self._in_a_test():
            return {}
        place = (round(user_lat, 3), round(user_lon, 3), round(radius_km, 1), with_path)
        clock = time.monotonic()
        for key in [k for k, (until, _) in self._passes.items() if until <= clock]:
            del self._passes[key]
        wanted = list(dict.fromkeys(callsigns))[:60]
        known = {cs: self._passes[(cs, *place)][1] for cs in wanted if (cs, *place) in self._passes}
        missing = [cs for cs in wanted if cs not in known]
        if missing:
            where = {"user_lat": user_lat, "user_lon": user_lon, "radius_km": radius_km, "now_utc": now_utc, "with_path": with_path}
            answer = await self._ask(_PASSES, {**where, "callsigns": missing}, timeout_s=timeout_s)
            until = clock + _PASSES_TTL_S
            if answer is not None:
                found = answer.get("passes") or {}
            else:
                # Only a stand-in: good for now, and to be asked again as soon as the archive is back.
                found = await self._ask_local("passes_near", missing, **where) or {}
                until = clock + _PASSES_TTL_S if not self.base_url else self._breakers[_PASSES].open_until
            for cs in missing:
                known[cs] = found.get(cs) or []
                if until > clock:
                    self._passes[(cs, *place)] = until, known[cs]
            while len(self._passes) > _PASSES_CACHE_MAX:
                self._passes.pop(next(iter(self._passes)))
        return known

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "base_url": self.base_url,
            "circuit_state": self.circuit_state,
            "consecutive_failures": self._breakers[_EVALUATE].failures,
            "circuits": {path: breaker.state for path, breaker in self._breakers.items()},
            "requests_last_minute": sum(time.monotonic() - at < 60.0 for at in self._sent),
            "inflight_searches": len(self._inflight),
            "cached_decisions": len(self._cache),
            "local_fallback": self._fallback.status(),
        }


route_oracle_client = RouteOracleClient()
