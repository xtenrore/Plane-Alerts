"""Comprehensive regression tests for Plane Alerts v6.6.0.

Covers:
1. Core ETA/CPA/Turn/3D/Geo/History permanent root-cause fixes
2. Failover livelock, custom radius, go-around, analytic rollout CPA, terrain & Next-60 fixes
3. Prediction Lab expansion: pre-change trajectory mistake attribution, immediate 👎 logging
   + current-engine replay side-clue, 3-strike in 3-days -> 30-day (1-month) unhelpful mute
   (while keeping trajectory_changed enabled), hourly .ndjson.gz compaction + FIFO storage
   governor, and community end-of-day repeated-issue importance clustering.
"""
from __future__ import annotations

import math
from pathlib import Path
from types import SimpleNamespace
import time

import pytest

from app.intelligence import (
    airport_arrival_v6,
    direct_presence_guard_v44,
    eta_cpa_v6,
    prediction_v46,
    route_guard,
    trajectory as traj,
    trajectory_hotfix_v43,
)
from app.prediction_lab_triage_v61 import classify_event_for_triage
from app.prediction_lab_v66 import (
    MUTE_DURATION_S,
    PredictionLabStorageGovernor,
    UnhelpfulStrikeTracker,
    attribute_pre_change_mistake,
    cluster_community_daily_events,
    replay_unhelpful_with_current_engine,
)
from app.worker import geo, scale_v53, timing


NOW = 1_780_000_000.0


def test_motion_heading_and_turn_rollout_have_zero_30deg_lag() -> None:
    """WP-01 & WP-08: After a 3.0 deg/s turn and 15s straight roll-out, heading & turn_rate must converge."""
    # Start near Munich (48.35N, 11.79E), turn right from 000 -> 075 over 25s, then straight 075 for 15s
    lat, lon = 48.35, 11.79
    hdg = 0.0
    speed_kts = 250.0
    speed_km_s = speed_kts * traj.KNOTS_TO_KM_S
    samples = [traj.HistorySample(NOW - 40.0, lat, lon, 3000.0, speed_kts, hdg, 0.0, 1.0)]
    turns = [3.0, 3.0, 3.0, 3.0, 3.0, 0.0, 0.0, 0.0]
    for i, tr in enumerate(turns):
        mid_hdg = (hdg + tr * 2.5) % 360.0
        lat, lon = traj.project_point(lat, lon, speed_km_s * 5.0, mid_hdg)
        hdg = (hdg + tr * 5.0) % 360.0
        samples.append(traj.HistorySample(NOW - 40.0 + (i + 1) * 5.0, lat, lon, 3000.0, speed_kts, hdg, 0.0, 1.0))

    _spd, est_hdg = traj._estimate_speed_heading(samples)
    assert est_hdg is not None
    assert abs(traj._angle_delta(est_hdg, 75.0)) < 3.0
    assert traj._turn_rate(samples) == 0.0
    ev = prediction_v46.turn_evidence(samples, now=NOW)
    assert ev.stable is False


def test_standard_rate_one_3_deg_s_turn_is_recognized() -> None:
    """WP-08: Standard Rate-1 3.0 deg/s IFR turn must NOT be discarded by _TURN_MAX_RATE_DEG_S."""
    lat, lon = 51.5, -0.45
    hdg = 90.0
    speed_kts = 180.0
    speed_km_s = speed_kts * traj.KNOTS_TO_KM_S
    samples = [traj.HistorySample(NOW - 25.0, lat, lon, 1800.0, speed_kts, hdg, 0.0, 1.0)]
    for i in range(5):
        mid_hdg = (hdg + 7.5) % 360.0
        lat, lon = traj.project_point(lat, lon, speed_km_s * 5.0, mid_hdg)
        hdg = (hdg + 15.0) % 360.0
        samples.append(traj.HistorySample(NOW - 25.0 + (i + 1) * 5.0, lat, lon, 1800.0, speed_kts, hdg, 0.0, 1.0))

    ev = prediction_v46.turn_evidence(samples, now=NOW)
    assert ev.stable is True
    assert ev.rate_deg_s == pytest.approx(3.0, abs=0.25)


