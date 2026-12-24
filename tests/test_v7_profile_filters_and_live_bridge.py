"""Plane Alerts v7.1 — Per-profile aircraft alert filters, live monitor bridge & ScrollCraft fix tests."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import pytest
from fastapi.testclient import TestClient

from app.v7.live_bridge import (
    dispatch_v7_approach_notification,
    load_active_v7_monitor_users,
    normalize_profile_filter,
    v7_synthetic_user_id,
)


def _setup_v7_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from fastapi import FastAPI
    from app.v7.db import v7_db
    from app.v7.router import router as v7_router
    from app.v7.security import auth_rate_limiter, secret_vault

    v7_path = tmp_path / "v7_filters.db"
    monkeypatch.setenv("V7_SQLITE_PATH", str(v7_path))
    monkeypatch.delenv("V7_MASTER_KEY", raising=False)
    v7_db.reconfigure(v7_path)
    secret_vault.reset_cache()
    auth_rate_limiter.clear()
    v7_db.initialize()

    app = FastAPI()
    app.include_router(v7_router)
    return app, v7_db


def test_normalize_profile_filter_categories_custom_and_disabled() -> None:
    flt = normalize_profile_filter(
        {
            "selected_categories": ["Military", "Cargo", "BogusCat", "Military"],
            "custom_aircraft": [" a388 ", "b77w", "TOO_LONG_CODE", "a388"],
            "disabled_types": ["b738", "a320", "!"],
        }
    )
    assert flt == {
        "selected_categories": ["Military", "Cargo"],
        "custom_aircraft": ["A388", "B77W"],
        "disabled_types": ["B738", "A320"],
    }

    all_flt = normalize_profile_filter(
        {"selected_categories": ["All Aircraft", "Military"], "disabled_types": ["C172"]}
    )
    assert all_flt["selected_categories"] == ["All Aircraft"]
    assert all_flt["disabled_types"] == ["C172"]


def test_profile_aircraft_filter_crud_and_catalog_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, _db = _setup_v7_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        boot = client.post(
            "/api/v7/auth/bootstrap-owner",
            json={
                "email": "spotter@xtenrore.com",
                "username": "spotter_v71",
                "password": "SpotterPassword123!",
                "display_name": "Spotter",
                "timezone": "Europe/Istanbul",
            },
        )
        assert boot.status_code in (200, 201), boot.text
        csrf = client.cookies.get("pa_v7_csrf")
        headers = {"X-CSRF-Token": csrf}

        # Category catalog includes All Aircraft + canonical categories with sample ICAO codes
        r_list = client.get("/api/v7/me/profiles")
        assert r_list.status_code == 200
        catalog = r_list.json()["category_catalog"]
        names = [c["name"] for c in catalog]
        assert "All Aircraft" in names
        assert "Military" in names and "Large Airliners" in names and "Cargo" in names
        mil = next(c for c in catalog if c["name"] == "Military")
        assert len(mil["sample_codes"]) >= 4

        # Create profile with specific planes + altitude bounds
        r_create = client.post(
            "/api/v7/me/profiles",
            headers=headers,
            json={
                "name": "Istanbul Roof",
                "latitude": 51.5007,
                "longitude": -0.1246,
                "radius_km": 20.0,
                "min_alt_ft": 1000,
                "max_alt_ft": 38000,
                "min_elevation_deg": 12.0,
                "filter": {
                    "selected_categories": ["Military", "Cargo"],
                    "custom_aircraft": ["a388", "b77w"],
                    "disabled_types": ["b738"],
                },
                "activate": True,
            },
        )
        assert r_create.status_code == 201, r_create.text
        prof = r_create.json()["profile"]
        assert prof["filter"] == {
            "selected_categories": ["Military", "Cargo"],
            "custom_aircraft": ["A388", "B77W"],
            "disabled_types": ["B738"],
        }
        assert prof["min_alt_ft"] == 1000
        assert prof["max_alt_ft"] == 38000
        assert prof["min_elevation_deg"] == 12.0

        # Update planes via PATCH (switch to All Aircraft + excluded B738/A320)
        r_patch = client.patch(
            f"/api/v7/me/profiles/{prof['id']}",
            headers=headers,
            json={
                "filter": {
                    "selected_categories": ["All Aircraft"],
                    "custom_aircraft": [],
                    "disabled_types": ["B738", "A320"],
                },
                "max_alt_ft": 25000,
                "notifications_enabled": True,
            },
        )
        assert r_patch.status_code == 200, r_patch.text
        updated = r_patch.json()["profile"]
        assert updated["filter"]["selected_categories"] == ["All Aircraft"]
        assert updated["filter"]["disabled_types"] == ["B738", "A320"]
        assert updated["max_alt_ft"] == 25000


@pytest.mark.asyncio
async def test_live_bridge_loads_active_v7_profiles_and_dispatches_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, db = _setup_v7_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        boot = client.post(
            "/api/v7/auth/bootstrap-owner",
            json={
                "email": "push@xtenrore.com",
                "username": "push_owner",
                "password": "PushPassword123!",
                "timezone": "UTC",
            },
        )
        assert boot.status_code in (200, 201)
        user_id = boot.json()["user"]["id"]
        csrf = client.cookies.get("pa_v7_csrf")
        headers = {"X-CSRF-Token": csrf}

        r_create = client.post(
            "/api/v7/me/profiles",
            headers=headers,
            json={
                "name": "Home Desk",
                "latitude": 41.02,
                "longitude": 28.98,
                "radius_km": 15.0,
                "filter": {
                    "selected_categories": ["Large Airliners", "Cargo"],
                    "custom_aircraft": ["A124"],
                    "disabled_types": ["B738"],
                },
                "activate": True,
            },
        )
        assert r_create.status_code == 201

        r_sub = client.post(
            "/api/v7/push/subscribe",
            headers=headers,
            json={
                "endpoint": "https://push.example/v71-bridge-test",
                "keys": {"p256dh": "BEl62iUYgUivxIkv69yViEuiBIa-Ib9-SkvMeAtA3LFgDzkrxZJjSgSnfckjBJuBkr3qBUYIHBQFLXYp5Nksh8U", "auth": "tBHItJI5svbpez7KI4CCXg"},
                "device_label": "iPhone Safari",
            },
        )
        assert r_sub.status_code in (200, 201), r_sub.text

    mon_users = load_active_v7_monitor_users(db=db)
    assert len(mon_users) == 1
    mu = mon_users[0]
    synth_uid = v7_synthetic_user_id(user_id)
    assert mu["user_id"] == synth_uid and synth_uid < 0
    assert mu["preferences"]["selected_categories"] == ["Large Airliners", "Cargo"]
    assert mu["preferences"]["custom_aircraft"] == ["A124"]
    assert mu["preferences"]["disabled_types"] == ["B738"]

    # Mock notification_dispatcher and dispatch an approach alert through the bridge
    sent_payloads = []

    async def fake_dispatch(uid, payload):
        sent_payloads.append((uid, payload))
        return {"ok": True, "channels": {"webpush": {"delivered": 1}}}

    import app.v7.live_bridge as bridge_mod

    monkeypatch.setattr(bridge_mod.notification_dispatcher, "dispatch_to_user", fake_dispatch)
    ac = SimpleNamespace(
        icao24="508035",
        callsign="ADB345F",
        aircraft_type="A124",
        display_type="A124",
        altitude=3500.0,
        ground_speed=260.0,
        registration="UR-82008",
        operator="Antonov Airlines",
    )
    pred = SimpleNamespace(projected_closest_km=1.4, time_to_cpa_s=135.0, current_distance_km=11.0, state="Approaching", confidence="High")
    msg_id = await dispatch_v7_approach_notification(synth_uid, ac, pred, "prepare", "notif-a124-1", db=db)
    assert msg_id is not None and msg_id > 0
    assert len(sent_payloads) == 1
    assert sent_payloads[0][0] == user_id
    assert "ADB345F" in sent_payloads[0][1].title
    assert "A124" in sent_payloads[0][1].title

    # Confirm spotted_passes was recorded for Flight Feed & Daily AI Summary!
    passes = db.fetch_all("SELECT * FROM spotted_passes WHERE user_id = ?", (user_id,))
    assert len(passes) == 1
    assert passes[0]["aircraft_type"] == "A124"
    assert passes[0]["rarity_score"] >= 60


def test_landing_page_uses_real_scrollcraft_mount_api() -> None:
    repo = Path(__file__).resolve().parent.parent
    src = (repo / "frontend" / "src" / "pages" / "landing-page.tsx").read_text(encoding="utf-8")
    assert "window.ScrollCraft?.mount(" in src
    assert "Scrollcraft?.init" not in src
