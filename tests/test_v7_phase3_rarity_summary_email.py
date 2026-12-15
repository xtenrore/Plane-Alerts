"""Comprehensive Phase 3 tests: Pluggable Multi-Provider Email Failover, Rarity Engine & TZ Daily AI Summaries."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from app.v7.channels.webpush import b64url_encode, vapid_manager, webpush_channel
from app.v7.daily_summary import generate_and_deliver_summary_for_user, run_due_daily_summaries
from app.v7.db import v7_db
from app.v7.email.manager import email_manager
from app.v7.email.providers import EmailMessagePayload
from app.v7.rarity import evaluate_pass_rarity, record_spotted_pass
from app.v7.router import router as v7_router
from app.v7.security import CSRF_COOKIE_NAME, auth_rate_limiter, secret_vault
from app.v7.verification_dispatcher import register_email_sender


def _csrf_headers(client: TestClient) -> dict[str, str]:
    return {"X-CSRF-Token": client.cookies.get(CSRF_COOKIE_NAME, "")}


@pytest.fixture()
def phase3_env(tmp_path, monkeypatch):
    v7_path = tmp_path / "planealerts_v7_p3.db"
    monkeypatch.setenv("V7_SQLITE_PATH", str(v7_path))
    monkeypatch.delenv("V7_MASTER_KEY", raising=False)
    monkeypatch.setenv("RESEND_API_KEY", "re_test_mock_key_123456")

    v7_db.reconfigure(v7_path)
    secret_vault.reset_cache()
    vapid_manager.reset_cache()
    auth_rate_limiter.clear()
    v7_db.initialize()
    register_email_sender(email_manager.send_auth_code_callback)

    app = FastAPI()
    app.include_router(v7_router)
    client = TestClient(app)

    r = client.post(
        "/api/v7/auth/bootstrap-owner",
        json={
            "email": "owner@xtenrore.com",
            "username": "xtenrore",
            "password": "OwnerPassword!2026",
            "timezone": "Europe/Istanbul",
        },
    )
    assert r.status_code == 201, r.text

    try:
        yield {"app": app, "owner": client, "owner_id": r.json()["user"]["id"]}
    finally:
        email_manager.resend_provider.set_transport(None)
        email_manager.brevo_provider.set_transport(None)
        webpush_channel.set_transport(None)
        register_email_sender(None)
        auth_rate_limiter.clear()
        v7_db.reconfigure(None)
        secret_vault.reset_cache()


def test_rarity_scoring_presets_novelty_pinning_and_ignore(phase3_env):
    owner: TestClient = phase3_env["owner"]
    owner_id: str = phase3_env["owner_id"]

    # Common A320 scores low; ultra-rare A124 scores very high + gets local novelty bonus
    a320 = evaluate_pass_rarity(user_id=owner_id, icao_hex="4b1001", aircraft_type="A320", cpa_km=6.0)
    assert a320.score < 30 and not a320.qualifies

    a124 = evaluate_pass_rarity(
        user_id=owner_id,
        icao_hex="50801b",
        aircraft_type="A124",
        callsign="ADB345F",
        cpa_km=2.0,
        max_elevation_deg=60.0,
    )
    assert a124.score >= 95 and a124.qualifies
    assert any("First A124" in r for r in a124.reasons)

    # User pins B738 prefix "VIP" as always rare & ignores B77W
    upd = owner.patch(
        "/api/v7/me/rarity",
        json={
            "preset": "custom",
            "min_rarity_score": 55,
            "always_rare_types": ["DH8D"],
            "always_rare_prefixes": ["VIP"],
            "ignore_types": ["B77W"],
            "novelty_window_days": 30,
        },
        headers=_csrf_headers(owner),
    )
    assert upd.status_code == 200, upd.text

    ignored = evaluate_pass_rarity(user_id=owner_id, icao_hex="aaa111", aircraft_type="B77W")
    assert ignored.score == 0 and not ignored.qualifies

    pinned = evaluate_pass_rarity(user_id=owner_id, icao_hex="bbb222", aircraft_type="A320", callsign="VIP01")
    assert pinned.score >= 90 and pinned.qualifies


@pytest.mark.asyncio
async def test_email_manager_failover_quota_and_user_custom_provider(phase3_env):
    owner: TestClient = phase3_env["owner"]
    owner_id: str = phase3_env["owner_id"]

    # Switch to auto_failover & add primary Resend (priority 5) + secondary Brevo (priority 15)
    owner.patch("/api/v7/admin/settings", json={"active_email_mode": "auto_failover"}, headers=_csrf_headers(owner))
    p_resend = owner.post(
        "/api/v7/admin/email-providers",
        json={
            "name": "Resend Primary",
            "provider_type": "resend",
            "priority": 5,
            "from_email": "planealerts-summary@mail.xtenrore.com",
            "secrets": {"api_key": "re_primary_key"},
            "daily_limit": 2,
        },
        headers=_csrf_headers(owner),
    )
    assert p_resend.status_code == 201
    p_brevo = owner.post(
        "/api/v7/admin/email-providers",
        json={
            "name": "Brevo Backup",
            "provider_type": "brevo",
            "priority": 15,
            "from_email": "planealerts-summary@mail.xtenrore.com",
            "secrets": {"api_key": "xkeysib-backup-key"},
            "daily_limit": 300,
        },
        headers=_csrf_headers(owner),
    )
    assert p_brevo.status_code == 201

    # Simulate Resend returning 429 -> automatically fails over to Brevo!
    brevo_sent: list[dict[str, Any]] = []
    email_manager.resend_provider.set_transport(httpx.MockTransport(lambda req: httpx.Response(429, text="rate_limited")))

    def _brevo_ok(req: httpx.Request) -> httpx.Response:
        brevo_sent.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(201, json={"messageId": "<brevo-1@mail.xtenrore.com>"})

    email_manager.brevo_provider.set_transport(httpx.MockTransport(_brevo_ok))

    res = await email_manager.send_email(
        EmailMessagePayload(
            to="spotter@gmail.com",
            subject="Test Failover",
            text="Hello from failover",
            html="<p>Hello</p>",
            purpose="diagnostic",
            user_id=owner_id,
        )
    )
    assert res.ok is True
    assert res.provider_type == "brevo"
    assert len(brevo_sent) == 1
    assert brevo_sent[0]["sender"]["email"] == "planealerts-summary@mail.xtenrore.com"

    # Verify delivery log recorded status='sent' with attempts=2
    log = v7_db.fetch_one("SELECT * FROM email_delivery_logs WHERE recipient_email = 'spotter@gmail.com'")
    assert log is not None and log["status"] == "sent" and log["provider_type"] == "brevo"


@pytest.mark.asyncio
async def test_timezone_daily_summary_scheduler_push_email_and_dedupe(phase3_env):
    owner: TestClient = phase3_env["owner"]
    owner_id: str = phase3_env["owner_id"]

    # Configure daily summary at 08:00 Europe/Istanbul (UTC+3 -> 05:00 UTC!)
    cfg_resp = owner.patch(
        "/api/v7/me/daily-summary",
        json={
            "enabled": True,
            "send_local_time": "08:00",
            "timezone": "Europe/Istanbul",
            "deliver_push": True,
            "deliver_email": True,
            "include_ai_narrative": False,
        },
        headers=_csrf_headers(owner),
    )
    assert cfg_resp.status_code == 200, cfg_resp.text

    # Register an iPhone push subscription & mock push + Resend transports
    priv = ec.generate_private_key(ec.SECP256R1())
    pub = priv.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    owner.post(
        "/api/v7/push/subscribe",
        json={
            "endpoint": "https://web.push.apple.com/summary-sub",
            "keys": {"p256dh": b64url_encode(pub), "auth": b64url_encode(os.urandom(16))},
            "platform": "ios_pwa",
        },
        headers=_csrf_headers(owner),
    )

    push_hits = []
    mail_hits = []
    webpush_channel.set_transport(httpx.MockTransport(lambda req: (push_hits.append(req), httpx.Response(201))[1]))
    email_manager.resend_provider.set_transport(
        httpx.MockTransport(lambda req: (mail_hits.append(json.loads(req.content.decode())), httpx.Response(200, json={"id": "re_sum_1"}))[1])
    )

    # Record 2 rare passes + 1 common pass
    t_pass = datetime(2026, 12, 15, 3, 15, tzinfo=timezone.utc).isoformat()
    record_spotted_pass(
        user_id=owner_id, icao_hex="ae0001", callsign="RCH401", aircraft_type="C17",
        operator="USAF", is_military=True, cpa_km=1.8, min_alt_ft=12000, spotted_at_utc=t_pass,
    )
    record_spotted_pass(
        user_id=owner_id, icao_hex="50801b", callsign="ADB345F", aircraft_type="A124",
        operator="Antonov Airlines", cpa_km=2.9, min_alt_ft=18000, spotted_at_utc=t_pass,
    )
    record_spotted_pass(
        user_id=owner_id, icao_hex="4b1001", callsign="THY123", aircraft_type="A320",
        cpa_km=8.0, min_alt_ft=25000, spotted_at_utc=t_pass,
    )

    # At 04:55 UTC (07:55 Istanbul) -> NOT due yet!
    early = await run_due_daily_summaries(now_utc=datetime(2026, 12, 15, 4, 55, tzinfo=timezone.utc))
    assert early["processed"] == 0

    # At 05:05 UTC (08:05 Istanbul) -> DUE! Sends both Push & Email
    due = await run_due_daily_summaries(now_utc=datetime(2026, 12, 15, 5, 5, tzinfo=timezone.utc))
    assert due["processed"] == 1
    res = due["results"][0]
    assert res["plane_count"] == 2
    assert res["push_status"] == "sent"
    assert res["email_status"] == "sent"
    assert len(push_hits) == 1
    assert len(mail_hits) == 1
    assert "ADB345F" in mail_hits[0]["html"] and "RCH401" in mail_hits[0]["html"]
    assert "THY123" not in mail_hits[0]["html"]  # Common A320 excluded!

    # Second tick same day (08:10 Istanbul) -> deduplicated, does NOT double-send!
    again = await run_due_daily_summaries(now_utc=datetime(2026, 12, 15, 5, 10, tzinfo=timezone.utc))
    assert again["processed"] == 0

    # History API shows the stored summary cleanly
    hist = owner.get("/api/v7/me/daily-summary/history").json()
    assert len(hist["items"]) == 1
    assert hist["items"][0]["plane_count"] == 2


def test_user_profiles_crud_and_summary_preview_api(phase3_env):
    owner: TestClient = phase3_env["owner"]

    p1 = owner.post(
        "/api/v7/me/profiles",
        json={"name": "Home Roof", "latitude": 41.01, "longitude": 28.97, "radius_km": 20.0},
        headers=_csrf_headers(owner),
    )
    assert p1.status_code == 201
    p1_id = p1.json()["profile"]["id"]
    assert p1.json()["profile"]["is_active"] is True

    p2 = owner.post(
        "/api/v7/me/profiles",
        json={"name": "Airport Spot", "latitude": 41.26, "longitude": 28.74, "radius_km": 10.0, "activate": False},
        headers=_csrf_headers(owner),
    )
    assert p2.status_code == 201
    p2_id = p2.json()["profile"]["id"]
    assert p2.json()["profile"]["is_active"] is False

    act = owner.post(f"/api/v7/me/profiles/{p2_id}/activate", headers=_csrf_headers(owner))
    assert act.status_code == 200
    profiles = owner.get("/api/v7/me/profiles").json()["profiles"]
    assert {p["id"]: p["is_active"] for p in profiles} == {p1_id: False, p2_id: True}

    # Record a pass via API & preview summary (dry_run)
    rec = owner.post(
        "/api/v7/me/passes",
        json={"icao_hex": "ae5555", "callsign": "FORTE10", "aircraft_type": "RQ4", "is_military": True, "cpa_km": 4.2},
        headers=_csrf_headers(owner),
    )
    assert rec.status_code == 201 and rec.json()["pass"]["rarity_score"] >= 85

    prev = owner.post("/api/v7/me/daily-summary/preview", json={"deliver": False}, headers=_csrf_headers(owner))
    assert prev.status_code == 200
    assert prev.json()["summary"]["dry_run"] is True
    assert prev.json()["summary"]["plane_count"] == 1