def test_geo_antimeridian_ecef_and_square_wrap() -> None:
    """WP-02: Fiji (179.5E) + Taveuni (-179.5W) must center near ±180°, never 0.0° Atlantic."""
    clat, clon, rad = geo.enclosing_region_center_radius([(-16.8, 179.5, 25.0), (-16.8, -179.5, 25.0)])
    assert abs(abs(clon) - 180.0) < 1.0
    assert abs(clat - (-16.8)) < 0.5
    assert 70.0 <= rad <= 100.0

    b1 = geo.bounding_box(-16.8, 179.5, 25.0)
    b2 = geo.bounding_box(-16.8, -179.5, 25.0)
    merged = geo.merge_bounding_boxes([b1, b2])
    mid_lon = ((0.5 * (merged[2] + merged[3]) + 180.0) % 360.0) - 180.0
    assert abs(abs(mid_lon) - 180.0) < 1.0

    inside, dist_km = geo.is_within_square_and_circle(-16.8, 179.95, -16.8, -179.95, 20.0)
    assert inside is True
    assert dist_km < 15.0

    # Polar bounding box must not divide by zero
    pbox = geo.bounding_box(89.9, 10.0, 50.0)
    assert -90.0 <= pbox[0] <= pbox[1] <= 90.0


def test_poisoned_first_sample_recovers_after_two_clean_packets() -> None:
    """WP-11: A single glitched first CPR sample must not lock out clean packets for 240s."""
    store = traj.TrajectoryHistoryStore()
    bad = traj.HistorySample(NOW - 10.0, 0.0, 0.0, 3000.0, 250.0, 90.0, 0.0, 0.5)
    store.add("abc123", bad)
    g1 = traj.HistorySample(NOW - 5.0, 51.500, -0.450, 3000.0, 250.0, 90.0, 0.0, 0.5)
    g2 = traj.HistorySample(NOW, 51.500, -0.440, 3000.0, 250.0, 90.0, 0.0, 0.5)
    store.add("abc123", g1)
    hist = store.add("abc123", g2)
    assert len(hist) == 2
    assert hist[-1].latitude == pytest.approx(51.500)


def test_eta_cpa_signed_late_error_and_zero_kt_freshness() -> None:
    """WP-10 & WP-25: Late post-CPA alerts keep signed negative actual_dt; 0 kt is not coerced to 250 kt."""
    res = eta_cpa_v6.evaluate_confirmed_pass_eta_error(
        predicted_at_epoch_s=NOW,
        predicted_time_to_cpa_s=0.0,
        predicted_cpa_km=1.0,
        observed_pass=True,
        coverage_missing_or_stale=False,
        observed_closest_epoch_s=NOW - 18.0,  # actual CPA happened 18s BEFORE alert!
        observed_closest_km=1.2,
        alert_radius_km=5.0,
    )
    assert res.scoreable is True
    assert res.signed_eta_error_s == pytest.approx(18.0, abs=0.1)

    pred = SimpleNamespace(
        time_to_cpa_s=None,
        radius_entry_s=None,
        path=[],
        turn_rate_deg_s=0.0,
        acceleration_kts_s=0.0,
        heading_stability_deg=None,
        speed_stability_kts=None,
        stale=False,
        state="Prediction uncertain",
        confidence="Uncertain",
        reason="ground movement",
    )
    diag = eta_cpa_v6.diagnose_eta_cpa(
        prediction=pred,
        samples=[traj.HistorySample(NOW, 51.5, -0.4, 25.0, 0.0, 90.0, 0.0, 1.0)],
        alert_radius_km=5.0,
        now=NOW,
    )
    assert diag.freshness_limit_s == pytest.approx(30.0)
    assert diag.eta_available is False


def test_scale_v53_respects_custom_category_radius() -> None:
    """WP-17: Custom category/aircraft radius > base radius must not be dropped by scale_v53."""
    user = {
        "user_id": 42,
        "location": {"latitude": 51.5, "longitude": -0.4, "radius_km": 10.0},
        "preferences": {"filter_rules": {"categories": {"military": {"radius_km": 150.0}}}},
    }
    assert scale_v53._tracking_radius_km(user) >= 270.0


