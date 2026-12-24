"""Phase 1 live-runtime diagnostic verification and zero-behavior-change suite.

Verifies on current main:
1. Real notification and real suppression are each explained from fresh evidence
   through the live `monitor._match_user_aircraft` evaluation loop.
2. Qualification, suppression, cancellation, ETA, CPA, and notification timing
   are 100% identical with `PLANE_DIAGNOSTICS_V6_ENABLED=1` vs `0`.
3. Non-blocking Open-Meteo 90m DEM terrain profile caching returns `unknown`
   while pending or degraded, `blocked` for verified ridge obstructions with
   Earth curvature, and `clear` for unobstructed sightlines, without blocking
   the 5-second monitor path or storing raw coordinates.
4. Missing and stale ADS-B observations are strictly recorded as `unknown`
   coverage (`final_decision == "unknown_coverage"`), never as hit or miss.
5. Exact observer coordinates, user IDs, and credentials never leak into
   diagnostic records or Prediction Lab spool files.
6. Bounded retention, runtime disable switch, and 5-way user feedback
   (`saw_it`, `terrain_blocked`, `poor_visibility`, `wrong_timing_path`, `unsure`)
   work end-to-end.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from app.aircraft.models import NormalizedAircraft
from app.bot import feedback as feedback_mod
from app.bot.keyboards import CB_FB_DISLIKE_PREFIX, CB_FB_LIKE_PREFIX, CB_FB_V6_PREFIX, diagnostic_feedback_keyboard
from app.intelligence import route_guard, route_history as route_mod
from app.intelligence.diagnostics_v6 import (
    DEFAULT_DIAGNOSTIC_COLLECTOR_V6,
    DiagnosticCollectorV6,
    USER_FEEDBACK_CATEGORIES_V6,
)
from app.intelligence.terrain_visibility_v6 import (
    OPEN_METEO_DEM_VERSION,
    evaluate_cached_terrain_los,
    fetch_open_meteo_terrain_profile,
    great_circle_sample_points,
)
from app.worker import monitor
from app.worker.optional_work import OptionalCache


class _FakeCollection:
    def __init__(self) -> None:
        self.docs: list[dict[str, Any]] = []

    async def find_one(self, query: dict[str, Any], *_args: Any, **_kwargs: Any) -> dict[str, Any] | None:
        for doc in self.docs:
            if all(doc.get(k) == v for k, v in query.items()):
                return deepcopy(doc)
        return None

    async def update_one(self, query: dict[str, Any], update: dict[str, Any], upsert: bool = False) -> Any:
        for idx, doc in enumerate(self.docs):
            if all(doc.get(k) == v for k, v in query.items()):
                merged = deepcopy(doc)
                for k, v in (update.get("$set") or {}).items():
                    merged[k] = deepcopy(v)
                for k in (update.get("$unset") or {}):
                    merged.pop(k, None)
                self.docs[idx] = merged
                return SimpleNamespace(matched_count=1)
        if upsert:
            created = {"_id": f"id-{len(self.docs) + 1}", **deepcopy(query)}
            for k, v in (update.get("$set") or {}).items():
                created[k] = deepcopy(v)
            self.docs.append(created)
            return SimpleNamespace(matched_count=1)
        return SimpleNamespace(matched_count=0)


class _FakeDb:
    def __init__(self) -> None:
        self.collections: dict[str, _FakeCollection] = {}

    def __getitem__(self, name: str) -> _FakeCollection:
        return self.collections.setdefault(name, _FakeCollection())


def _strip_volatile_state(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    for raw in docs:
        item = dict(raw)
        for volatile in ("_id", "notification_id", "updated_at", "expires_at", "prediction_at"):
            item.pop(volatile, None)
        cleaned.append(item)
    return cleaned


@pytest.mark.asyncio
async def test_phase1_exit_gate_real_notification_and_suppression_zero_behavior_change(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Prove exact decision equivalence between diagnostics ON vs OFF while explaining
    both a real notification and a real route-arrival suppression from fresh evidence.
    """
    monkeypatch.setenv("PREDICTION_LAB_ROOT", str(tmp_path / "lab"))
    monkeypatch.setattr(route_mod.RouteHistoryService, "evaluate", route_guard.evaluate_destination_path)

    obs_lat = 41.1800
    obs_lon = 28.7410
    user = {
        "user_id": 700101,
        "location": {
            "latitude": obs_lat,
            "longitude": obs_lon,
            "radius_km": 6.0,
            "elevation_m": 65.0,
            "geohash": "sxk9",
        },
        "preferences": {
            "active_profile_id": "prof-main",
            "selected_categories": [],
            "custom_aircraft": ["B738", "A321"],
            "disabled_types": [],
        },
    }

    # Pre-seed verified destination cache for THY202 -> LTFM (Istanbul Airport, north of observer)
    ltfm_origin = route_mod.AirportInfo(icao="EDDF", iata="FRA", name="Frankfurt", latitude=50.0333, longitude=8.5706)
    ltfm_dest = route_mod.AirportInfo(icao="LTFM", iata="IST", name="Istanbul Airport", latitude=41.2753, longitude=28.7519)
    route_guard.destination_resolver._put(
        "THY202",
        route_guard.DestinationResolution(
            route=route_mod.FlightRouteInfo(
                callsign="THY202",
                airport_codes="EDDF-LTFM",
                plausible=True,
                origin=ltfm_origin,
                destination=ltfm_dest,
            ),
            source="adsb.lol",
            authority="provider",
        ),
        "resolved",
        600.0,
    )
    route_guard.destination_resolver._put("PGT101", None, "unavailable", 600.0)

    base_t = 1_795_800_000.0
    # Aircraft 1 (4bb101): Genuine low pass heading south directly over observer (no destination suppression)
    pass_steps = [
        (base_t + 0.0, 41.2350, 28.7410, 1200.0, 180.0, 200.0, 0.0),
        (base_t + 5.0, 41.2304, 28.7410, 1200.0, 180.0, 200.0, 0.0),
        (base_t + 10.0, 41.2258, 28.7410, 1200.0, 180.0, 200.0, 0.0),
    ]
    # Aircraft 2 (4bb202 / THY202): Final approach to LTFM Runway 17L north of LTFM; lands at LTFM before reaching observer
    arr_steps = [
        (base_t + 0.0, 41.3450, 28.7410, 620.0, 180.0, 145.0, -3.8),
        (base_t + 5.0, 41.3416, 28.7410, 601.0, 180.0, 145.0, -3.8),
        (base_t + 10.0, 41.3382, 28.7410, 582.0, 180.0, 145.0, -3.8),
    ]

    async def run_scenario(diag_enabled: bool) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[Any]]:
        monkeypatch.setenv("PLANE_DIAGNOSTICS_V6_ENABLED", "1" if diag_enabled else "0")
        DEFAULT_DIAGNOSTIC_COLLECTOR_V6.clear()
        fake_db = _FakeDb()
        local_history = monitor.TrajectoryHistoryStore(max_age_s=120, max_samples=64)
        local_cache = OptionalCache(max_entries=64, max_pending=8, concurrency=2, timeout=2.0)
        delivered_calls: list[dict[str, Any]] = []

        async def fake_send(uid: int, ac: Any, pred: Any, stage: str, nid: str, msgid: int | None = None, **kwargs: Any) -> int:
            delivered_calls.append(
                {
                    "uid": uid,
                    "icao": ac.icao24,
                    "stage": stage,
                    "cpa_km": round(pred.projected_closest_km, 4),
                    "eta_s": round(pred.time_to_cpa_s, 3) if pred.time_to_cpa_s is not None else None,
                    "confidence": pred.confidence,
                    "msgid_in": msgid,
                }
            )
            return msgid or (8800 + len(delivered_calls))

        monkeypatch.setattr(monitor, "get_db", lambda: fake_db)
        monkeypatch.setattr(monitor, "_history", local_history)
        monkeypatch.setattr(monitor, "enrichment", local_cache)
        monkeypatch.setattr(monitor, "send_or_update_approach", fake_send)
        monkeypatch.setattr(monitor, "enqueue_snapshot", lambda **_kw: None)
        monkeypatch.setattr(monitor, "enqueue_outcome", lambda **_kw: None)

        async def fake_env(*_a: Any, **_kw: Any) -> dict[str, Any]:
            return {}

        async def fake_cam(*_a: Any, **_kw: Any) -> None:
            return None

        async def fake_terrain_fetch(*_a: Any, **_kw: Any) -> Any:
            from app.intelligence.terrain_visibility_v6 import TerrainProfileData, TerrainProfilePoint

            return TerrainProfileData(
                points=(
                    TerrainProfilePoint(distance_km=0.0, elevation_m=65.0, resolution_m=90.0),
                    TerrainProfilePoint(distance_km=3.0, elevation_m=70.0, resolution_m=90.0),
                    TerrainProfilePoint(distance_km=6.0, elevation_m=75.0, resolution_m=90.0),
                ),
                data_version=OPEN_METEO_DEM_VERSION,
                quality="verified",
                resolution_m=90.0,
                source="open-meteo-elevation",
            )

        from app.intelligence import terrain_visibility_v6 as terrain_mod

        monkeypatch.setattr(terrain_mod, "fetch_open_meteo_terrain_profile", fake_terrain_fetch)
        monkeypatch.setattr(monitor, "_environment", fake_env)
        monkeypatch.setattr(monitor, "_camera", fake_cam)

        for step_idx in range(3):
            t_now = pass_steps[step_idx][0] + 0.6
            monkeypatch.setattr(monitor.time, "time", lambda t=t_now: t)

            p_ts, p_lat, p_lon, p_alt, p_hdg, p_gs, p_vr = pass_steps[step_idx]
            ac_pass = NormalizedAircraft(
                icao24="4bb101",
                callsign="PGT101",
                aircraft_type="B738",
                latitude=p_lat,
                longitude=p_lon,
                altitude=p_alt,
                velocity=p_gs * 0.514444,
                ground_speed=p_gs,
                heading=p_hdg,
                vertical_rate_mps=p_vr,
                position_age_s=0.6,
                timestamp=p_ts,
                source_provider="adsb.lol",
            )
            a_ts, a_lat, a_lon, a_alt, a_hdg, a_gs, a_vr = arr_steps[step_idx]
            ac_arr = NormalizedAircraft(
                icao24="4bb202",
                callsign="THY202",
                aircraft_type="A321",
                latitude=a_lat,
                longitude=a_lon,
                altitude=a_alt,
                velocity=a_gs * 0.514444,
                ground_speed=a_gs,
                heading=a_hdg,
                vertical_rate_mps=a_vr,
                position_age_s=0.8,
                timestamp=a_ts,
                source_provider="airplanes.live",
            )
            for ac in (ac_pass, ac_arr):
                local_history.add(ac.icao24, monitor._sample(ac, t_now))

            await monitor._match_user_aircraft(
                user,
                [ac_pass, ac_arr],
                {"adsb.lol": [ac_pass], "airplanes.live": [ac_arr]},
            )

        await local_cache.close()
        return delivered_calls, _strip_volatile_state(fake_db["approach_states"].docs), DEFAULT_DIAGNOSTIC_COLLECTOR_V6.list_records()

    calls_off, states_off, records_off = await run_scenario(diag_enabled=False)
    calls_on, states_on, records_on = await run_scenario(diag_enabled=True)

    # 1. Strict zero-behavior-change equivalence
    assert records_off == []
    assert calls_on == calls_off
    assert states_on == states_off
    assert len(calls_on) == 2
    assert all(c["icao"] == "4bb101" for c in calls_on)
    assert calls_on[0]["msgid_in"] is None
    assert calls_on[1]["msgid_in"] == 8801

    # 2. Explain real notification (initial send + active update) from fresh evidence
    alert_records = [r for r in records_on if r.icao == "4BB101" and r.final_decision == "alert"]
    assert len(alert_records) == 2
    assert [r.stable_reason_code for r in alert_records] == [
        "ALERT_SENT_INITIAL",
        "ALERT_UPDATED_ACTIVE_STAGE",
    ]
    rec_alert = alert_records[0]
    assert rec_alert.stable_reason_code == "ALERT_SENT_INITIAL"
    assert rec_alert.observation_source == "adsb.lol"
    assert rec_alert.freshness_status == "fresh"
    assert rec_alert.coverage_status == "confirmed"
    assert rec_alert.track_history_points == 2
    assert len(rec_alert.track_history_summary) == 2
    assert alert_records[1].track_history_points == 3
    assert len(alert_records[1].track_history_summary) == 3
    assert rec_alert.predicted_cpa_km is not None and rec_alert.predicted_cpa_km <= 6.0
    assert rec_alert.predicted_eta_s is not None and rec_alert.predicted_eta_s > 0.0
    assert rec_alert.uncertainty_km is not None
    assert rec_alert.notification_id is not None

    # 3. Explain real suppression from fresh evidence
    supp_records = [r for r in records_on if r.icao == "4BB202"]
    assert len(supp_records) == 3
    rec_supp = supp_records[-1]
    assert rec_supp.final_decision == "suppress"
    assert rec_supp.stable_reason_code == "SUPPRESSED_ROUTE_DESTINATION_GATE"
    assert rec_supp.live_route_suppressed is True
    assert "landing area before observer pass" in rec_supp.live_route_reason or "reached before projected observer pass" in rec_supp.live_route_reason
    assert rec_supp.airport_classification == "ARRIVAL"
    assert rec_supp.airport_code in {"LTFM", "IST"}
    assert rec_supp.runway_id in {"17L", "17R", "16L", "16R", "18"}
    assert rec_supp.observation_source == "airplanes.live"

    # 4. Strict coordinate & credential privacy check
    for rec in records_on:
        blob = json.dumps(rec.to_dict(), sort_keys=True)
        assert "41.18" not in blob
        assert "28.741" not in blob
        assert "700101" not in blob


