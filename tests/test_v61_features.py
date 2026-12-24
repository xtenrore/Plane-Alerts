"""Comprehensive unit & integration test suite for Plane Alerts v6.1 (6.1.0)."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.bot.flight_links import adsb_fi_url
from app.intelligence.camera import (
    aircraft_dimensions,
    estimate_scene_ev100,
    recommend_camera,
)
from app.intelligence.contrails_v61 import (
    estimate_contrail_sac,
    merge_google_and_sac_contrail,
    schmidt_appleman_threshold_c,
    should_display_contrail_on_alert,
)
from app.intelligence.environment import FlightLevelAtmosphere
from app.intelligence.next60_engine_v61 import (
    build_seasonal_learned_docs,
    iata_season,
    record_observed_pass_sync,
    wind_runway_regime,
    _load_spatial_route_passes_sync,
)
from app.intelligence.terrain_horizon_v61 import (
    HorizonMask,
    check_horizon_mask_los,
    evaluate_low_horizon_building_advisory,
)
from app.intelligence.trajectory import HistorySample, predict_trajectory
from app.intelligence.weather_visibility_v61 import (
    CellSkySnapshot,
    CloudLayerCeiling,
    MetarObservation,
    evaluate_spotting_sky_advisory,
)
from app.prediction_lab_triage_v61 import (
    build_triage_queue,
    render_triage_markdown,
    update_issue_triage_status,
)
from app.storage_protocol_v61 import (
    compact_route_points,
    enforce_storage_protocol,
)
from app.worker.notifications import _approach_text


NOW = 2_000_000_000.0
R7_BODY = SimpleNamespace(
    sensor_format="APS-C",
    sensor_megapixels=32.5,
    sensor_width_mm=22.3,
    sensor_height_mm=14.9,
    crop_factor=1.6,
    model="EOS R7",
    raw_input="Canon EOS R7",
)
RF_200_800 = SimpleNamespace(
    model="RF 200-800mm F6.3-9 IS USM",
    raw_input="RF 200-800mm",
    min_focal_mm=200,
    max_focal_mm=800,
    max_aperture_wide=6.3,
    max_aperture_tele=9.0,
)


def test_camera_r7_rf200_800_manual_exposure_never_uses_auto_iso() -> None:
    assert aircraft_dimensions("GLEX") is not None
    hist = [
        HistorySample(NOW - 10, 41.10, 29.00, 9500, 460, 180),
        HistorySample(NOW, 41.08, 29.00, 9500, 460, 180),
    ]
    pred = predict_trajectory(hist, 41.00, 29.00, 12.0, now=NOW)

    rec_sun = recommend_camera(
        camera=R7_BODY,
        lens=RF_200_800,
        aircraft_type="B77W",
        prediction=pred,
        observer_lat=41.00,
        observer_lon=29.00,
        light_relationship="side light",
        sun_elevation_deg=42.0,
        cloud_cover_pct=10.0,
    )
    assert "Auto ISO" not in rec_sun.iso
    assert rec_sun.iso.startswith("ISO ")
    assert 200 <= (rec_sun.solved_iso or 0) <= 800
    assert int(rec_sun.shutter_speed.split("/")[1]) >= 2000
    assert rec_sun.low_light_advisory == ""

    # Backlit aircraft belly opens up exposure (~+0.8 EV -> higher manual ISO)
    rec_backlit = recommend_camera(
        camera=R7_BODY,
        lens=RF_200_800,
        aircraft_type="B77W",
        prediction=pred,
        observer_lat=41.00,
        observer_lon=29.00,
        light_relationship="back light",
        sun_elevation_deg=42.0,
        cloud_cover_pct=10.0,
    )
    assert (rec_backlit.solved_iso or 0) > (rec_sun.solved_iso or 0)

    # Civil twilight triggers low-light noise advisory without Auto ISO
    rec_dusk = recommend_camera(
        camera=R7_BODY,
        lens=RF_200_800,
        aircraft_type="GLEX",
        prediction=pred,
        observer_lat=41.00,
        observer_lon=29.00,
        light_relationship="side light",
        sun_elevation_deg=1.5,
        cloud_cover_pct=75.0,
    )
    assert "Auto ISO" not in rec_dusk.iso
    assert "Low light" in rec_dusk.low_light_advisory


def test_horizon_mask_enforces_2km_mobility_rule_and_blocks_distant_ridges() -> None:
    # Build a mask where azimuth 90° has a nearby 1.2 km building/hill at 8° (ignored by 2km rule)
    # and azimuth 180° has a 12 km mountain ridge at 6.5° (enforced!)
    sectors = []
    for az in range(360):
        if az == 90:
            sectors.append((8.0, 1.2))
        elif az == 180:
            sectors.append((6.5, 12.0))
        else:
            sectors.append((0.2, 20.0))
    mask = HorizonMask(41.0, 29.0, 50.0, tuple(sectors))

    # Due East (az ~90°), aircraft at 5 km & 450 m (~4.5° elev): 1.2 km obstacle is inside 2 km mobility buffer -> NOT blocked!
    blocked_near, _, _ = check_horizon_mask_los(
        mask,
        observer_lat=41.0,
        observer_lon=29.0,
        aircraft_lat=41.0,
        aircraft_lon=29.06,
        aircraft_altitude_m=450.0,
        horizontal_distance_km=5.0,
    )
    assert blocked_near is False

    # Due South (az 180°), aircraft at 20 km & 900 m (~2.3° elev) behind 12 km 6.5° ridge -> BLOCKED!
    blocked_ridge, _, _ = check_horizon_mask_los(
        mask,
        observer_lat=41.0,
        observer_lon=29.0,
        aircraft_lat=40.82,
        aircraft_lon=29.0,
        aircraft_altitude_m=900.0,
        horizontal_distance_km=20.0,
    )
    assert blocked_ridge is True

    # Low-horizon urban advisory (<4°) fires without blocking
    hist = [
        HistorySample(NOW - 10, 41.22, 29.0, 900, 250, 90),
        HistorySample(NOW, 41.22, 29.02, 900, 250, 90),
    ]
    low_pred = predict_trajectory(hist, 41.0, 29.0, 25.0, now=NOW)
    peak_deg, low_note = evaluate_low_horizon_building_advisory(
        observer_lat=41.0,
        observer_lon=29.0,
        observer_elevation_m=50.0,
        prediction=low_pred,
        aircraft_altitude_m=900.0,
    )
    assert peak_deg is not None and peak_deg < 4.0
    assert "Low on horizon" in low_note


def test_weather_metar_ceiling_and_inline_alert_rendering() -> None:
    hist = [
        HistorySample(NOW - 10, 41.06, 29.0, 1645.0, 235, 180),
        HistorySample(NOW, 41.05, 29.0, 1645.0, 235, 180),
    ]
    pred = predict_trajectory(hist, 41.0, 29.0, 10.0, now=NOW)

    # Case A: Overcast ceiling at 8,000 ft, but GLEX is flying at 5,400 ft (1,645 m) BELOW the clouds -> VISIBLE!
    sky_below_deck = CellSkySnapshot(
        weather_code=3,
        cloud_cover_total_pct=95.0,
        cloud_cover_low_pct=10.0,
        cloud_cover_mid_pct=95.0,
        metar=MetarObservation(
            station_icao="LTFM",
            clouds=[CloudLayerCeiling("OVC", 8000.0, 0.96)],
            lowest_ceiling_ft=8000.0,
        ),
    )
    adv_below = evaluate_spotting_sky_advisory(
        sky=sky_below_deck,
        aircraft_altitude_m=1645.0,
        prediction=pred,
        observer_lat=41.0,
        observer_lon=29.0,
    )
    assert adv_below.condition_label == "Below Ceiling"
    assert (adv_below.visibility_probability_pct or 0) >= 85
    assert "below clouds" in adv_below.weather_note

    # Case B: Rain advisory + inline placement directly under plane status line + no Contrail Unknown at 5,400 ft
    sky_rain = CellSkySnapshot(
        weather_code=63,
        precipitation_mm=2.4,
        cloud_cover_total_pct=92.0,
        cloud_cover_low_pct=88.0,
    )
    adv_rain = evaluate_spotting_sky_advisory(
        sky=sky_rain,
        aircraft_altitude_m=1645.0,
        prediction=pred,
        observer_lat=41.0,
        observer_lon=29.0,
        low_light_advisory="🌆 Low light — needs ISO 3200 at 1/1600; expect noticeable sensor noise.",
    )
    assert "Rain" in adv_rain.weather_note

    ac = SimpleNamespace(
        callsign="BKI301",
        aircraft_type="GLEX",
        display_type="GLEX",
        altitude=1645.0,
        ground_speed=235.0,
    )
    env = {
        "sky_advisory": adv_rain,
        "contrail": estimate_contrail_sac(FlightLevelAtmosphere(830, 5.0, 70.0, 70.0, 30.0, 270.0, "High"), "GLEX", altitude_m=1645.0),
        "upper_error": "Upper-air refresh pending",
    }
    alert_html = _approach_text(ac, pred, "camera_ready", notification_id="n-glex", environment=env)
    lines = alert_html.splitlines()
    status_idx = next(i for i, ln in enumerate(lines) if "5,400 ft" in ln or "5,397 ft" in ln)
    assert "Rain" in lines[status_idx + 1]
    assert "Low light" in lines[status_idx + 2]
    assert "Contrail Unknown" not in alert_html
    assert "Contrail uncertain" not in alert_html
    assert "Contrail" not in alert_html  # hidden below FL200!


def test_google_contrails_primary_and_sac_local_fallback() -> None:
    t_lm, t_crit = schmidt_appleman_threshold_c(225.0, 75.0, eta=0.36)
    assert -52.0 < t_crit <= t_lm < -38.0

    cold_issr = FlightLevelAtmosphere(225.0, -56.0, 78.0, 115.0, 90.0, 260.0, "High")
    sac = estimate_contrail_sac(cold_issr, "A359", altitude_m=11000.0)
    assert sac.formation == "Very Likely"
    assert sac.persistence == "Persistent/spreading likely"
    assert should_display_contrail_on_alert(11000.0, sac) is True
    assert should_display_contrail_on_alert(1645.0, sac) is False

    # Google severity 2 upgrades marginal SAC to High-confidence persistent contrail
    marginal = ContrailEstimate_from_sac = estimate_contrail_sac(
        FlightLevelAtmosphere(240.0, -47.0, 50.0, 82.0, 70.0, 250.0, "Medium"),
        "B738",
        altitude_m=10600.0,
    )
    merged = merge_google_and_sac_contrail(marginal, google_severity=2)
    assert merged.formation == "Very Likely"
    assert "Google Contrails API" in merged.reasons[0]

    # When Google API fails (google_severity=None), SAC fallback is preserved cleanly
    fallback = merge_google_and_sac_contrail(sac, google_severity=None)
    assert fallback.formation == sac.formation


def test_next60_seasonal_and_wind_runway_route_learning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PREDICTION_LAB_ROOT", str(tmp_path))
    jan_dt = datetime(2026, 1, 15, 14, 0, tzinfo=timezone.utc)
    jul_dt = datetime(2026, 7, 15, 14, 0, tzinfo=timezone.utc)
    assert iata_season(jan_dt) == "winter"
    assert iata_season(jul_dt) == "summer"
    assert wind_runway_regime(15.0, 22.0) == "N"
    assert wind_runway_regime(180.0, 4.0) == "CALM"

    # Record 3 recent summer N-wind passes ~25 minutes after 14:00 UTC
    now = datetime(2026, 7, 20, 14, 0, tzinfo=timezone.utc)
    for days_ago in (1, 2, 3):
        ts = (now - timedelta(days=days_ago) + timedelta(minutes=25)).timestamp()
        record_observed_pass_sync(
            callsign="THY401",
            observer_lat=41.02,
            observer_lon=28.98,
            pass_lat=41.04,
            pass_lon=28.99,
            closest_km=3.1,
            observed_at=ts,
            track_deg=185.0,
            altitude_m=2400.0,
            aircraft_type="A321",
            wind_regime="N",
        )

    cutoff = (now.date() - timedelta(days=28)).isoformat()
    loaded = _load_spatial_route_passes_sync(41.02, 28.98, 15.0, cutoff)
    assert len(loaded) == 3
    docs = build_seasonal_learned_docs(loaded, now=now, active_wind_regime="N")
    assert len(docs) == 1
    assert docs[0]["callsign"] == "THY401"
    assert docs[0]["source"] == "seasonal_pattern"
    # Since 8.6.0 a row based only on the usual time never claims high confidence.
    assert docs[0]["confidence"] == "Medium"
    assert "N-wind corridor" in docs[0]["source_detail"]


def test_prediction_lab_deterministic_triage_promotes_repeats_unsure_and_regressions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PREDICTION_LAB_ROOT", str(tmp_path))
    now_ts = 1_795_900_000.0
    now_iso = datetime.fromtimestamp(now_ts, timezone.utc).isoformat().replace("+00:00", "Z")

    events = [
        # Single Unsure report with custom free-text note (BKI301 GLEX edge case)
        {
            "event_id": "evt-unsure-1",
            "kind": "diagnostic_feedback_v6",
            "captured_at": now_iso,
            "observer_ref": "obs-1",
            "aircraft_icao24": "4bb123",
            "feedback_v6": "unsure",
            "stage": "camera_ready",
            "user_note": "FR24 said plane not found for BKI301 GLEX; couldn't spot at 5400 ft",
            "alert_snapshot": {
                "aircraft_icao24": "4bb123",
                "callsign": "BKI301",
                "aircraft_type": "GLEX",
                "altitude_ft": 5400,
                "cpa_km": 6.4,
                "reporting_providers": ["adsb.fi", "adsb.lol"],
                "adsb_fi_url": adsb_fi_url(callsign="BKI301", icao24="4bb123"),
            },
        },
        # 3 repeating wrong_timing_path dislikes in 7 days
        *[
            {
                "event_id": f"evt-rep-{i}",
                "kind": "diagnostic_feedback_v6",
                "captured_at": datetime.fromtimestamp(now_ts - i * 3600, timezone.utc).isoformat().replace("+00:00", "Z"),
                "observer_ref": f"obs-{i}",
                "aircraft_icao24": f"4bb20{i}",
                "feedback_v6": "wrong_timing_path",
                "stable_reason_code": "ALERT_SENT_INITIAL",
                "stage": "prepare",
                "altitude_ft": 8000,
            }
            for i in range(1, 4)
        ],
    ]

    queue = build_triage_queue(root=tmp_path, extra_events=events, now_ts=now_ts)
    assert queue["total_issues"] == 2
    assert queue["high_priority_count"] == 2
    by_class = {it["problem_class"]: it for it in queue["issues"]}

    unsure_issue = by_class["USER_REPORT_UNSURE"]
    assert unsure_issue["priority_band"] in {"P0_CRITICAL", "P1_HIGH"}
    assert "BKI301" in unsure_issue["user_notes"][0]
    assert unsure_issue["latest_snapshot"]["adsb_fi_url"] == "https://globe.adsb.fi/?icao=4bb123"

    repeat_issue = by_class["USER_DISLIKE_WRONG_TIMING_PATH"]
    assert repeat_issue["is_repeating"] is True
    assert repeat_issue["priority_band"] in {"P0_CRITICAL", "P1_HIGH"}

    # Mark repeat_issue solved, then simulate a newer occurrence -> must become a P0_CRITICAL regression!
    update_issue_triage_status(
        repeat_issue["issue_id"],
        "solved",
        last_seen_at=repeat_issue["last_seen_at"],
        root=tmp_path,
    )
    closed_q = build_triage_queue(root=tmp_path, extra_events=events, now_ts=now_ts)
    assert closed_q["total_issues"] == 1

    events.append({
        "event_id": "evt-rep-regression",
        "kind": "diagnostic_feedback_v6",
        "captured_at": datetime.fromtimestamp(now_ts + 120.0, timezone.utc).isoformat().replace("+00:00", "Z"),
        "observer_ref": "obs-9",
        "aircraft_icao24": "4bb299",
        "feedback_v6": "wrong_timing_path",
        "stable_reason_code": "ALERT_SENT_INITIAL",
        "stage": "prepare",
        "altitude_ft": 8000,
    })
    reg_q = build_triage_queue(root=tmp_path, extra_events=events, now_ts=now_ts + 120.0)
    top = reg_q["issues"][0]
    assert top["issue_id"] == repeat_issue["issue_id"]
    assert top["is_regression"] is True
    assert top["priority_band"] == "P0_CRITICAL"
    md = render_triage_markdown(reg_q)
    assert "Critical (P0)" in md


def test_railway_storage_optimization_and_low_storage_eviction_protocol(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PREDICTION_LAB_ROOT", str(tmp_path))
    now_ts = 1_800_000_000.0
    now_dt = datetime.fromtimestamp(now_ts, timezone.utc)

    # 1. Verify collinear breadcrumb compaction on >12-point tracks
    dense = [{"t": float(i * 10), "lat": 41.0 + i * 0.002, "lon": 29.0, "altitude_m": 10000.4, "heading_deg": 0.0} for i in range(40)]
    compacted = compact_route_points(dense, max_points=240)
    assert 2 <= len(compacted) < 15
    assert compacted[0]["lat"] == 41.0
    assert isinstance(compacted[0]["altitude_m"], int)

    # 2. Populate route_history.sqlite3 + notification_history.sqlite3
    runtime = tmp_path / "runtime"
    runtime.mkdir(parents=True)
    route_db = runtime / "route_history.sqlite3"
    notif_db = runtime / "notification_history.sqlite3"

    rconn = sqlite3.connect(route_db)
    rconn.execute("PRAGMA auto_vacuum=INCREMENTAL")
    rconn.execute(
        """
        CREATE TABLE route_days (
            callsign TEXT NOT NULL,
            utc_date TEXT NOT NULL,
            updated_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            aircraft_type TEXT,
            points_json TEXT NOT NULL,
            PRIMARY KEY (callsign, utc_date)
        )
        """
    )
    # Expired plane (>14d old)
    old_date = (now_dt.date() - timedelta(days=20)).isoformat()
    rconn.execute(
        "INSERT INTO route_days VALUES (?, ?, ?, ?, ?, ?)",
        ("OLD100", old_date, now_ts - 20 * 86400, now_ts - 86400, "B738", json.dumps([{"t": 1, "lat": 41.0, "lon": 29.0}])),
    )
    # Un-alerted plane 6 days old (evicted in low_storage/critical_low_storage)
    six_d = (now_dt.date() - timedelta(days=6)).isoformat()
    rconn.execute(
        "INSERT INTO route_days VALUES (?, ?, ?, ?, ?, ?)",
        ("TRANSIT1", six_d, now_ts - 6 * 86400, now_ts + 8 * 86400, "A320", json.dumps([{"t": i, "lat": 41.0 + i * 0.01, "lon": 29.0} for i in range(80)])),
    )
    # Protected alerted plane 1 day old (kept even in critical_low_storage!)
    one_d = (now_dt.date() - timedelta(days=1)).isoformat()
    rconn.execute(
        "INSERT INTO route_days VALUES (?, ?, ?, ?, ?, ?)",
        ("ALERTED1", one_d, now_ts - 3600, now_ts + 13 * 86400, "A359", json.dumps([{"t": 1, "lat": 41.0, "lon": 29.0}, {"t": 2, "lat": 41.1, "lon": 29.1}])),
    )
    rconn.commit()
    rconn.close()

    nconn = sqlite3.connect(notif_db)
    nconn.execute("CREATE TABLE plane_documents (collection TEXT NOT NULL, doc_key TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(collection, doc_key))")
    nconn.execute(
        "INSERT INTO plane_documents VALUES (?, ?, ?)",
        (
            "notification_history",
            "n-protected",
            json.dumps({"callsign": "ALERTED1", "feedback_reason": "unsure", "user_note": "keep me", "last_event_at": "2020-01-01T00:00:00Z"}),
        ),
    )
    nconn.execute(
        "INSERT INTO plane_documents VALUES (?, ?, ?)",
        (
            "notification_history",
            "n-stale",
            json.dumps({"callsign": "OTHER", "last_event_at": "2020-01-01T00:00:00Z"}),
        ),
    )
    nconn.commit()
    nconn.close()

    # Simulate Critical Low Storage (20 MB free)
    report = enforce_storage_protocol(
        root=tmp_path,
        now_ts=now_ts,
        simulated_free_bytes=20 * 1024 * 1024,
    )
    assert report["tier"] == "critical_low_storage"
    assert report["evicted_plane_rows"] >= 2
    assert report["evicted_notification_rows"] == 1
    assert report["user_data_untouched"] is True

    # Verify ALERTED1 recent track and feedback-linked notification survived!
    rconn2 = sqlite3.connect(route_db)
    surviving_planes = [r[0] for r in rconn2.execute("SELECT callsign FROM route_days").fetchall()]
    rconn2.close()
    assert surviving_planes == ["ALERTED1"]

    nconn2 = sqlite3.connect(notif_db)
    surviving_notifs = [r[0] for r in nconn2.execute("SELECT doc_key FROM plane_documents").fetchall()]
    nconn2.close()
    assert surviving_notifs == ["n-protected"]


@pytest.mark.asyncio
async def test_advanced_settings_entry_tab_and_unsure_feedback_flow(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.bot import feedback as fb_mod
    from app.bot import profile_handlers as pf_mod

    # 1. Verify Advanced Settings renders "Your Advanced Settings" + "Save Advanced Settings" on entry screen
    shown: list[tuple[str, Any]] = []

    async def fake_raw_state(_uid: int):
        return (
            "profile:edit_menu",
            {
                "profile_return": "edit",
                "editing_profile_id": "prof-1",
                "advanced_dirty": True,
                "profile_draft": {
                    "location": {"latitude": 41.0, "longitude": 29.0, "radius_km": 12.0},
                    "preferences": {
                        "aircraft_filter": {"mode": "all", "selected_categories": [], "selected_types": [], "excluded_types": []},
                        "filter_rules": {"profile": {"min_altitude_ft": 2000}, "categories": {"widebody": {"radius_km": 20}}, "aircraft": {}},
                    },
                },
            },
        )

    async def fake_show(_upd, text: str, markup=None):
        shown.append((text, markup))

    monkeypatch.setattr(pf_mod, "_raw_state", fake_raw_state)
    monkeypatch.setattr(pf_mod, "_show", fake_show)

    await pf_mod._render_advanced(SimpleNamespace(), 101)
    adv_text, adv_kb = shown[-1]
    btn_labels = [b.text for row in adv_kb.inline_keyboard for b in row]
    btn_cbs = [b.callback_data for row in adv_kb.inline_keyboard for b in row]
    assert any("Your Advanced Settings" in lbl for lbl in btn_labels)
    assert "pf:myadv" in btn_cbs
    assert "pf:advsave" in btn_cbs
    assert "Unsaved changes" in adv_text

    await pf_mod._render_your_advanced_settings(SimpleNamespace(), 101)
    my_text, my_kb = shown[-1]
    assert "Your Advanced Settings" in my_text
    assert "2000 ft" in my_text
    assert any(b.callback_data == "pf:advsave" for row in my_kb.inline_keyboard for b in row)

    # 2. Verify Unsure feedback captures alert snapshot & saves free-text note
    saved_fb: dict[str, Any] = {}

    class FakeCol:
        async def update_one(self, flt, upd, upsert=False):
            saved_fb.update(upd.get("$set") or {})

        async def find_one(self, flt):
            return {"_id": "n-bki", "aircraft_icao24": "4bb999", "callsign": "BKI301", "aircraft_type": "GLEX", "projected_closest_km": 6.4}

    state_store: dict[str, Any] = {}

    async def fake_set_state(uid, st, temp_data=None):
        state_store["state"] = st
        state_store["temp"] = temp_data or {}

    async def fake_get_temp(uid):
        return state_store.get("temp") or {}

    async def fake_clear_state(uid):
        state_store["state"] = "idle"
        state_store["temp"] = {}

    monkeypatch.setattr(fb_mod, "feedback_col", lambda: FakeCol())
    monkeypatch.setattr(fb_mod, "notification_history_col", lambda: FakeCol())
    monkeypatch.setattr(fb_mod, "set_user_state", fake_set_state)
    monkeypatch.setattr(fb_mod, "get_temp_data", fake_get_temp)
    monkeypatch.setattr(fb_mod, "clear_user_state", fake_clear_state)
    monkeypatch.setattr(fb_mod, "enqueue_feedback_diagnostic_v6", lambda **kw: None)

    query = SimpleNamespace(
        data="fb:v6:unsure:n-bki",
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock(), reply_text=AsyncMock()),
    )
    await fb_mod._on_v6_reason(query, 777, "n-bki", "unsure")
    assert saved_fb["feedback_v6"] == "unsure"
    assert saved_fb["alert_snapshot"]["callsign"] == "BKI301"
    assert saved_fb["alert_snapshot"]["adsb_fi_url"] == "https://globe.adsb.fi/?icao=4bb999"

    reply_msg = SimpleNamespace(reply_text=AsyncMock())
    handled = await fb_mod.handle_feedback_note_text(SimpleNamespace(message=reply_msg), 777, "Hidden private jet on FR24")
    assert handled is True
    assert saved_fb["user_note"] == "Hidden private jet on FR24"
    assert saved_fb["priority"] == "high"


@pytest.mark.asyncio
async def test_build_next60_docs_combines_layers_and_survives_partial_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.bot import next60

    now = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)

    async def fake_history(_uid: int, _now: datetime):
        raise RuntimeError("transient history error")

    async def fake_engine(_uid: int, _now: datetime):
        return [{
            "callsign": "THY700",
            "aircraft_icao24": "4bb700",
            "aircraft_type": "A359",
            "predicted_cpa_at": now + timedelta(minutes=22),
            "predicted_closest_km": 4.5,
            "confidence": "Medium",
            "source": "seasonal_pattern",
        }]

    async def fake_live(_uid: int, _now: datetime):
        return [{
            "callsign": "BKI301",
            "aircraft_icao24": "4bb301",
            "aircraft_type": "GLEX",
            "predicted_cpa_at": now + timedelta(minutes=5),
            "predicted_closest_km": 6.4,
            "confidence": "High",
            "stage": "camera_ready",
            "source": "live",
        }]

    monkeypatch.setattr(next60, "_history_docs", fake_history)
    monkeypatch.setattr(next60, "_engine_v61_docs", fake_engine)
    monkeypatch.setattr(next60, "_live_docs", fake_live)
    monkeypatch.setattr(next60, "_record_next60_evidence", lambda *_a, **_kw: None)

    docs = await next60.build_next60_docs(42, now)
    assert [d["callsign"] for d in docs] == ["BKI301", "THY700"]
    text, kb = next60.render_next60_native(now, docs)
    assert "BKI301" in text and "THY700" in text
    assert kb is not None