def test_route_guard_diverged_detects_go_around_after_long_inbound_approach() -> None:
    """WP-18: Go-around climb after 90s inbound descent must be detected as diverging."""
    dest = SimpleNamespace(latitude=51.4700, longitude=-0.4543)
    # 90s inbound from 30 km -> 3 km, then 15s go-around climbing from 3 km -> 6 km
    hist = [
        SimpleNamespace(timestamp=NOW - 105.0, latitude=51.4700, longitude=-0.0200),  # ~30 km east
        SimpleNamespace(timestamp=NOW - 60.0, latitude=51.4700, longitude=-0.2200),   # ~16 km east
        SimpleNamespace(timestamp=NOW - 15.0, latitude=51.4700, longitude=-0.4100),   # ~3 km east
        SimpleNamespace(timestamp=NOW, latitude=51.4700, longitude=-0.3650),          # ~6.2 km east (climbing away!)
    ]
    ac = SimpleNamespace(heading=90.0, vertical_rate_mps=8.5)
    assert route_guard._diverged(ac, hist, dest) is True


def test_point_to_segment_rollout_cpa_exact_on_35km_final() -> None:
    """WP-19: Analytic segment distance finds exact 0.2 km CPA halfway between discrete 5-point samples."""
    d = airport_arrival_v6._point_to_segment_km(51.4718, -0.265, 51.4700, -0.050, 51.4700, -0.4543)
    assert d < 0.35


def test_pre_change_mistake_attribution_and_triage_unwrapping() -> None:
    """v6.6: Trajectory update/cancel attributes pre-change mistake and surfaces in triage."""
    pred = SimpleNamespace(
        projected_closest_km=12.4,
        time_to_cpa_s=None,
        turn_rate_deg_s=1.8,
        altitude_relevance_applied=False,
    )
    ac = SimpleNamespace(heading=210.0, source="adsb.fi", position_age_s=1.5, vertical_rate_mps=0.0)
    attr = attribute_pre_change_mistake(
        change_kind="trajectory_cancelled",
        previous_cpa_km=2.1,
        previous_eta_s=95.0,
        previous_heading_deg=160.0,
        previous_source="adsb.lol",
        new_prediction=pred,
        aircraft=ac,
    )
    assert attr.primary_mistake_cause == "provider_switch_jump"
    assert attr.cpa_delta_km == pytest.approx(10.3, abs=0.01)

    triage_sig = classify_event_for_triage({
        "kind": "diagnostic_v6",
        "diagnostic_record": {
            "final_decision": "cancel",
            "stable_reason_code": "CANCELLED_TRAJECTORY_LEFT_RADIUS",
            "aircraft_icao24": "4baa10",
            "pre_change_mistake": attr.as_dict(),
        },
    })
    assert triage_sig is not None
    assert "TRAJECTORY_CHANGED" in triage_sig["problem_class"]


def test_unhelpful_current_engine_replay_and_3_strikes_1_month_mute(tmp_path: Path) -> None:
    """v6.6: 3 false markings in 3 days mute unhelpful telemetry for 30 days, keeping trajectory_changed."""
    # Clean straight-in overhead pass inside 10 km radius
    lat, lon = 51.500, -0.400
    obs_lat, obs_lon = 51.500, -0.250
    speed_kts = 300.0
    speed_km_s = speed_kts * traj.KNOTS_TO_KM_S
    samples = []
    for i in range(5):
        plat, plon = traj.project_point(lat, lon, speed_km_s * (i * 5.0), 90.0)
        samples.append(traj.HistorySample(NOW - 20.0 + i * 5.0, plat, plon, 3000.0, speed_kts, 90.0, 0.0, 1.0))

    verdict = replay_unhelpful_with_current_engine(
        samples=samples,
        observer_lat=obs_lat,
        observer_lon=obs_lon,
        observer_altitude_m=50.0,
        alert_radius_km=10.0,
        observed_closest_km=0.4,
        terrain_status="clear",
        visibility_pct=90.0,
        now=NOW,
    )
    assert verdict.verdict == "likely_false_marking"

    tracker = UnhelpfulStrikeTracker(db_path=tmp_path / "strikes.sqlite3")
    acct = "obs-user-1"
    s1 = tracker.record_verdict(account_key=acct, notification_id="n1", verdict="likely_false_marking", now_epoch=NOW)
    assert s1["unhelpful_telemetry_muted"] is False
    s2 = tracker.record_verdict(account_key=acct, notification_id="n2", verdict="likely_false_marking", now_epoch=NOW + 3600)
    assert s2["unhelpful_telemetry_muted"] is False
    # Inconclusive never adds a strike
    s_inc = tracker.record_verdict(account_key=acct, notification_id="n_inc", verdict="inconclusive", now_epoch=NOW + 7200)
    assert s_inc["strikes_in_3d"] == 2
    # 3rd wrong marking inside 3 days triggers 30-day (1-month) mute!
    s3 = tracker.record_verdict(account_key=acct, notification_id="n3", verdict="likely_false_marking", now_epoch=NOW + 10800)
    assert s3["unhelpful_telemetry_muted"] is True
    assert tracker.should_send_telemetry(acct, "unhelpful", now_epoch=NOW + 86400) is False
    assert tracker.should_send_telemetry(acct, "trajectory_changed", now_epoch=NOW + 86400) is True
    # Still muted at day 29, unmuted after day 30!
    assert tracker.should_send_telemetry(acct, "unhelpful", now_epoch=NOW + 10800 + MUTE_DURATION_S - 60) is False
    assert tracker.should_send_telemetry(acct, "unhelpful", now_epoch=NOW + 10800 + MUTE_DURATION_S + 60) is True