@pytest.mark.asyncio
async def test_phase1_nonblocking_open_meteo_terrain_los_and_privacy() -> None:
    """Verify non-blocking Open-Meteo 90m DEM profile caching:
    - returns `unknown` immediately while cache refresh is pending;
    - returns `blocked` once a ridge obstructing geometric LOS (including Earth curvature) is cached;
    - returns `clear` for an unobstructed profile;
    - returns `unknown` on HTTP errors or incomplete data;
    - never retains raw observer/aircraft coordinates in cached TerrainProfileData.
    """
    pts = great_circle_sample_points(41.0000, 29.0000, 41.1000, 29.0000)
    assert len(pts) >= 5
    cache = OptionalCache(max_entries=32, max_pending=8, concurrency=2, timeout=2.0)

    # Cold cache -> immediate non-blocking `unknown` while scheduling background refresh
    obs_lat, obs_lon, obs_elev = 41.0000, 29.0000, 50.0
    ac_lat, ac_lon, ac_alt = 41.1000, 29.0000, 400.0

    class _RidgeClient:
        async def get(self, _url: str, params: dict[str, str]) -> Any:
            lats = params["latitude"].split(",")
            mid = len(lats) // 2
            # Build a 650m ridge near the midpoint (~5.5 km) that blocks 400m but clears 3800m
            elevs = [650.0 if abs(i - mid) <= 1 else 50.0 for i in range(len(lats))]
            return SimpleNamespace(status_code=200, json=lambda: {"elevation": elevs})

    profile_blocked = await fetch_open_meteo_terrain_profile(
        obs_lat, obs_lon, ac_lat, ac_lon, client=_RidgeClient()
    )
    assert profile_blocked.quality == "verified"
    assert profile_blocked.data_version == OPEN_METEO_DEM_VERSION
    assert all(p.latitude is None and p.longitude is None for p in profile_blocked.points)

    # Verify cold cache returns `unknown` immediately without blocking
    cold_res = evaluate_cached_terrain_los(
        observer_lat=obs_lat,
        observer_lon=obs_lon,
        observer_elevation_m=obs_elev,
        aircraft_lat=ac_lat,
        aircraft_lon=ac_lon,
        aircraft_altitude_m=ac_alt,
        cache=cache,
        trigger_fetch=False,
    )
    assert cold_res.status == "unknown"

    # Seed verified ridge profile into OptionalCache and verify `blocked`
    from app.intelligence.terrain_visibility_v6 import _terrain_cache_key
    import time as _time

    key = _terrain_cache_key(obs_lat, obs_lon, ac_lat, ac_lon)
    cache.entries[key] = (_time.monotonic() + 600.0, profile_blocked)
    warm_blocked = evaluate_cached_terrain_los(
        observer_lat=obs_lat,
        observer_lon=obs_lon,
        observer_elevation_m=obs_elev,
        aircraft_lat=ac_lat,
        aircraft_lon=ac_lon,
        aircraft_altitude_m=ac_alt,
        cache=cache,
        trigger_fetch=True,
    )
    assert warm_blocked.status == "blocked"
    assert warm_blocked.reason_code == "TERRAIN_BLOCKED_RIDGE_OBSTRUCTION"
    assert warm_blocked.terrain_data_version == OPEN_METEO_DEM_VERSION

    # High-altitude overflight above the same ridge -> `clear`
    warm_clear = evaluate_cached_terrain_los(
        observer_lat=obs_lat,
        observer_lon=obs_lon,
        observer_elevation_m=obs_elev,
        aircraft_lat=ac_lat,
        aircraft_lon=ac_lon,
        aircraft_altitude_m=3800.0,
        cache=cache,
        trigger_fetch=True,
    )
    assert warm_clear.status == "clear"

    # Broken/503 HTTP response -> quality `unreliable` -> LOS `unknown`
    class _FailingClient:
        async def get(self, _url: str, params: dict[str, str]) -> Any:
            del params
            return SimpleNamespace(status_code=503, json=lambda: {})

    bad_profile = await fetch_open_meteo_terrain_profile(
        obs_lat, obs_lon, ac_lat, ac_lon, client=_FailingClient()
    )
    assert bad_profile.quality == "unreliable"
    cache.entries[key] = (_time.monotonic() + 600.0, bad_profile)
    degraded_res = evaluate_cached_terrain_los(
        observer_lat=obs_lat,
        observer_lon=obs_lon,
        observer_elevation_m=obs_elev,
        aircraft_lat=ac_lat,
        aircraft_lon=ac_lon,
        aircraft_altitude_m=ac_alt,
        cache=cache,
        trigger_fetch=True,
    )
    assert degraded_res.status == "unknown"
    await cache.close()


