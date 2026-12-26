"""Comprehensive unit, integration & adversarial tests for Plane Alerts v6.8 Route Oracle."""
from __future__ import annotations

import asyncio
from dataclasses import replace as dc_replace
from datetime import date, datetime, timedelta, timezone
import gzip
import io
import json
from pathlib import Path
import tarfile
import time
from typing import Any
from unittest.mock import patch
from urllib.error import HTTPError

import httpx
import pytest

from app.intelligence.route_oracle_client_v68 import (
    RouteOracleClient,
    compute_dynamic_search_timeout_s,
)
from app.intelligence.route_oracle_fallback_v68 import LocalRegionalRouteFallback
from app.route_oracle import (
    ANOMALY_GO_AROUND,
    AdsbLolArchiveDiscovery,
    DiscoveredRelease,
    FlightLeg,
    LiveSampleInput,
    Next60AircraftInput,
    ReleaseAsset,
    RouteIndexStore,
    RouteOracleEngine,
    RouteOracleQuery,
    TracePoint,
    decode_track_blob,
    detect_historical_anomalies,
    detect_live_go_around,
    encode_track_blob,
    is_active_current_flight_leg,
    iter_trace_jsons_from_stream,
    segment_readsb_trace,
    simplify_leg_points,
    stitch_midnight_legs,
)
from app.route_oracle.geo_math import destination_point
from app.settings_cli import load_host_settings, main as settings_cli_main


def _make_straight_or_turning_leg(
    *,
    utc_date: str,
    callsign: str,
    start_ts: float,
    start_lat: float,
    start_lon: float,
    initial_hdg: float,
    turn_after_km: float | None = None,
    turn_delta_deg: float = 0.0,
    total_km: float = 45.0,
    step_km: float = 1.5,
    gs_kt: float = 240.0,
    alt_start_ft: float = 7000.0,
    alt_end_ft: float = 1200.0,
    dest_icao: str = "LTFM",
    origin_icao: str = "EGLL",
    icao24: str = "4baa01",
    go_around_at_km: float | None = None,
) -> FlightLeg:
    """Synthesize a physically realistic historical flight leg with optional turn or go-around."""
    pts: list[TracePoint] = []
    lat, lon = start_lat, start_lon
    hdg = initial_hdg % 360.0
    gs_kms = gs_kt * 0.0005144444444444444
    n_steps = max(8, int(round(total_km / step_km)))
    t = start_ts
    turned = False
    ga_idx: int | None = None
    ga_lat: float | None = None
    ga_lon: float | None = None

    for k in range(n_steps + 1):
        d_km = k * step_km
        if turn_after_km is not None and not turned and d_km >= turn_after_km:
            hdg = (initial_hdg + turn_delta_deg) % 360.0
            turned = True

        frac = d_km / max(1.0, total_km)
        if go_around_at_km is not None:
            if d_km < go_around_at_km:
                alt = max(900.0, alt_start_ft - (alt_start_ft - 900.0) * (d_km / max(1.0, go_around_at_km)))
                vr = -900.0
            elif d_km == go_around_at_km or ga_idx is None:
                alt = 850.0
                vr = 1600.0
                ga_idx = k
                ga_lat = lat
                ga_lon = lon
                # Climb straight past airport over observer!
                hdg = initial_hdg % 360.0
            else:
                alt = 850.0 + (d_km - go_around_at_km) * 350.0
                vr = 1800.0
        else:
            alt = alt_start_ft + (alt_end_ft - alt_start_ft) * frac
            vr = -750.0 if alt_end_ft < alt_start_ft else 0.0

        pts.append(
            TracePoint(
                timestamp=t,
                latitude=lat,
                longitude=lon,
                altitude_ft=alt,
                ground_speed_kt=gs_kt,
                track_deg=hdg,
                vertical_rate_fpm=vr,
            )
        )
        lat, lon = destination_point(lat, lon, hdg, step_km)
        t += step_km / gs_kms

    return FlightLeg(
        leg_id=f"{utc_date}-{callsign}-{icao24}-{int(start_ts)}",
        utc_date=utc_date,
        callsign=callsign,
        origin_icao=origin_icao,
        dest_icao=dest_icao,
        start_ts=pts[0].timestamp,
        end_ts=pts[-1].timestamp,
        min_lat=min(p.latitude for p in pts),
        max_lat=max(p.latitude for p in pts),
        min_lon=min(p.longitude for p in pts),
        max_lon=max(p.longitude for p in pts),
        iata_season="winter",
        dominant_heading_sector="E",
        wind_regime="N",
        anomaly_flags=ANOMALY_GO_AROUND if ga_idx is not None else 0,
        go_around_idx=ga_idx,
        go_around_lat=ga_lat,
        go_around_lon=ga_lon,
        go_around_airport_icao=dest_icao if ga_idx is not None else "",
        points=pts,
        icao24_hint=icao24,
    )