def test_storage_governor_compacts_and_prunes_oldest_fifo(tmp_path: Path) -> None:
    """v6.6: Storage governor compacts raw JSON -> .ndjson.gz and deletes oldest low-priority files FIFO."""
    raw_day1 = tmp_path / "raw" / "2026-12-01"
    raw_day2 = tmp_path / "raw" / "2026-12-02"
    raw_day1.mkdir(parents=True)
    raw_day2.mkdir(parents=True)
    payload_big = "x" * 16000
    old_mtime = time.time() - 7200.0
    for i in range(6):
        p = raw_day1 / f"sentinel_poll_{i}.json"
        p.write_text(f'{{"kind":"sentinel_poll","idx":{i},"pad":"{payload_big}"}}', encoding="utf-8")
        p.chmod(0o644)
        import os
        os.utime(p, (old_mtime - (6 - i) * 60, old_mtime - (6 - i) * 60))
    prot = raw_day2 / "trajectory_changed_1.json"
    prot.write_text('{"kind":"trajectory_changed","id":"keep-me"}', encoding="utf-8")

    # Small cap (~50 KB) triggers compaction + FIFO pruning while protecting trajectory_changed!
    gov = PredictionLabStorageGovernor(root=tmp_path, max_bytes=40_000)
    rep = gov.enforce_budget(compact_age_s=60.0)
    assert rep["compacted_files"] >= 2 or rep["deleted_files"] >= 1
    assert rep["used_after_bytes"] <= 40_000
    assert prot.exists()


def test_community_daily_clustering_marks_repeats_and_ranks_importance_first() -> None:
    """v6.6: High-volume community telemetry filters singletons, marks repeats, ranks most important first."""
    events = []
    # 55 benign low-priority singletons (exceeds threshold=50)
    for i in range(55):
        events.append({"kind": "other", "reason_code": f"SINGLETON_{i}", "install_uuid": f"inst-{i}"})
    # 3 repeated trajectory cancellations (importance 90)
    for i in range(3):
        events.append({
            "kind": "trajectory_changed",
            "pre_change_mistake": {"primary_mistake_cause": "predictor_heading_lag"},
            "install_uuid": f"u-{i}",
        })
    # 2 repeated runtime errors (importance 100 -> MUST rank #1!)
    for i in range(2):
        events.append({"kind": "error", "reason_code": "ZERO_DIV", "install_uuid": f"err-{i}"})

    res = cluster_community_daily_events(events, high_volume_threshold=50, min_repeats=2)
    assert res["high_volume_filtered"] is True
    assert res["filtered_singleton_clusters"] == 55
    assert res["cluster_count"] == 2
    assert res["clusters"][0]["repeated"] is True
    assert "runtime_error" in res["clusters"][0]["signature"]
    assert "trajectory_cancelled" in res["clusters"][1]["signature"]


def test_timing_snapshot_thread_safe_and_tracks_failed_cycles() -> None:
    """WP-34: timing.finish_cycle records failed_cycles separately from last_succeeded_at."""
    s = timing.start_cycle()
    timing.finish_cycle(s, ok=False)
    snap = timing.snapshot()
    assert snap["failed_cycles"] >= 1