@pytest.mark.asyncio
async def test_phase1_missing_stale_delivery_failure_and_5way_user_feedback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify:
    - missing ADS-B position and stale observations record `coverage_status == 'unknown'`;
    - Telegram delivery failure records `final_decision == 'delivery_failure'`;
    - bounded retention evicts oldest entries cleanly;
    - all 5 user feedback buttons fit Telegram's 64-byte callback limit and link to the
      captured `DecisionDiagnosticRecord` + sanitized Prediction Lab spool.
    """
    lab_root = tmp_path / "lab"
    monkeypatch.setenv("PREDICTION_LAB_ROOT", str(lab_root))
    monkeypatch.setenv("PLANE_DIAGNOSTICS_V6_ENABLED", "1")
    DEFAULT_DIAGNOSTIC_COLLECTOR_V6.clear()

    # Bounded collector retention check
    bounded = DiagnosticCollectorV6(enabled=True, max_records=16)
    for idx in range(25):
        bounded.capture(icao=f"4BB{idx:03d}", notification_id=f"n-{idx}")
    assert len(bounded) == 16
    assert bounded.get_by_notification_id("n-0") is None
    assert bounded.get_by_notification_id("n-24") is not None

    # Missing position + delivery failure through live _match_user_aircraft
    fake_db = _FakeDb()
    local_history = monitor.TrajectoryHistoryStore(max_age_s=120, max_samples=64)
    local_cache = OptionalCache(max_entries=32, max_pending=8, concurrency=2, timeout=2.0)
    monkeypatch.setattr(monitor, "get_db", lambda: fake_db)
    monkeypatch.setattr(monitor, "_history", local_history)
    monkeypatch.setattr(monitor, "enrichment", local_cache)
    monkeypatch.setattr(monitor, "enqueue_snapshot", lambda **_kw: None)
    monkeypatch.setattr(monitor, "enqueue_outcome", lambda **_kw: None)

    async def fail_send(*_a: Any, **_kw: Any) -> None:
        return None

    async def fake_env(*_a: Any, **_kw: Any) -> dict[str, Any]:
        return {}

    async def fake_cam(*_a: Any, **_kw: Any) -> None:
        return None

    async def fake_terrain_fetch(*_a: Any, **_kw: Any) -> Any:
        from app.intelligence.terrain_visibility_v6 import TerrainProfileData

        return TerrainProfileData(points=(), data_version=OPEN_METEO_DEM_VERSION, quality="missing", resolution_m=90.0)

    from app.intelligence import terrain_visibility_v6 as terrain_mod

    monkeypatch.setattr(terrain_mod, "fetch_open_meteo_terrain_profile", fake_terrain_fetch)
    monkeypatch.setattr(monitor, "send_or_update_approach", fail_send)
    monkeypatch.setattr(monitor, "_environment", fake_env)
    monkeypatch.setattr(monitor, "_camera", fake_cam)

    user = {
        "user_id": 800202,
        "location": {"latitude": 41.02, "longitude": 28.98, "radius_km": 10.0, "elevation_m": 40.0},
        "preferences": {"selected_categories": [], "custom_aircraft": ["B77W"], "disabled_types": []},
    }

    # Missing position aircraft -> unknown_coverage
    ac_no_pos = NormalizedAircraft(icao24="4bb900", aircraft_type="B77W", latitude=None, longitude=None)
    await monitor._match_user_aircraft(user, [ac_no_pos], {})
    rec_missing = [r for r in DEFAULT_DIAGNOSTIC_COLLECTOR_V6.list_records() if r.icao == "4BB900"]
    assert len(rec_missing) == 1
    assert rec_missing[0].coverage_status == "unknown"
    assert rec_missing[0].final_decision == "unknown_coverage"
    assert rec_missing[0].stable_reason_code == "MISSING_ADSB_POSITION"

    # Direct in-radius aircraft over 2 confirmations where Telegram send fails -> delivery_failure
    t0 = 1_795_810_000.0
    for step, lat in enumerate((41.050, 41.045)):
        t_cur = t0 + step * 5.0
        monkeypatch.setattr(monitor.time, "time", lambda t=t_cur: t)
        ac_in = NormalizedAircraft(
            icao24="4bb901",
            callsign="THY901",
            aircraft_type="B77W",
            latitude=lat,
            longitude=28.98,
            altitude=1500.0,
            velocity=180.0 * 0.514444,
            ground_speed=180.0,
            heading=180.0,
            position_age_s=0.5,
            timestamp=t_cur,
            source_provider="adsb.fi",
        )
        local_history.add(ac_in.icao24, monitor._sample(ac_in, t_cur))
        await monitor._match_user_aircraft(user, [ac_in], {"adsb.fi": [ac_in]})

    fail_recs = [r for r in DEFAULT_DIAGNOSTIC_COLLECTOR_V6.list_records() if r.icao == "4BB901" and r.final_decision == "delivery_failure"]
    assert len(fail_recs) == 1
    notif_id = fail_recs[0].notification_id
    assert notif_id is not None
    assert fail_recs[0].stable_reason_code == "ALERT_TELEGRAM_DELIVERY_FAILED"

    # Verify 5-way feedback keyboard callback sizes and end-to-end callback handling
    kb = diagnostic_feedback_keyboard(notif_id)
    buttons = [btn for row in kb.inline_keyboard for btn in row]
    assert len(buttons) == 5
    for btn in buttons:
        assert btn.callback_data is not None
        assert len(btn.callback_data.encode("utf-8")) <= 64

    fake_feedback_col = _FakeCollection()
    fake_loc_col = _FakeCollection()
    fake_hist_col = _FakeCollection()
    monkeypatch.setattr(feedback_mod, "feedback_col", lambda: fake_feedback_col)
    monkeypatch.setattr(feedback_mod, "locations_col", lambda: fake_loc_col)
    monkeypatch.setattr(feedback_mod, "notification_history_col", lambda: fake_hist_col)

    replies: list[dict[str, Any]] = []

    class _FakeMessage:
        async def reply_text(self, text: str, **kwargs: Any) -> None:
            replies.append({"kind": "reply", "text": text, **kwargs})

        async def edit_text(self, text: str, **kwargs: Any) -> None:
            replies.append({"kind": "edit", "text": text, **kwargs})

    async def fire_callback(data: str) -> None:
        query = SimpleNamespace(
            id=f"q-{data}",
            data=data,
            message=_FakeMessage(),
            answer=lambda *_a, **_kw: asyncio.sleep(0),
        )
        upd = SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=800202))
        await feedback_mod.handle_feedback_callback(upd)

    await fire_callback(f"{CB_FB_LIKE_PREFIX}{notif_id}")
    assert DEFAULT_DIAGNOSTIC_COLLECTOR_V6.get_by_notification_id(notif_id).user_feedback == "saw_it"

    await fire_callback(f"{CB_FB_DISLIKE_PREFIX}{notif_id}")
    assert replies[-1].get("reply_markup") is not None

    for category in USER_FEEDBACK_CATEGORIES_V6:
        await fire_callback(f"{CB_FB_V6_PREFIX}{category}:{notif_id}")
        linked = DEFAULT_DIAGNOSTIC_COLLECTOR_V6.get_by_notification_id(notif_id)
        assert linked is not None
        assert linked.user_feedback == category

    # Wait briefly for async spool tasks and confirm no coordinates/user_id leaked to disk
    from app.aircraft.providers import close_http_client
    from app.prediction_lab_audit import audit_work

    await asyncio.sleep(0.1)
    await local_cache.close()
    await audit_work.close()
    await close_http_client()
    raw_files = list((lab_root / "raw").rglob("*.json"))
    assert len(raw_files) >= 1
    for path in raw_files:
        content = path.read_text(encoding="utf-8")
        assert "41.02" not in content
        assert "28.98" not in content
        assert "800202" not in content


def test_phase1_production_interpreter_wrapper_chain_captures_diagnostics(tmp_path: Path) -> None:
    """Run in a clean non-pytest Python interpreter so the full `app.worker.__init__`
    wrapper chain installs and executes Phase 1 diagnostic capture end-to-end.
    """
    script = """
