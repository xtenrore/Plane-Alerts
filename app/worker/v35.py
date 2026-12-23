"""Plane? v3.5 shared adaptive ADS-B polling.

v3.5 removes provider traffic from the number of users. Nearby users are packed
into the largest safe shared query regions, each region reuses one aircraft
snapshot, providers are rotated rather than all queried every cycle, and quiet
regions poll more slowly than regions with an aircraft approaching a user.

v5.3 keeps that provider behaviour but adds observer-independent motion reuse
and a bounded spatial candidate index before per-user CPA evaluation.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from dataclasses import dataclass
from typing import Any

from app.config import settings
from app.database import system_status_col
from app.intelligence.route_history import route_history_service
from app.intelligence.trajectory_scale_v53 import motion_cache_snapshot
from app.worker.geo import bounding_box, haversine, km_to_nautical_miles, merge_bounding_boxes
from app.worker.scale_v53 import partition_aircraft_by_user
from app.worker import monitor

logger = logging.getLogger(__name__)

MAX_PROVIDER_RADIUS_NM = 250
DISCOVERY_INTERVAL_S = 15.0
HOT_INTERVAL_S = 5.0
HOT_HOLD_S = 60.0
HOT_MARGIN_KM = 50.0
CONTINUITY_TTL_S = 28.0
OPEN_SKY_FALLBACK_TIMEOUT_S = 2.5
PUBLIC_PROVIDERS = ("adsb.lol", "adsb.fi", "airplanes.live", "adsb.one")


@dataclass(slots=True)
class SharedPollRegion:
    key: str
    users: list[dict]
    latitude: float
    longitude: float
    radius_nm: int


@dataclass(slots=True)
class SharedSnapshot:
    fetched_mono: float
    fetched_wall: float
    aircraft: list[Any]
    by_provider: dict[str, list[Any]]
    hot_until_mono: float
    provider_name: str


@dataclass(slots=True)
class PollResult:
    aircraft: list[Any]
    by_provider: dict[str, list[Any]]
    fresh: bool
    cache_hit: bool
    provider_queries: int
    provider_name: str
    cache_age_s: float


def _coverage_box(user: dict) -> tuple[float, float, float, float]:
    loc = user["location"]
    radius = float(loc.get("radius_km", settings.default_radius_km)) + 120.0
    return bounding_box(float(loc["latitude"]), float(loc["longitude"]), radius)


def _geometry(users: list[dict]) -> tuple[float, float, int]:
    merged = merge_bounding_boxes([_coverage_box(user) for user in users])
    clat = (merged[0] + merged[1]) / 2.0
    clon = (merged[2] + merged[3]) / 2.0
    diagonal_km = haversine(merged[0], merged[2], merged[1], merged[3])
    radius_nm = max(70, int(km_to_nautical_miles(diagonal_km / 2.0) + 15.0))
    return clat, clon, radius_nm


def _region_key(users: list[dict]) -> str:
    # Include coarse location/radius in the fingerprint. A saved-location move
    # must immediately create a new cache key rather than briefly reusing the
    # previous geographic snapshot for the same user IDs.
    members: list[str] = []
    for user in sorted(users, key=lambda u: str(u["user_id"])):
        loc = user["location"]
        members.append(
            f"{user['user_id']}:{float(loc['latitude']):.3f}:{float(loc['longitude']):.3f}:"
            f"{float(loc.get('radius_km', settings.default_radius_km)):.1f}"
        )
    digest = hashlib.sha1("|".join(members).encode("utf-8"), usedforsecurity=False).hexdigest()[:10]
    return f"shared-{digest}"


def build_shared_regions(users: list[dict]) -> list[SharedPollRegion]:
    """Greedily pack users into safe <=250 NM provider queries.

    This deliberately ignores geohash cell boundaries. Two users a few hundred
    metres apart but on opposite sides of a geohash border should share a poll.
    """
    groups: list[list[dict]] = []
    ordered = sorted(
        users,
        key=lambda user: (
            float(user["location"]["latitude"]),
            float(user["location"]["longitude"]),
            str(user["user_id"]),
        ),
    )
    for user in ordered:
        best_index: int | None = None
        best_radius: int | None = None
        for index, group in enumerate(groups):
            candidate = [*group, user]
            _, _, radius_nm = _geometry(candidate)
            if radius_nm <= MAX_PROVIDER_RADIUS_NM and (best_radius is None or radius_nm < best_radius):
                best_index = index
                best_radius = radius_nm
        if best_index is None:
            groups.append([user])
        else:
            groups[best_index].append(user)

    regions: list[SharedPollRegion] = []
    for group in groups:
        clat, clon, radius_nm = _geometry(group)
        regions.append(
            SharedPollRegion(
                key=_region_key(group),
                users=group,
                latitude=clat,
                longitude=clon,
                radius_nm=min(MAX_PROVIDER_RADIUS_NM, radius_nm),
            )
        )
    return regions


def _aged_aircraft(aircraft: list[Any], elapsed_s: float) -> list[Any]:
    if elapsed_s <= 0.05:
        return list(aircraft)
    aged: list[Any] = []
    for ac in aircraft:
        try:
            previous_age = float(getattr(ac, "position_age_s", 0.0) or 0.0)
            aged.append(
                ac.model_copy(
                    update={
                        "position_age_s": previous_age + elapsed_s,
                        "data_quality": "shared-cache",
                    }
                )
            )
        except Exception:
            aged.append(ac)
    return aged


def _region_is_hot(region: SharedPollRegion, aircraft: list[Any]) -> bool:
    for user in region.users:
        loc = user["location"]
        threshold = float(loc.get("radius_km", settings.default_radius_km)) + HOT_MARGIN_KM
        ulat = float(loc["latitude"])
        ulon = float(loc["longitude"])
        for ac in aircraft:
            if getattr(ac, "latitude", None) is None or getattr(ac, "longitude", None) is None:
                continue
            if haversine(ulat, ulon, float(ac.latitude), float(ac.longitude)) <= threshold:
                return True
    return False


class SharedRegionPoller:
    def __init__(self) -> None:
        self._snapshots: dict[str, SharedSnapshot] = {}
        self._provider_cursor: dict[str, int] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def prune(self, live_keys: set[str]) -> None:
        for key in set(self._snapshots) | set(self._provider_cursor) | set(self._locks):
            if key not in live_keys:
                self._snapshots.pop(key, None)
                self._provider_cursor.pop(key, None)
                self._locks.pop(key, None)

    def _ensure_cursor(self, key: str) -> int:
        cursor = self._provider_cursor.get(key)
        if cursor is None:
            cursor = int(hashlib.sha1(key.encode("utf-8"), usedforsecurity=False).hexdigest()[:4], 16) % len(PUBLIC_PROVIDERS)
            self._provider_cursor[key] = cursor
        return cursor % len(PUBLIC_PROVIDERS)

    def _next_public_provider(self, key: str) -> str:
        cursor = self._ensure_cursor(key)
        name = PUBLIC_PROVIDERS[cursor]
        self._provider_cursor[key] = (cursor + 1) % len(PUBLIC_PROVIDERS)
        return name

    def _ordered_public_providers(self, key: str) -> list[str]:
        cursor = self._ensure_cursor(key)
        rotated = [
            PUBLIC_PROVIDERS[(cursor + offset) % len(PUBLIC_PROVIDERS)]
            for offset in range(len(PUBLIC_PROVIDERS))
        ]
        provider_map = getattr(monitor._provider_manager, "_provider_by_name", None)
        if isinstance(provider_map, dict) and provider_map:
            return [
                name
                for name in rotated
                if (provider_map.get(name) is None or provider_map[name].can_request_now())
            ]
        return rotated

    def _soonest_healthy_public_wait_s(self, key: str, *, max_wait_s: float = 2.1) -> float | None:
        """Return brief remaining _min_interval wait for a healthy closed-circuit public provider."""
        provider_map = getattr(monitor._provider_manager, "_provider_by_name", None)
        if not isinstance(provider_map, dict) or not provider_map:
            return None
        cursor = self._ensure_cursor(key)
        soonest: float | None = None
        for offset in range(len(PUBLIC_PROVIDERS)):
            name = PUBLIC_PROVIDERS[(cursor + offset) % len(PUBLIC_PROVIDERS)]
            provider_obj = provider_map.get(name)
            if provider_obj is None:
                continue
            wait_fn = getattr(provider_obj, "time_until_ready_s", None)
            if not callable(wait_fn):
                continue
            wait_s = float(wait_fn())
            if 0.0 < wait_s <= max_wait_s:
                if soonest is None or wait_s < soonest:
                    soonest = wait_s
        return soonest

    async def _query_one(self, region: SharedPollRegion, provider_name: str):
        return await monitor._provider_manager.query_providers(
            latitude=region.latitude,
            longitude=region.longitude,
            radius_nm=region.radius_nm,
            provider_names=[provider_name],
        )

    async def poll(
        self,
        region: SharedPollRegion,
        *,
        cycle_number: int,
        stagger_new_regions: bool,
    ) -> PollResult:
        lock = self._locks.setdefault(region.key, asyncio.Lock())
        async with lock:
            now_mono = time.monotonic()
            now_wall = time.time()
            previous = self._snapshots.get(region.key)

            if previous is not None:
                interval = HOT_INTERVAL_S if previous.hot_until_mono > now_mono else DISCOVERY_INTERVAL_S
                age = max(0.0, now_mono - previous.fetched_mono)
                if age < interval:
                    return PollResult(
                        aircraft=_aged_aircraft(previous.aircraft, age),
                        by_provider=previous.by_provider,
                        fresh=False,
                        cache_hit=True,
                        provider_queries=0,
                        provider_name=previous.provider_name,
                        cache_age_s=age,
                    )
            elif stagger_new_regions:
                slot = int(hashlib.sha1(region.key.encode("utf-8"), usedforsecurity=False).hexdigest()[-2:], 16) % 3
                if cycle_number % 3 != slot:
                    return PollResult([], {}, False, True, 0, "staggered", 0.0)

            attempts: list[str] = []
            aircraft: list[Any] = []
            by_provider: dict[str, list[Any]] = {}
            selected = ""

            # Stay sticky per region on the active healthy public provider so
            # source-switch confirmation guards never suffer alternating-poll
            # blackouts. Skip circuit-open/unrunnable providers and rotate to
            # healthy fallbacks when a provider fails or returns empty.
            provider_map = getattr(monitor._provider_manager, "_provider_by_name", None)
            candidates = self._ordered_public_providers(region.key)
            if not candidates:
                wait_s = self._soonest_healthy_public_wait_s(region.key)
                if wait_s is not None and wait_s > 0.0:
                    await asyncio.sleep(min(2.1, wait_s + 0.02))
                    candidates = self._ordered_public_providers(region.key)
            healthy_empty_attempts = 0
            raw_nonempty_provider = ""
            held_by_source_guard = False
            guard_states = getattr(monitor._provider_manager, "_position_source_guard_v589", None)
            for provider_name in candidates:
                if provider_name in attempts:
                    continue
                provider_obj = provider_map.get(provider_name) if isinstance(provider_map, dict) else None
                if provider_obj is not None and not provider_obj.can_request_now():
                    continue
                attempts.append(provider_name)
                prev_errors = getattr(provider_obj, "error_count", 0) if provider_obj is not None else 0
                result, provider_result = await self._query_one(region, provider_name)
                by_provider.update(provider_result)
                if result:
                    aircraft = result
                    selected = provider_name
                    self._provider_cursor[region.key] = PUBLIC_PROVIDERS.index(provider_name)
                    break
                provider_errored = (
                    (provider_obj is not None and getattr(provider_obj, "error_count", 0) > prev_errors)
                    or (provider_name not in provider_result)
                )
                if not provider_errored:
                    raw_items = provider_result.get(provider_name) or []
                    if raw_items and not raw_nonempty_provider:
                        raw_nonempty_provider = provider_name
                        # If a candidate returned live aircraft that were merely held
                        # by the 3-poll source-switch confirmation guard, STOP immediately
                        # and pin _provider_cursor to this candidate so the next 2 polls
                        # confirm 2/3 -> 3/3 instead of overwriting pending_source forever!
                        if isinstance(guard_states, dict) and any(
                            int((guard_states.get(str(getattr(ac, "icao24", "") or "").lower().strip()) or {}).get("pending_count") or 0) > 0
                            for ac in raw_items
                        ):
                            held_by_source_guard = True
                            self._provider_cursor[region.key] = PUBLIC_PROVIDERS.index(provider_name)
                            break
                    healthy_empty_attempts += 1
                    if healthy_empty_attempts >= 2:
                        break

            # Authenticated OpenSky is a last hedge, not a parallel every-cycle
            # request. Skip OpenSky when a healthy public failover candidate is
            # already confirming in the source-switch guard (prevents livelock + quota burn).
            if not aircraft and not held_by_source_guard and monitor._provider_manager.opensky.can_request_now():
                attempts.append("opensky")
                try:
                    result, provider_result = await asyncio.wait_for(
                        self._query_one(region, "opensky"),
                        timeout=OPEN_SKY_FALLBACK_TIMEOUT_S,
                    )
                    by_provider.update(provider_result)
                    if result:
                        aircraft = result
                        selected = "opensky"
                except asyncio.TimeoutError:
                    logger.warning("v35_opensky_fallback_timeout region=%s", region.key)
                except Exception:
                    logger.exception("v35_opensky_fallback_failed region=%s", region.key)

            if aircraft:
                hot_until = now_mono + HOT_HOLD_S if _region_is_hot(region, aircraft) else now_mono
                snapshot = SharedSnapshot(
                    fetched_mono=now_mono,
                    fetched_wall=now_wall,
                    aircraft=list(aircraft),
                    by_provider=by_provider,
                    hot_until_mono=hot_until,
                    provider_name=selected or (attempts[-1] if attempts else "unknown"),
                )
                self._snapshots[region.key] = snapshot
                return PollResult(
                    aircraft=list(aircraft),
                    by_provider=by_provider,
                    fresh=True,
                    cache_hit=False,
                    provider_queries=len(attempts),
                    provider_name=snapshot.provider_name,
                    cache_age_s=0.0,
                )

            # Never turn one transient blank response into an empty sky. Reuse a
            # prior non-empty region snapshot briefly; position ages continue
            # increasing, so the existing 30s stale guard stays authoritative.
            if previous is not None and previous.aircraft:
                age = max(0.0, now_mono - previous.fetched_mono)
                if age <= CONTINUITY_TTL_S:
                    logger.warning(
                        "v35_region_continuity region=%s age=%.1f provider_attempts=%s",
                        region.key,
                        age,
                        ",".join(attempts),
                    )
                    return PollResult(
                        aircraft=_aged_aircraft(previous.aircraft, age),
                        by_provider=previous.by_provider,
                        fresh=False,
                        cache_hit=True,
                        provider_queries=len(attempts),
                        provider_name="continuity",
                        cache_age_s=age,
                    )

            # A genuinely empty region is also a cacheable result. Without this,
            # sparse/empty skies would retry two public providers (+ OpenSky)
            # every five-second scheduler tick and waste more quota than busy
            # regions. Cache emptiness at the 15-second discovery cadence unless
            # a source failover was merely held by the switch guard.
            if raw_nonempty_provider:
                self._provider_cursor[region.key] = PUBLIC_PROVIDERS.index(raw_nonempty_provider)
                guard_states = getattr(monitor._provider_manager, "_position_source_guard_v589", None)
                if isinstance(guard_states, dict) and any(
                    int((guard_states.get(str(getattr(ac, "icao24", "") or "").lower().strip()) or {}).get("pending_count") or 0) > 0
                    for items in by_provider.values()
                    for ac in items
                ):
                    return PollResult([], by_provider, True, False, len(attempts), "source_guard_hold", 0.0)
            elif attempts:
                self._provider_cursor[region.key] = (self._ensure_cursor(region.key) + 1) % len(PUBLIC_PROVIDERS)

            empty_snapshot = SharedSnapshot(
                fetched_mono=now_mono,
                fetched_wall=now_wall,
                aircraft=[],
                by_provider=by_provider,
                hot_until_mono=now_mono,
                provider_name=selected or "empty",
            )
            self._snapshots[region.key] = empty_snapshot
            return PollResult([], by_provider, True, False, len(attempts), empty_snapshot.provider_name, 0.0)


_shared_poller = SharedRegionPoller()


_pass_recording_tasks: set[asyncio.Task] = set()


def _schedule_pass_recording(region: Any, aircraft: list[Any], observed_at: float) -> None:
    """Store who flew near each observer, off the event loop, for the /next60 pattern engine."""
    from app.intelligence.next60_engine_v61 import record_observed_pass_sync, wind_runway_regime
    from app.intelligence.weather_visibility_v61 import _CELL_CACHE

    if _pass_recording_tasks:
        return  # The previous batch is still being written; the next poll covers the same traffic.
    cell = _CELL_CACHE.get((round(region.latitude, 1), round(region.longitude, 1)))
    wind = wind_runway_regime(cell[1].wind_direction_deg, cell[1].wind_speed_kmh) if cell and cell[1] else "CALM"
    observers = {
        (float(loc["latitude"]), float(loc["longitude"]))
        for loc in ((u.get("location") or {}) for u in region.users)
        if loc.get("latitude") is not None and loc.get("longitude") is not None
    }
    batch: list[dict[str, Any]] = []
    for lat, lon in observers:
        for ac in aircraft:
            if not getattr(ac, "callsign", None):
                continue
            distance_km = haversine(lat, lon, float(ac.latitude), float(ac.longitude))
            if distance_km <= 35.0:
                batch.append({
                    "callsign": str(ac.callsign), "observer_lat": lat, "observer_lon": lon,
                    "pass_lat": float(ac.latitude), "pass_lon": float(ac.longitude), "closest_km": distance_km,
                    "observed_at": observed_at, "track_deg": getattr(ac, "heading", None),
                    "altitude_m": getattr(ac, "altitude", None),
                    "aircraft_type": str(getattr(ac, "aircraft_type", "") or ""), "wind_regime": wind,
                })
    if not batch:
        return

    def persist() -> None:
        try:
            for item in batch:
                record_observed_pass_sync(**item)
        except Exception:
            logger.warning("next60_pass_recording_failed count=%d", len(batch), exc_info=True)

    task = asyncio.create_task(asyncio.to_thread(persist), name="next60-pass-recording")
    _pass_recording_tasks.add(task)
    task.add_done_callback(_pass_recording_tasks.discard)


async def _process_shared_region(region: SharedPollRegion, *, cycle_number: int, stagger: bool) -> tuple[int, PollResult]:
    poll = await _shared_poller.poll(region, cycle_number=cycle_number, stagger_new_regions=stagger)
    if not poll.aircraft:
        return 0, poll

    now = time.time()
    accepted_aircraft: list[Any] = []
    for ac in poll.aircraft:
        if not getattr(ac, "has_position", False):
            continue
        if not poll.fresh:
            # On cached snapshots, do NOT re-ingest with wall-clock time.time()
            # (which causes false >0.25s skew outlier rejections). Reuse existing history!
            if monitor._history.get(ac.icao24):
                accepted_aircraft.append(ac)
                continue
        sample = monitor._sample(ac, now)
        before = monitor._history.get(ac.icao24)
        history = monitor._history.add(ac.icao24, sample)
        if monitor._accepted_latest(sample, history):
            accepted_aircraft.append(ac)
        else:
            previous = before[-1] if before else None
            jump = haversine(previous.latitude, previous.longitude, sample.latitude, sample.longitude) if previous else -1.0
            logger.warning(
                "adsb_outlier_rejected icao=%s jump_km=%.2f sample_age=%.1f",
                ac.icao24,
                jump,
                sample.position_age_s,
            )

    if accepted_aircraft and poll.fresh:
        observations = await asyncio.gather(
            *(route_history_service.observe(ac, now=now) for ac in accepted_aircraft),
            return_exceptions=True,
        )
        failures = sum(isinstance(item, Exception) for item in observations)
        if failures:
            logger.warning("flight_route_observation_failures count=%d", failures)

        # Wire bounded non-blocking warmups & Next60 pass recording (previously
        # only in legacy monitor._process_region, missing from v35 production!).
        try:
            from app.intelligence.upper_air import prefetch_upper_air_cell
            prefetch_upper_air_cell(region.latitude, region.longitude)
        except Exception:
            pass
        try:
            from app.intelligence.terrain_horizon_v61 import schedule_horizon_mask_warmup
            for u in region.users:
                uloc = u.get("location") or {}
                if uloc.get("latitude") is not None and uloc.get("longitude") is not None:
                    schedule_horizon_mask_warmup(float(uloc["latitude"]), float(uloc["longitude"]))
        except Exception:
            pass
        _schedule_pass_recording(region, accepted_aircraft, now)

    # Provider learning is recorded only for real provider polls, never every
    # time a shared cached snapshot is reused by the 5-second monitor loop.
    if poll.fresh and poll.by_provider:
        for user in region.users:
            loc = user["location"]
            await monitor.provider_learner.record_cycle_observation(
                user_id=user["user_id"],
                geohash=str(loc.get("geohash") or region.key),
                results_by_provider=poll.by_provider,
                user_lat=loc["latitude"],
                user_lon=loc["longitude"],
                radius_km=loc.get("radius_km", settings.default_radius_km),
            )

    candidate_map, scale_stats = partition_aircraft_by_user(region.users, accepted_aircraft)
    count = 0
    for user in region.users:
        user_candidates = candidate_map.get(int(user["user_id"]), [])
        count += await monitor._match_user_aircraft(user, user_candidates, poll.by_provider)

    scale = scale_stats.as_dict()
    motion = motion_cache_snapshot()
    logger.debug(
        "v53_scale region=%s users=%d aircraft=%d candidate_pairs=%d full_pairs=%d reduction=%.3f max_user_candidates=%d capped_users=%d motion_cache_entries=%d motion_cache_hits=%d motion_cache_misses=%d",
        region.key,
        scale_stats.users,
        scale_stats.aircraft,
        scale_stats.candidate_pairs,
        scale_stats.full_pairs,
        float(scale["pair_reduction_ratio"]),
        scale_stats.max_candidates_per_user,
        scale_stats.capped_users,
        motion["entries"],
        motion["hits"],
        motion["misses"],
    )
    return count, poll


async def _record_v35_metrics(region_count: int, provider_queries: int, cache_hits: int) -> None:
    try:
        await system_status_col().update_one(
            {"_id": "monitor_worker"},
            {"$set": {
                "plane_version": "3.5.0",
                "shared_regions_last_cycle": region_count,
                "provider_queries_last_cycle": provider_queries,
                "shared_snapshot_cache_hits_last_cycle": cache_hits,
                "polling_mode": "adaptive-shared-regions",
            }},
            upsert=True,
        )
    except Exception:
        logger.debug("Unable to persist v3.5 polling metrics", exc_info=True)


async def _monitor_cycle_v35() -> None:
    start = time.time()
    users = await monitor._get_active_users()
    if not users:
        monitor._last_cycle_time = time.time()
        monitor._last_cycle_duration = time.time() - start
        monitor._total_cycles += 1
        await monitor._record_worker_heartbeat(0, 0)
        await _record_v35_metrics(0, 0, 0)
        return

    regions = build_shared_regions(users)
    _shared_poller.prune({region.key for region in regions})
    notifications = 0
    provider_queries = 0
    cache_hits = 0
    stagger = len(regions) > 1
    cycle_number = monitor._total_cycles

    # Intentionally sequential: separate world regions never stampede the same
    # provider simultaneously from this worker.
    for region in regions:
        try:
            sent, poll = await _process_shared_region(region, cycle_number=cycle_number, stagger=stagger)
            notifications += sent
            provider_queries += poll.provider_queries
            cache_hits += int(poll.cache_hit)
        except Exception:
            logger.exception("v35_shared_region_failed region=%s users=%d", region.key, len(region.users))

    monitor._history.prune()
    monitor._last_cycle_time = time.time()
    monitor._last_cycle_duration = time.time() - start
    monitor._total_cycles += 1
    await monitor._record_worker_heartbeat(len(users), notifications)
    await _record_v35_metrics(len(regions), provider_queries, cache_hits)
    logger.info(
        "v35_cycle users=%d shared_regions=%d provider_queries=%d cache_hits=%d notifications=%d duration_ms=%.1f",
        len(users),
        len(regions),
        provider_queries,
        cache_hits,
        notifications,
        monitor._last_cycle_duration * 1000.0,
    )


async def run_monitor_cycle_v35() -> None:
    try:
        await _monitor_cycle_v35()
    except Exception:
        logger.exception("Plane? v3.5 monitor cycle failed unexpectedly")