def test_dynamic_adsblol_discovery_and_year_rollover():
    """Verifies discovery starts at adsb.lol docs, follows globe_history redirect, and handles 2026->2027."""
    disc = AdsbLolArchiveDiscovery(github_token="")

    def fake_get(url: str, *, headers=None, timeout_s=12.0):
        if "historical.md" in url:
            return (200, url, {}, "**everything is here:** <https://github.com/adsblol/globe_history>")
        if url == "https://github.com/adsblol/globe_history":
            return (200, "https://github.com/adsblol/globe_history_2027", {}, "")
        if "/orgs/adsblol/repos" in url:
            payload = [
                {"name": "globe_history_2025", "full_name": "adsblol/globe_history_2025"},
                {"name": "globe_history_2026", "full_name": "adsblol/globe_history_2026"},
                {"name": "globe_history_2027", "full_name": "adsblol/globe_history_2027"},
            ]
            return (200, url, {"etag": '"e1"'}, json.dumps(payload))
        if "v2026.12.11-planes-readsb-prod-0" in url:
            # Simulate truncated prod-0 (<35% of staging-0) so staging-0 is chosen automatically!
            rel = {
                "tag_name": "v2026.12.11-planes-readsb-prod-0",
                "published_at": "2026-12-12T03:00:00Z",
                "assets": [{"name": "v2026.12.11-planes-readsb-prod-0.tar", "size": 120_000_000, "browser_download_url": "https://example/p0.tar"}],
            }
            return (200, url, {}, json.dumps(rel))
        if "v2026.12.11-planes-readsb-prod-1" in url:
            raise HTTPError(url, 404, "Not Found", {}, None)
        if "v2026.12.11-planes-readsb-staging-0" in url:
            rel = {
                "tag_name": "v2026.12.11-planes-readsb-staging-0",
                "published_at": "2026-12-12T03:30:00Z",
                "assets": [
                    {"name": "v2026.12.11-planes-readsb-staging-0.tar.ab", "size": 1_200_000_000, "browser_download_url": "https://example/s0.tar.ab"},
                    {"name": "v2026.12.11-planes-readsb-staging-0.tar.aa", "size": 2_000_000_000, "browser_download_url": "https://example/s0.tar.aa"},
                ],
            }
            return (200, url, {}, json.dumps(rel))
        raise AssertionError(f"Unexpected URL: {url}")

    with patch("app.route_oracle.discovery._http_get_text", side_effect=fake_get):
        repos = disc.discover_repositories(force_refresh=True)
        assert disc.active_repo == "adsblol/globe_history_2027"
        assert repos[2025] == "adsblol/globe_history_2025"
        assert repos[2026] == "adsblol/globe_history_2026"
        assert repos[2027] == "adsblol/globe_history_2027"

        # Rolling 365-day date span on 2026-12-11 crosses cleanly back to 2025-12-11
        dates = disc.rolling_dates(days=365, reference_utc=datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc))
        assert dates[0] == date(2026, 12, 10)
        assert dates[-1] == date(2025, 12, 11)
        assert disc.repo_for_date(date(2025, 12, 11)) == "adsblol/globe_history_2025"
        assert disc.repo_for_date(date(2026, 12, 10)) == "adsblol/globe_history_2026"

        # Truncated prod-0 falls back to staging-0 with ordered .tar.aa then .tar.ab
        rel = disc.resolve_release_for_date(date(2026, 12, 11))
        assert rel is not None
        assert rel.source_variant == "staging-0"
        assert [a.name for a in rel.assets] == [
            "v2026.12.11-planes-readsb-staging-0.tar.aa",
            "v2026.12.11-planes-readsb-staging-0.tar.ab",
        ]