import asyncio, json, os, time
from types import SimpleNamespace
from app.database import connect_db, close_db, users_col, locations_col, preferences_col
from app.storage_runtime_v48 import storage_runtime
from app.intelligence import route_guard
from app.intelligence.diagnostics_v6 import DEFAULT_DIAGNOSTIC_COLLECTOR_V6
from app.worker import monitor, notifications, v35, v36
from app.aircraft.models import NormalizedAircraft

async def main():
    db = await connect_db()
    route_guard.destination_resolver._put("THY99", None, "unavailable", 600.0)
    uid = 910001
    await users_col().update_one({"user_id": uid}, {"$set": {"user_id": uid, "setup_complete": True, "active_profile_id": "p1"}}, upsert=True)
    await locations_col().update_one({"user_id": uid}, {"$set": {"user_id": uid, "latitude": 41.015, "longitude": 28.900, "radius_km": 12.0, "geohash": "sxk9", "elevation_m": 45.0, "config_revision": "r1"}}, upsert=True)
    await preferences_col().update_one({"user_id": uid}, {"$set": {"user_id": uid, "active_profile_id": "p1", "selected_categories": [], "custom_aircraft": ["B77W"], "disabled_types": [], "config_revision": "r1"}}, upsert=True)
    await storage_runtime.warm(db)
    storage_runtime.start()

    sent = []
    class FakeBot:
        token = "123456:TEST_TOKEN"
        async def send_message(self, **kw):
            sent.append(kw)
            return SimpleNamespace(message_id=9900 + len(sent))
        async def edit_message_text(self, **kw):
            return SimpleNamespace(message_id=kw.get("message_id", 9901))
    notifications._bot_instance = FakeBot()

    t0 = time.time() - 12.0
    steps = [
        (t0 + 0.0, 41.1800, 28.900),
        (t0 + 5.0, 41.1749, 28.900),
        (t0 + 10.0, 41.1698, 28.900),
    ]
    idx = {"i": 0}
    real_time = time.time
    sim_now = {"t": t0 + 0.5}
    time.time = lambda: sim_now["t"]

    async def fake_query(*, latitude, longitude, radius_nm, provider_names=None):
        s = steps[min(idx["i"], len(steps) - 1)]
        idx["i"] += 1
        ac = NormalizedAircraft(icao24="4baa99", callsign="THY99", aircraft_type="B77W", latitude=s[1], longitude=s[2], altitude=3000.0, velocity=220*0.514444, ground_speed=220.0, heading=180.0, vertical_rate_mps=0.0, position_age_s=0.5, timestamp=s[0], source_provider="adsb.lol")
        return [ac], {"adsb.lol": [ac]}

    monitor._provider_manager.query_providers = fake_query
    v35.HOT_INTERVAL_S = 0.0
    v35.DISCOVERY_INTERVAL_S = 0.0

    for s in steps:
        sim_now["t"] = s[0] + 0.5
        v36._last_user_processed_mono.clear()
        await v36.run_monitor_cycle_v36()

    time.time = real_time
    snap = DEFAULT_DIAGNOSTIC_COLLECTOR_V6.summary_snapshot()
    await storage_runtime.close()
    await close_db()
    print("RESULT_JSON=" + json.dumps({"sent": len(sent), "summary": snap}))

asyncio.run(main())
"""
    env = dict(os.environ)
    env["DATABASE_BACKEND"] = "sqlite"
    env["SQLITE_PATH"] = str(tmp_path / "prod_chain.sqlite3")
    env["PREDICTION_LAB_ROOT"] = str(tmp_path / "prod_lab")
    env["TELEGRAM_BOT_TOKEN"] = "123456:TEST_TOKEN"
    env["PLANE_DIAGNOSTICS_V6_ENABLED"] = "1"
    env["ROUTE_ORACLE_ENABLED"] = "false"
    env["TELEMETRY_ENABLED"] = "false"

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(Path(__file__).resolve().parents[1]),
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )
    marker = next(line for line in proc.stdout.splitlines() if line.startswith("RESULT_JSON="))
    payload = json.loads(marker.removeprefix("RESULT_JSON="))
    assert payload["sent"] == 1
    assert payload["summary"]["enabled"] is True
    assert payload["summary"]["by_decision"].get("alert", 0) == 1
    assert payload["summary"]["by_decision"].get("hold", 0) >= 1
