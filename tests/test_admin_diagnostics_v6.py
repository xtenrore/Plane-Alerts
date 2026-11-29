"""Tests for authenticated read-only GET /admin/api/v36/diagnostics-v6 endpoint."""
from __future__ import annotations

import base64

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.admin import v36_routes
from app.admin.auth import DelegatedAdminMiddleware
from app.config import settings
from app.intelligence.diagnostics_v6 import DiagnosticCollectorV6
from app.intelligence.terrain_visibility_v6 import TerrainLineOfSightResult
from app.version import VERSION


def _build_test_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(DelegatedAdminMiddleware)
    app.include_router(v36_routes.router, prefix="/admin")
    return app


def _basic_auth_header(password: str) -> dict[str, str]:
    raw = base64.b64encode(f"admin:{password}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {raw}"}


def test_admin_diagnostics_v6_fails_closed_without_valid_auth(monkeypatch) -> None:
    collector = DiagnosticCollectorV6(enabled=True, max_records=32)
    monkeypatch.setattr(v36_routes, "DEFAULT_DIAGNOSTIC_COLLECTOR_V6", collector)
    client = TestClient(_build_test_app())

    monkeypatch.setattr(settings, "admin_password", "")
    assert client.get("/admin/api/v36/diagnostics-v6").status_code == 401
    assert client.get("/admin/api/v36/diagnostics-v6", headers=_basic_auth_header("")).status_code == 401

    monkeypatch.setattr(settings, "admin_password", "test-root-secret-v601")
    assert client.get("/admin/api/v36/diagnostics-v6").status_code == 401
    assert client.get("/admin/api/v36/diagnostics-v6", headers=_basic_auth_header("wrong")).status_code == 401


def test_admin_diagnostics_v6_returns_redacted_records_and_supports_filters(monkeypatch) -> None:
    collector = DiagnosticCollectorV6(enabled=True, max_records=32)
    monkeypatch.setattr(v36_routes, "DEFAULT_DIAGNOSTIC_COLLECTOR_V6", collector)
    monkeypatch.setattr(settings, "admin_password", "test-root-secret-v601")

    rec1 = collector.capture(
        icao="406a9e",
        callsign="BAW239",
        observer_lat=51.4680,
        observer_lon=-0.5600,
        observer_id="99887766",
        observation_timestamp_s=1_795_894_695.0,
        observation_source="adsb.lol",
        observation_age_s=1.2,
        relative_distance_km=6.7,
        relative_bearing_deg=92.9,
        altitude_ft=25.0,
        ground_speed_kt=154.0,
        heading_deg=270.0,
        predicted_cpa_km=0.35,
        predicted_eta_s=84.2,
        confidence=0.88,
        airport_eval=SimpleNamespace(
            classification="DEPARTURE",
            matched_airport_icao="EGLL",
            matched_airport_iata="LHR",
            matched_runway_id="27L",
            reason_code="AIRPORT_ALLOW_DEPARTURE",
            explanation="Accelerating takeoff roll on EGLL 27L.",
        ),
        terrain_eval=TerrainLineOfSightResult(
            status="clear",
            reason_code="TERRAIN_CLEAR_VERIFIED",
            explanation="Clear sightline.",
            terrain_data_version="open-meteo-copernicus-dem-glo90-90m",
            terrain_quality="verified",
            horizontal_distance_km=6.7,
            observer_elevation_m=24.0,
            aircraft_altitude_m=8.0,
        ),
        final_decision="alert",
        stable_reason_code="ALERT_SENT_INITIAL",
        notification_id="notif-baw239",
        now_epoch_s=1_795_894_696.0,
    )
    assert rec1 is not None
    collector.record_feedback_by_notification("notif-baw239", "saw_it", note="loud takeoff climb")

    collector.capture(
        icao="471f35",
        callsign="WZZ535",
        observer_lat=45.7750,
        observer_lon=9.7550,
        observer_id="44556677",
        observation_timestamp_s=1_795_894_952.0,
        observation_source="adsb.lol",
        observation_age_s=2.4,
        relative_distance_km=12.61,
        relative_bearing_deg=186.1,
        altitude_ft=650.0,
        ground_speed_kt=132.0,
        heading_deg=284.9,
        predicted_cpa_km=12.49,
        predicted_eta_s=27.8,
        confidence=0.90,
        airport_eval=SimpleNamespace(
            classification="AIRPORT_NEARBY",
            matched_airport_icao="LIME",
            matched_airport_iata="BGY",
            matched_runway_id="28",
            reason_code="AIRPORT_ALLOW_INSUFFICIENT_ARRIVAL_EVIDENCE",
            explanation="LIME nearby traffic.",
        ),
        terrain_eval=TerrainLineOfSightResult(
            status="blocked",
            reason_code="TERRAIN_BLOCKED_RIDGE_OBSTRUCTION",
            explanation="Blocked by 1,146m Canto Alto ridge.",
            terrain_data_version="open-meteo-copernicus-dem-glo90-90m",
            terrain_quality="verified",
            horizontal_distance_km=12.61,
            observer_elevation_m=390.0,
            aircraft_altitude_m=198.0,
        ),
        final_decision="suppress",
        stable_reason_code="SUPPRESSED_TERRAIN_LINE_OF_SIGHT_BLOCKED",
        now_epoch_s=1_795_894_955.0,
    )

    headers = _basic_auth_header("test-root-secret-v601")
    client = TestClient(_build_test_app())

    resp_all = client.get("/admin/api/v36/diagnostics-v6", headers=headers)
    assert resp_all.status_code == 200
    body = resp_all.json()
    assert body["version"] == VERSION
    assert body["matched_total"] == 2
    assert body["summary"]["buffered_records"] == 2
    assert body["summary"]["by_decision"] == {"alert": 1, "suppress": 1}
    assert body["summary"]["by_terrain_status"] == {"clear": 1, "blocked": 1}
    assert body["summary"]["by_feedback"] == {"saw_it": 1}
    # Newest-first ordering
    assert [it["callsign"] for it in body["items"]] == ["WZZ535", "BAW239"]

    # Privacy invariants: never expose raw observer coordinates or raw user_id
    serialized = resp_all.text
    for forbidden in ("51.468", "-0.56", "45.775", "9.755", "99887766", "44556677", "observer_lat", "observer_lon", "user_id"):
        assert forbidden not in serialized

    resp_blocked = client.get(
        "/admin/api/v36/diagnostics-v6?terrain_los_status=blocked&final_decision=suppress",
        headers=headers,
    )
    assert resp_blocked.status_code == 200
    assert [it["callsign"] for it in resp_blocked.json()["items"]] == ["WZZ535"]

    resp_fb = client.get(
        "/admin/api/v36/diagnostics-v6?has_feedback=true&airport_classification=departure",
        headers=headers,
    )
    assert resp_fb.status_code == 200
    assert [it["callsign"] for it in resp_fb.json()["items"]] == ["BAW239"]
    assert resp_fb.json()["items"][0]["user_feedback"] == "saw_it"