def test_zero_disk_streaming_tar_and_leg_segmentation_and_midnight_stitch():
    """Tests streaming gzipped readsb trace extraction, flags&2 leg split, and UTC-midnight stitching."""
    base_ts_day1 = datetime(2026, 12, 10, 23, 45, 0, tzinfo=timezone.utc).timestamp()
    base_ts_day2 = datetime(2026, 12, 11, 0, 0, 15, tzinfo=timezone.utc).timestamp()

    # Build a synthetic readsb trace with TWO legs (different callsigns + flags&2) on day 1
    lat, lon = 41.0, 28.5
    trace_rows = []
    for k in range(10):
        trace_rows.append([k * 30.0, lat, lon + k * 0.02, 18000 - k * 500, 320.0, 90.0, 0, -900, {"flight": "THY100  ", "wd": 10, "ws": 25}])
    # Second leg crossing UTC midnight with flags&2=2
    lat2, lon2 = 41.2, 28.6
    for k in range(12):
        flags = 2 if k == 0 else 0
        trace_rows.append([360.0 + k * 45.0, lat2, lon2 + k * 0.03, 24000, 420.0, 90.0, flags, 0, {"flight": "THY999  ", "wd": 15, "ws": 30}])

    payload_day1 = {"icao": "4baa77", "timestamp": base_ts_day1, "trace": trace_rows}

    # Package as gzipped JSON inside a tar stream (mirroring adsb.lol globe_history)
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w") as tf:
        gz_bytes = gzip.compress(json.dumps(payload_day1).encode("utf-8"))
        info = tarfile.TarInfo(name="./traces/77/trace_full_4baa77.json")
        info.size = len(gz_bytes)
        tf.addfile(info, io.BytesIO(gz_bytes))
    tar_buf.seek(0)

    extracted = list(iter_trace_jsons_from_stream(tar_buf))
    assert len(extracted) == 1
    name, decoded_payload = extracted[0]
    assert name == "traces/77/trace_full_4baa77.json"

    legs_d1 = segment_readsb_trace(decoded_payload, utc_date="2026-12-10", airport_lookup=lambda *_: None)
    assert len(legs_d1) == 2
    assert {l.callsign for l in legs_d1} == {"THY100", "THY999"}
    tail_leg = [l for l in legs_d1 if l.callsign == "THY999"][0]

    # Day 2 continuation right after 00:00 UTC
    last_pt = tail_leg.points[-1]
    trace_d2 = [
        [k * 45.0, last_pt.latitude, last_pt.longitude + (k + 1) * 0.03, 24000, 420.0, 90.0, 0, 0, {"flight": "THY999  "}]
        for k in range(10)
    ]
    legs_d2 = segment_readsb_trace(
        {"icao": "4baa77", "timestamp": base_ts_day2, "trace": trace_d2},
        utc_date="2026-12-11",
        airport_lookup=lambda *_: None,
    )
    assert len(legs_d2) == 1
    stitched = stitch_midnight_legs(tail_leg, legs_d2[0], airport_lookup=lambda *_: None)
    assert stitched is not None
    assert stitched.callsign == "THY999"
    assert stitched.start_ts == tail_leg.start_ts
    assert stitched.end_ts == legs_d2[0].end_ts


def test_track_codec_preserves_turns_and_go_around_index():
    """Verify turn-preserving simplification + zlib binary round-trip preserves exact geometry."""
    leg = _make_straight_or_turning_leg(
        utc_date="2026-12-10",
        callsign="THY1017",
        start_ts=1796900000.0,
        start_lat=41.25,
        start_lon=28.50,
        initial_hdg=90.0,
        go_around_at_km=18.0,
        total_km=36.0,
    )
    assert leg.go_around_idx is not None
    simplified, idx_map = simplify_leg_points(leg.points, preserve_indices={leg.go_around_idx})
    assert leg.go_around_idx in idx_map
    blob = encode_track_blob(simplified)
    restored = decode_track_blob(blob)
    assert len(restored) == len(simplified)
    ga_restored = restored[idx_map[leg.go_around_idx]]
    assert abs(ga_restored.latitude - leg.points[leg.go_around_idx].latitude) < 1e-4
    assert abs(ga_restored.longitude - leg.points[leg.go_around_idx].longitude) < 1e-4


def test_timezone_aware_current_flight_exclusion():
    """Excludes current active flight (even across UTC midnight) while KEEPING ~23h prior flight on same date."""
    # Suppose it is 2026-12-14 01:30 UTC (04:30 Istanbul UTC+3; 17:30 Dec 13 Los Angeles UTC-8)
    now_utc = datetime(2026, 12, 14, 1, 30, 0, tzinfo=timezone.utc).timestamp()

    # Active leg started 23:40 UTC Dec 13 (straddling UTC midnight!) -> MUST EXCLUDE
    active_midnight_leg = _make_straight_or_turning_leg(
        utc_date="2026-12-13",
        callsign="THY1017",
        start_ts=now_utc - 2.0 * 3600.0,
        start_lat=41.25,
        start_lon=28.50,
        initial_hdg=90.0,
        icao24="4baa99",
    )
    assert is_active_current_flight_leg(
        active_midnight_leg,
        now_utc=now_utc,
        live_icao24="4baa99",
        live_callsign="THY1017",
    ) is True

    # Completed flight from 23.5 hours earlier (02:00 UTC Dec 13 = same local date Dec 13 in UTC-8!) -> MUST INCLUDE
    prior_completed_leg = _make_straight_or_turning_leg(
        utc_date="2026-12-13",
        callsign="THY1017",
        start_ts=now_utc - 23.5 * 3600.0,
        start_lat=41.25,
        start_lon=28.50,
        initial_hdg=90.0,
        icao24="4baa11",
    )
    assert is_active_current_flight_leg(
        prior_completed_leg,
        now_utc=now_utc,
        live_icao24="4baa99",
        live_callsign="THY1017",
    ) is False


def test_ltfm_turn_away_go_around_isolation_and_live_go_around_trigger(tmp_path: Path):
    """Core mystery test: 7 LTFM turn-aways + 1 historical go-around over user.

    - Normal live approach -> SUPPRESS_TURN_EXPECTED (go-around isolated, NOT false-alerting!)
    - Live go-around climb -> CONFIRM_NOTIFY (ORACLE_LIVE_GO_AROUND_CONFIRMED!)
    """
    store = RouteIndexStore(tmp_path / "oracle_db", max_bytes=200 * 1024 * 1024, rolling_days=365)
    now_dt = datetime(2026, 12, 14, 14, 0, 0, tzinfo=timezone.utc)
    now_ts = now_dt.timestamp()

    # Geometry: plane starts at (41.25, 28.40) heading 090E; user sits 30 km East (41.25, ~28.76), radius 4 km.
    # Normal LTFM flights turn SOUTH (180 deg, delta +90) at 18 km East (well before user!)
    start_lat, start_lon = 41.25, 28.40
    user_lat, user_lon = destination_point(start_lat, start_lon, 90.0, 30.0)
    ltfm_lat, ltfm_lon = destination_point(start_lat, start_lon, 90.0, 18.0)

    # 6 normal turn-away days + 1 go-around day within last 7 days
    for offset in range(1, 7):
        d = (now_dt.date() - timedelta(days=offset)).isoformat()
        leg = _make_straight_or_turning_leg(
            utc_date=d,
            callsign="THY1017",
            start_ts=now_ts - offset * 86400.0,
            start_lat=start_lat,
            start_lon=start_lon,
            initial_hdg=90.0,
            turn_after_km=18.0,
            turn_delta_deg=90.0,
            total_km=36.0,
            dest_icao="LTFM",
            icao24=f"4baa0{offset}",
        )
        store.write_day_partition(d, [leg], reference_utc=now_dt)

    # Day 7 had a go-around at 18 km East that climbed straight over the user at 30 km East!
    d7 = (now_dt.date() - timedelta(days=7)).isoformat()
    ga_leg = _make_straight_or_turning_leg(
        utc_date=d7,
        callsign="THY1017",
        start_ts=now_ts - 7 * 86400.0,
        start_lat=start_lat,
        start_lon=start_lon,
        initial_hdg=90.0,
        go_around_at_km=18.0,
        total_km=38.0,
        dest_icao="LTFM",
        icao24="4baa99",
    )
    store.write_day_partition(d7, [ga_leg])

    def fake_airport_lookup(lat: float, lon: float, max_km: float = 14.0):
        return ("LTFM", ltfm_lat, ltfm_lon, 325.0)

    engine = RouteOracleEngine(store, airport_lookup=fake_airport_lookup)

    # 1) Normal descending live approach at 6 km East (12 km BEFORE the turn point!)
    ac_lat, ac_lon = destination_point(start_lat, start_lon, 90.0, 6.0)
    q_normal = RouteOracleQuery(
        callsign="THY1017",
        icao24="4baaff",  # Different airframe! Route-based, never aircraft-based!
        now_utc=now_ts,
        latitude=ac_lat,
        longitude=ac_lon,
        altitude_ft=5800.0,
        ground_speed_kt=240.0,
        track_deg=90.0,
        vertical_rate_fpm=-800.0,
        user_lat=user_lat,
        user_lon=user_lon,
        alert_radius_km=4.0,
        live_eta_to_cpa_s=195.0,
        live_projected_cpa_km=0.2,
        live_current_distance_km=24.0,
        dest_icao="LTFM",
    )
    dec_normal = engine.evaluate_route(q_normal)
    assert dec_normal.action == "SUPPRESS_TURN_EXPECTED"
    assert dec_normal.tier_used == "7d"
    assert dec_normal.isolated_go_around_count == 1
    assert dec_normal.live_go_around_detected is False
    assert dec_normal.weighted_hit_probability == 0.0
    assert dec_normal.last_turn_point is not None
    assert 9.0 <= dec_normal.last_turn_point.distance_from_aircraft_km <= 14.5

    # 2) Now suppose the LIVE plane actually executes a go-around right at 18 km East (descended to 900 ft then climbing +1700 fpm!)
    ga_now_lat, ga_now_lon = destination_point(start_lat, start_lon, 90.0, 18.0)
    s1_lat, s1_lon = destination_point(start_lat, start_lon, 90.0, 13.0)
    s2_lat, s2_lon = destination_point(start_lat, start_lon, 90.0, 15.5)
    s3_lat, s3_lon = destination_point(start_lat, start_lon, 90.0, 17.0)
    q_live_ga = RouteOracleQuery(
        callsign="THY1017",
        icao24="4baaff",
        now_utc=now_ts,
        latitude=ga_now_lat,
        longitude=ga_now_lon,
        altitude_ft=1550.0,
        ground_speed_kt=210.0,
        track_deg=90.0,
        vertical_rate_fpm=1700.0,
        user_lat=user_lat,
        user_lon=user_lon,
        alert_radius_km=4.0,
        live_eta_to_cpa_s=110.0,
        live_projected_cpa_km=0.1,
        live_current_distance_km=12.0,
        dest_icao="LTFM",
        recent_samples=[
            LiveSampleInput(timestamp=now_ts - 60, latitude=s1_lat, longitude=s1_lon, altitude_ft=2100.0, track_deg=90.0),
            LiveSampleInput(timestamp=now_ts - 35, latitude=s2_lat, longitude=s2_lon, altitude_ft=1300.0, track_deg=90.0),
            LiveSampleInput(timestamp=now_ts - 15, latitude=s3_lat, longitude=s3_lon, altitude_ft=900.0, track_deg=90.0),
            LiveSampleInput(timestamp=now_ts, latitude=ga_now_lat, longitude=ga_now_lon, altitude_ft=1550.0, track_deg=90.0),
        ],
    )
    assert detect_live_go_around(
        q_live_ga.recent_samples,
        ga_now_lat,
        ga_now_lon,
        1550.0,
        1700.0,
        airport_lookup=fake_airport_lookup,
    ) is True
    dec_ga = engine.evaluate_route(q_live_ga)
    assert dec_ga.live_go_around_detected is True
    assert dec_ga.isolated_go_around_count == 1
    assert dec_ga.action == "CONFIRM_NOTIFY"
    assert dec_ga.reason_code == "ORACLE_LIVE_GO_AROUND_CONFIRMED"


def test_mixed_branches_hold_until_t_last_and_confirm_after_passing(tmp_path: Path):
    """Mixed branches (50% straight over user, 50% late turn away) hold until T_last, then confirm."""
    store = RouteIndexStore(tmp_path / "mixed_db", max_bytes=200 * 1024 * 1024, rolling_days=365)
    now_dt = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
    now_ts = now_dt.timestamp()
    start_lat, start_lon = 51.40, -0.80
    user_lat, user_lon = destination_point(start_lat, start_lon, 90.0, 34.0)

    # 3 days go straight over user; 3 days turn away at 20 km East (14 km before user)
    for offset in range(1, 7):
        d = (now_dt.date() - timedelta(days=offset)).isoformat()
        turns = (offset % 2 == 0)
        leg = _make_straight_or_turning_leg(
            utc_date=d,
            callsign="BAW456",
            start_ts=now_ts - offset * 86400.0,
            start_lat=start_lat,
            start_lon=start_lon,
            initial_hdg=90.0,
            turn_after_km=20.0 if turns else None,
            turn_delta_deg=-85.0 if turns else 0.0,
            total_km=42.0,
            dest_icao="EGLL",
            icao24=f"400a0{offset}",
        )
        store.write_day_partition(d, [leg], reference_utc=now_dt)

    engine = RouteOracleEngine(store, airport_lookup=lambda *_: None)

    # At 8 km East (12 km BEFORE T_last) -> must HOLD_UNTIL_LAST_TURN!
    pre_lat, pre_lon = destination_point(start_lat, start_lon, 90.0, 8.0)
    dec_pre = engine.evaluate_route(
        RouteOracleQuery(
            callsign="BAW456",
            icao24="400aff",
            now_utc=now_ts,
            latitude=pre_lat,
            longitude=pre_lon,
            altitude_ft=5500.0,
            ground_speed_kt=240.0,
            track_deg=90.0,
            vertical_rate_fpm=-500.0,
            user_lat=user_lat,
            user_lon=user_lon,
            alert_radius_km=5.0,
            live_eta_to_cpa_s=210.0,
            live_projected_cpa_km=0.1,
            live_current_distance_km=26.0,
        )
    )
    assert dec_pre.action == "HOLD_UNTIL_LAST_TURN"
    assert dec_pre.last_turn_point is not None
    assert 9.0 <= dec_pre.last_turn_point.distance_from_aircraft_km <= 15.0

    # Now at 27 km East (7 km PAST T_last, still heading 090E straight toward user!) -> only HIT branches match -> CONFIRM_NOTIFY!
    post_lat, post_lon = destination_point(start_lat, start_lon, 90.0, 27.0)
    dec_post = engine.evaluate_route(
        RouteOracleQuery(
            callsign="BAW456",
            icao24="400aff",
            now_utc=now_ts,
            latitude=post_lat,
            longitude=post_lon,
            altitude_ft=3200.0,
            ground_speed_kt=240.0,
            track_deg=90.0,
            vertical_rate_fpm=-500.0,
            user_lat=user_lat,
            user_lon=user_lon,
            alert_radius_km=5.0,
            live_eta_to_cpa_s=55.0,
            live_projected_cpa_km=0.1,
            live_current_distance_km=7.0,
        )
    )
    assert dec_post.action == "CONFIRM_NOTIFY"
    assert dec_post.weighted_hit_probability is not None and dec_post.weighted_hit_probability >= 0.90


def test_rolling_365d_cross_year_waterfall_and_od_corridor_fallback(tmp_path: Path):
    """Tests escalation from 7d -> 30d -> rolling 365d (2025-12-15 on 2026-12-11) + O->D fallback."""
    store = RouteIndexStore(tmp_path / "yr_db", max_bytes=200 * 1024 * 1024, rolling_days=365)
    now_dt = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
    now_ts = now_dt.timestamp()
    start_lat, start_lon = 48.10, 11.20
    user_lat, user_lon = destination_point(start_lat, start_lon, 90.0, 26.0)

    # Put 3 legs of DLH777 back in December 2025 (361..359 days ago, inside rolling 365d window!)
    for days_ago in (361, 360, 359):
        d = (now_dt.date() - timedelta(days=days_ago)).isoformat()
        assert d.startswith("2025-")
        leg = _make_straight_or_turning_leg(
            utc_date=d,
            callsign="DLH777",
            start_ts=now_ts - days_ago * 86400.0,
            start_lat=start_lat,
            start_lon=start_lon,
            initial_hdg=90.0,
            total_km=36.0,
            origin_icao="EGLL",
            dest_icao="EDDM",
            icao24=f"3c660{days_ago % 10}",
        )
        store.write_day_partition(d, [leg], reference_utc=now_dt)

    engine = RouteOracleEngine(store, airport_lookup=lambda *_: None)
    ac_lat, ac_lon = destination_point(start_lat, start_lon, 90.0, 6.0)

    # Exact callsign escalates 7d -> 30d -> 365d and finds 2025 legs!
    dec_365 = engine.evaluate_route(
        RouteOracleQuery(
            callsign="DLH777",
            icao24="3c66ff",
            now_utc=now_ts,
            latitude=ac_lat,
            longitude=ac_lon,
            altitude_ft=6000.0,
            ground_speed_kt=240.0,
            track_deg=90.0,
            vertical_rate_fpm=-500.0,
            user_lat=user_lat,
            user_lon=user_lon,
            alert_radius_km=5.0,
            live_eta_to_cpa_s=160.0,
            live_projected_cpa_km=0.2,
            live_current_distance_km=20.0,
            origin_icao="EGLL",
            dest_icao="EDDM",
        )
    )
    assert dec_365.tier_used == "365d"
    assert dec_365.match_mode == "callsign"
    assert dec_365.action == "CONFIRM_NOTIFY"
    assert dec_365.matched_leg_count == 3

    # Brand-new charter callsign on same EGLL->EDDM corridor triggers O->D fallback!
    dec_od = engine.evaluate_route(
        RouteOracleQuery(
            callsign="CHT999",
            icao24="3c77ff",
            now_utc=now_ts,
            latitude=ac_lat,
            longitude=ac_lon,
            altitude_ft=6000.0,
            ground_speed_kt=240.0,
            track_deg=90.0,
            vertical_rate_fpm=-500.0,
            user_lat=user_lat,
            user_lon=user_lon,
            alert_radius_km=5.0,
            live_eta_to_cpa_s=160.0,
            live_projected_cpa_km=0.2,
            live_current_distance_km=20.0,
            origin_icao="EGLL",
            dest_icao="EDDM",
        )
    )
    assert dec_od.match_mode == "od_corridor"
    assert dec_od.tier_used == "365d"
    assert dec_od.action == "CONFIRM_NOTIFY"


def test_dynamic_timeout_radius_override_cancel_and_circuit_breaker_fallback(tmp_path: Path):
    """Tests dynamic ETA timeout, radius override, trajectory-change cancel, and automatic local fallback."""
    assert compute_dynamic_search_timeout_s(10.0) == 4.0
    assert compute_dynamic_search_timeout_s(30.0) == 9.0
    assert compute_dynamic_search_timeout_s(120.0) == 15.0

    # Prepare local fallback store with 3 matching legs for AFR123
    fb = LocalRegionalRouteFallback(
        root_dir=tmp_path / "local_fb",
        max_mb=128,
        max_days=30,
        radius_km=450.0,
        auto_start_ingestor=False,
    )
    store, _ = fb._ensure_store()
    now_dt = datetime(2026, 12, 14, 15, 0, 0, tzinfo=timezone.utc)
    now_ts = now_dt.timestamp()
    start_lat, start_lon = 49.0, 2.10
    user_lat, user_lon = destination_point(start_lat, start_lon, 90.0, 24.0)
    for offset in range(1, 4):
        d = (now_dt.date() - timedelta(days=offset)).isoformat()
        store.write_day_partition(
            d,
            [
                _make_straight_or_turning_leg(
                    utc_date=d,
                    callsign="AFR123",
                    start_ts=now_ts - offset * 86400.0,
                    start_lat=start_lat,
                    start_lon=start_lon,
                    initial_hdg=90.0,
                    total_km=34.0,
                    origin_icao="EGLL",
                    dest_icao="LFPG",
                    icao24=f"39440{offset}",
                )
            ],
        )

    ac_lat, ac_lon = destination_point(start_lat, start_lon, 90.0, 5.0)
    q = RouteOracleQuery(
        callsign="AFR123",
        icao24="3944ff",
        now_utc=now_ts,
        latitude=ac_lat,
        longitude=ac_lon,
        altitude_ft=6000.0,
        ground_speed_kt=240.0,
        track_deg=90.0,
        vertical_rate_fpm=-500.0,
        user_lat=user_lat,
        user_lon=user_lon,
        alert_radius_km=5.0,
        live_eta_to_cpa_s=150.0,
        live_eta_to_radius_s=110.0,
        live_projected_cpa_km=0.1,
        live_current_distance_km=19.0,
    )

    async def _run():
        # Point client at an offline port -> fails 3 times -> opens circuit -> serves from local_fallback!
        async def failing_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("homelab offline")

        mock_http = httpx.AsyncClient(transport=httpx.MockTransport(failing_handler))
        client = RouteOracleClient(base_url="http://127.0.0.1:19999", fallback=fb, http_client=mock_http)

        # Ask about 3 aircraft (answers are shared per aircraft and place) to trip circuit breaker
        for uid in (101, 102, 103):
            res = await client.poll_or_start_evaluation(user_id=uid, query=dc_replace(q, icao24=f"394{uid}"), inline_wait_s=1.0)
            assert res.status == "READY"
            assert res.decision is not None
            assert res.decision.oracle_source == "local_fallback"
            assert res.decision.action == "CONFIRM_NOTIFY"

        assert client.circuit_state == "OPEN"

        # Radius entry override immediately overrides even if an inflight search existed!
        q_inside = dc_replace(q, live_current_distance_km=3.2)
        res_inside = await client.poll_or_start_evaluation(user_id=104, query=q_inside, inline_wait_s=0.1)
        assert res_inside.status == "OVERRIDE_RADIUS_ENTRY"

        # Slow remote search cancelled immediately on trajectory change!
        async def slow_handler(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(5.0)
            return httpx.Response(200, json={})

        slow_http = httpx.AsyncClient(transport=httpx.MockTransport(slow_handler))
        slow_client = RouteOracleClient(base_url="http://127.0.0.1:19999", fallback=fb, http_client=slow_http)
        p1 = await slow_client.poll_or_start_evaluation(user_id=201, query=q, inline_wait_s=0.05)
        assert p1.status == "PENDING"
        assert slow_client.cancel_search(201, q.icao24) is True
        await mock_http.aclose()
        await slow_http.aclose()

    asyncio.run(_run())


def test_next60_curved_projection_and_settings_cli_roundtrip(tmp_path: Path):
    """Tests /next60 curved-path projection + turn-away suppression + settings_cli flags."""
    store = RouteIndexStore(tmp_path / "n60_db", max_bytes=200 * 1024 * 1024, rolling_days=365)
    now_dt = datetime(2026, 12, 14, 15, 0, 0, tzinfo=timezone.utc)
    now_ts = now_dt.timestamp()
    start_lat, start_lon = 41.20, 28.10
    # Curved route: flies 090E for 25 km, then turns NORTH (000) for 30 km straight over user!
    turn_lat, turn_lon = destination_point(start_lat, start_lon, 90.0, 25.0)
    user_lat, user_lon = destination_point(turn_lat, turn_lon, 0.0, 20.0)

    for offset in range(1, 5):
        d = (now_dt.date() - timedelta(days=offset)).isoformat()
        leg = _make_straight_or_turning_leg(
            utc_date=d,
            callsign="THY555",
            start_ts=now_ts - offset * 86400.0,
            start_lat=start_lat,
            start_lon=start_lon,
            initial_hdg=90.0,
            turn_after_km=25.0,
            turn_delta_deg=-90.0,
            total_km=55.0,
            gs_kt=280.0,
            icao24=f"4baa5{offset}",
        )
        store.write_day_partition(d, [leg], reference_utc=now_dt)

    engine = RouteOracleEngine(store, airport_lookup=lambda *_: None)
    ac_lat, ac_lon = destination_point(start_lat, start_lon, 90.0, 5.0)
    projs, _cads = engine.project_next60_batch(
        user_lat=user_lat,
        user_lon=user_lon,
        alert_radius_km=6.0,
        now_utc=now_ts,
        aircraft_list=[
            Next60AircraftInput(
                callsign="THY555",
                icao24="4baa5f",
                aircraft_type="B77W",
                latitude=ac_lat,
                longitude=ac_lon,
                altitude_ft=12000.0,
                ground_speed_kt=280.0,
                track_deg=90.0,
            )
        ],
        include_corridor_cadence=False,
    )
    assert len(projs) == 1
    assert projs[0].will_cross_radius is True
    assert projs[0].hit_probability >= 0.90
    assert 120.0 <= projs[0].projected_eta_s <= 600.0

    # settings_cli flags round-trip
    rc = settings_cli_main([
        "--root", str(tmp_path / "inst"),
        "--route-oracle", "on",
        "--route-oracle-url", "https://routes.xtenrore.com",
        "--route-oracle-local-fallback", "on",
        "--route-oracle-local-max-days", "365",
        "--route-oracle-local-max-mb", "1024",
        "--json",
    ])
    assert rc == 0
    loaded = load_host_settings(tmp_path / "inst")
    assert loaded.route_oracle_enabled is True
    assert loaded.route_oracle_local_max_days == 365
    assert loaded.route_oracle_local_max_mb == 1024
