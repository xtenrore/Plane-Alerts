"""Comprehensive Phase 2 test suite: RFC 8291/8292 Web Push, Channel Dispatcher, WS Node Relay & Leaderboard."""
from __future__ import annotations

import json
import time
import os
from typing import Any

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from app.v7.channels.base import FlightAlertPayload
from app.v7.channels.dispatcher import notification_dispatcher
from app.v7.channels.telegram_legacy import legacy_telegram_channel
from app.v7.channels.webpush import (
    b64url_decode,
    b64url_encode,
    decrypt_webpush_payload,
    encrypt_webpush_payload,
    vapid_manager,
    webpush_channel,
)
from app.v7.db import v7_db
from app.v7.relay import relay_hub
from app.v7.router import router as v7_router
from app.v7.security import CSRF_COOKIE_NAME, auth_rate_limiter, secret_vault


def _gen_browser_sub(endpoint: str) -> tuple[dict[str, Any], ec.EllipticCurvePrivateKey, str]:
    priv = ec.generate_private_key(ec.SECP256R1())
    pub = priv.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    auth_b64 = b64url_encode(os.urandom(16))
    sub = {
        "endpoint": endpoint,
        "keys": {
            "p256dh": b64url_encode(pub),
            "auth": auth_b64,
        },
    }
    return sub, priv, auth_b64


def _csrf_headers(client: TestClient) -> dict[str, str]:
    return {"X-CSRF-Token": client.cookies.get(CSRF_COOKIE_NAME, "")}


@pytest.fixture()
def phase2_env(tmp_path, monkeypatch):
    v7_path = tmp_path / "planealerts_v7_p2.db"
    monkeypatch.setenv("V7_SQLITE_PATH", str(v7_path))
    monkeypatch.delenv("V7_MASTER_KEY", raising=False)

    v7_db.reconfigure(v7_path)
    secret_vault.reset_cache()
    vapid_manager.reset_cache()
    auth_rate_limiter.clear()
    relay_hub.reset()
    v7_db.initialize()

    app = FastAPI()
    app.include_router(v7_router)
    client = TestClient(app)

    # Bootstrap owner & turn off email verification for fast multi-user tests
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
    client.patch(
        "/api/v7/admin/settings",
        json={"require_email_verification": False},
        headers=_csrf_headers(client),
    )

    try:
        yield {"app": app, "owner": client, "owner_id": r.json()["user"]["id"]}
    finally:
        webpush_channel.set_transport(None)
        legacy_telegram_channel.set_sender(None)
        relay_hub.reset()
        vapid_manager.reset_cache()
        auth_rate_limiter.clear()
        v7_db.reconfigure(None)
        secret_vault.reset_cache()


def test_migration_002_and_rfc8291_rfc8292_crypto(phase2_env):
    migrations = [m["version"] for m in v7_db.applied_migrations()]
    assert migrations[:2] == [1, 2]

    # VAPID keypair auto-generated, stored encrypted, and signs verifiable ES256 JWT
    owner: TestClient = phase2_env["owner"]
    vk_resp = owner.get("/api/v7/push/vapid-public-key")
    assert vk_resp.status_code == 200
    pub_b64 = vk_resp.json()["public_key"]
    pub_bytes = b64url_decode(pub_b64)
    assert len(pub_bytes) == 65 and pub_bytes[0] == 0x04

    # Private PEM stored encrypted in SQL
    row = v7_db.fetch_one("SELECT encrypted_private_pem FROM vapid_keys WHERE is_active = 1")
    assert row is not None and row["encrypted_private_pem"].startswith("v7enc:1:")
    assert "BEGIN PRIVATE KEY" not in row["encrypted_private_pem"]

    # Verify RFC 8292 Authorization header signature with VAPID public key
    auth_hdr = vapid_manager.build_authorization_header("https://web.push.apple.com/QBS12345")
    assert auth_hdr.startswith("vapid t=") and f", k={pub_b64}" in auth_hdr
    jwt_token = auth_hdr.split("vapid t=", 1)[1].split(",", 1)[0]
    h_b64, p_b64, s_b64 = jwt_token.split(".")
    claims = json.loads(b64url_decode(p_b64))
    assert claims["aud"] == "https://web.push.apple.com"
    sig_raw = b64url_decode(s_b64)
    assert len(sig_raw) == 64
    r_int = int.from_bytes(sig_raw[:32], "big")
    s_int = int.from_bytes(sig_raw[32:], "big")
    der_sig = encode_dss_signature(r_int, s_int)
    vapid_pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), pub_bytes)
    vapid_pub.verify(der_sig, f"{h_b64}.{p_b64}".encode("ascii"), ec.ECDSA(hashes.SHA256()))

    # Verify RFC 8291 aes128gcm encrypt -> decrypt round-trip
    sub, ua_priv, auth_b64 = _gen_browser_sub("https://web.push.apple.com/sub1")
    payload = b'{"title":"C-17 Globemaster Approaching","cpa_km":1.4}'
    encrypted = encrypt_webpush_payload(
        payload,
        ua_public_b64url=sub["keys"]["p256dh"],
        auth_secret_b64url=auth_b64,
    )
    assert b"Globemaster" not in encrypted
    decrypted = decrypt_webpush_payload(encrypted, ua_private_key=ua_priv, auth_secret_b64url=auth_b64)
    assert decrypted == payload


def test_webpush_subscribe_test_410_pruning_and_admin_broadcast(phase2_env):
    owner: TestClient = phase2_env["owner"]

    ios_sub, ios_priv, ios_auth = _gen_browser_sub("https://web.push.apple.com/ios-device-1")
    android_sub, _and_priv, _and_auth = _gen_browser_sub("https://fcm.googleapis.com/fcm/send/android-gone")

    # Reject non-HTTPS endpoint
    bad = owner.post(
        "/api/v7/push/subscribe",
        json={"endpoint": "http://insecure.local/push", "keys": ios_sub["keys"]},
        headers=_csrf_headers(owner),
    )
    assert bad.status_code == 400

    # Subscribe iPhone PWA + Android Chrome
    s1 = owner.post(
        "/api/v7/push/subscribe",
        json={**ios_sub, "device_label": "iPhone 16 Pro", "platform": "ios_pwa", "browser": "Safari"},
        headers=_csrf_headers(owner),
    )
    assert s1.status_code == 201, s1.text
    s2 = owner.post(
        "/api/v7/push/subscribe",
        json={**android_sub, "device_label": "Old Pixel", "platform": "android", "browser": "Chrome"},
        headers=_csrf_headers(owner),
    )
    assert s2.status_code == 201, s2.text

    # Mock remote Apple/Google push endpoints and decrypt the real iPhone payload on receipt!
    captured_ios_payloads: list[dict[str, Any]] = []

    def _mock_push(request: httpx.Request) -> httpx.Response:
        assert request.headers["content-encoding"] == "aes128gcm"
        assert request.headers["authorization"].startswith("vapid t=")
        if "apple.com" in str(request.url):
            plain = decrypt_webpush_payload(request.content, ua_private_key=ios_priv, auth_secret_b64url=ios_auth)
            captured_ios_payloads.append(json.loads(plain.decode("utf-8")))
            return httpx.Response(201)
        return httpx.Response(410, text="Gone")

    webpush_channel.set_transport(httpx.MockTransport(_mock_push))

    # Send test push -> iPhone succeeds (201) & Android gets pruned to is_active=0 (410)
    test_resp = owner.post("/api/v7/push/test", json={}, headers=_csrf_headers(owner))
    assert test_resp.status_code == 200, test_resp.text
    res = test_resp.json()["result"]
    assert res["attempted"] == 2
    assert res["delivered"] == 1
    assert res["expired"] == 1
    assert len(captured_ios_payloads) == 1
    assert captured_ios_payloads[0]["kind"] == "test"

    # Subscriptions list now shows 1 active (iPhone) and 1 inactive (Android)
    subs_list = owner.get("/api/v7/push/subscriptions").json()
    assert subs_list["active_count"] == 1
    assert subs_list["by_platform"]["ios_pwa"] == 1
    assert subs_list["by_platform"]["android"] == 0

    # Admin Broadcast: dry_run preview -> live send
    dry = owner.post(
        "/api/v7/admin/push-devices/broadcast",
        json={"title": "Maintenance", "body": "Upgrade tonight", "target": "admins", "dry_run": True},
        headers=_csrf_headers(owner),
    )
    assert dry.status_code == 200
    assert dry.json()["dry_run"] is True
    assert dry.json()["target_devices"] == 1

    live = owner.post(
        "/api/v7/admin/push-devices/broadcast",
        json={"title": "v7 Live!", "body": "Native push is online.", "target": "all_active", "dry_run": False},
        headers=_csrf_headers(owner),
    )
    assert live.status_code == 200
    assert live.json()["delivered"] == 1
    assert captured_ios_payloads[-1]["title"] == "v7 Live!"


@pytest.mark.asyncio
async def test_channel_dispatcher_webpush_primary_and_telegram_opt_in(phase2_env):
    owner: TestClient = phase2_env["owner"]
    owner_id = phase2_env["owner_id"]

    ios_sub, _priv, _auth = _gen_browser_sub("https://web.push.apple.com/dispatch-1")
    owner.post(
        "/api/v7/push/subscribe",
        json={**ios_sub, "platform": "ios_pwa"},
        headers=_csrf_headers(owner),
    )
    # Link Legacy Telegram with enabled=False (default!)
    owner.post(
        "/api/v7/admin/telegram/link",
        json={"v7_user_id": owner_id, "telegram_user_id": 777123, "enabled": False, "import_profiles": False},
        headers=_csrf_headers(owner),
    )

    tg_sent: list[tuple[int, str]] = []

    async def _fake_tg(chat_id: int, html: str) -> None:
        tg_sent.append((chat_id, html))

    webpush_channel.set_transport(httpx.MockTransport(lambda req: httpx.Response(201)))
    legacy_telegram_channel.set_sender(_fake_tg)

    alert = FlightAlertPayload(
        title="RCH401 · C17",
        body="Approaching at 2.1 km CPA · 14,500 ft",
        callsign="RCH401",
        icao_hex="ae1234",
        aircraft_type="C17",
        cpa_km=2.1,
        altitude_ft=14500,
        rarity_score=92,
    )

    # First dispatch: Web Push delivers, Legacy Telegram skipped because disabled by default
    d1 = await notification_dispatcher.dispatch_to_user(owner_id, alert)
    assert d1["channels"]["webpush"]["delivered"] == 1
    assert d1["channels"]["telegram_legacy"]["skipped"] is True
    assert len(tg_sent) == 0

    # User explicitly opts in to Legacy Telegram
    toggled = owner.patch("/api/v7/push/legacy-telegram", json={"enabled": True}, headers=_csrf_headers(owner))
    assert toggled.status_code == 200 and toggled.json()["enabled"] is True

    # Second dispatch: BOTH Web Push AND Legacy Telegram deliver!
    d2 = await notification_dispatcher.dispatch_to_user(owner_id, alert)
    assert d2["channels"]["webpush"]["delivered"] == 1
    assert d2["channels"]["telegram_legacy"]["delivered"] == 1
    assert len(tg_sent) == 1 and tg_sent[0][0] == 777123 and "C17" in tg_sent[0][1]


def test_zero_port_forwarding_node_pairing_ws_relay_and_leaderboard(phase2_env):
    owner: TestClient = phase2_env["owner"]

    # Register an iPhone push subscription so alerts from the home Pi trigger native HTTPS push!
    ios_sub, ios_priv, ios_auth = _gen_browser_sub("https://web.push.apple.com/pi-owner-phone")
    owner.post(
        "/api/v7/push/subscribe",
        json={**ios_sub, "device_label": "Owner iPhone", "platform": "ios_pwa"},
        headers=_csrf_headers(owner),
    )
    pushed_alerts: list[dict[str, Any]] = []

    def _capture_push(request: httpx.Request) -> httpx.Response:
        plain = decrypt_webpush_payload(request.content, ua_private_key=ios_priv, auth_secret_b64url=ios_auth)
        pushed_alerts.append(json.loads(plain.decode("utf-8")))
        return httpx.Response(201)

    webpush_channel.set_transport(httpx.MockTransport(_capture_push))

    # 1. Home Raspberry Pi initiates pairing (no auth needed)
    init = owner.post(
        "/api/v7/nodes/initiate-pairing",
        json={
            "node_name": "Istanbul Roof Pi",
            "lan_url": "http://192.168.1.50:8000",
            "app_version": "7.0.0",
            "receiver_type": "readsb",
            "region_label": "Istanbul, TR",
        },
    )
    assert init.status_code == 201, init.text
    pairing_code = init.json()["pairing_code"]
    session_id = init.json()["pairing_session_id"]
    poll_secret = init.json()["poll_secret"]
    node_id = init.json()["node_id"]

    # Before user pairs: claim returns pending
    pend = owner.post("/api/v7/nodes/claim-pairing", json={"pairing_session_id": session_id, "poll_secret": poll_secret})
    assert pend.status_code == 200 and pend.json()["status"] == "pending"

    # 2. User pairs the Pi with the 6-digit code
    pair = owner.post(
        "/api/v7/nodes/pair",
        json={
            "pairing_code": pairing_code,
            "display_handle": "LTFM-North",
            "region_label": "Istanbul, TR",
            "public_opt_in": True,
        },
        headers=_csrf_headers(owner),
    )
    assert pair.status_code == 200, pair.text

    # 3. Pi claims its scoped node_token ONCE (second claim fails 404)
    claimed = owner.post("/api/v7/nodes/claim-pairing", json={"pairing_session_id": session_id, "poll_secret": poll_secret})
    assert claimed.status_code == 200 and claimed.json()["status"] == "paired"
    node_token = claimed.json()["node_token"]
    assert node_token.startswith("pa_node_")
    replay_claim = owner.post("/api/v7/nodes/claim-pairing", json={"pairing_session_id": session_id, "poll_secret": poll_secret})
    assert replay_claim.status_code == 404

    # 4. Pi connects outbound over WebSocket relay (zero port forwarding!)
    with owner.websocket_connect("/api/v7/relay/connect", headers={"Authorization": f"Bearer {node_token}"}) as ws:
        hello = ws.receive_json()
        assert hello["type"] == "connected" and hello["node_id"] == node_id

        # Send heartbeat -> updates leaderboard score & online status
        ws.send_json(
            {
                "type": "heartbeat",
                "uptime_delta_s": 3600,
                "aircraft_tracked_delta": 250,
                "passes_delta": 14,
                "rare_passes_delta": 2,
                "streak_days": 5,
                "receiver_type": "readsb",
            }
        )
        hb_ack = ws.receive_json()
        assert hb_ack["type"] == "heartbeat_ack"
        assert hb_ack["score"] > 100

        # Send live flight_alert from home Pi -> triggers native encrypted Web Push to iPhone!
        ws.send_json(
            {
                "type": "flight_alert",
                "payload": {
                    "title": "AN124 Overhead · Rare Heavy",
                    "body": "Antonov An-124 passing at 3.2 km CPA, 18,000 ft",
                    "callsign": "ADB345F",
                    "icao_hex": "50801b",
                    "aircraft_type": "A124",
                    "cpa_km": 3.2,
                    "altitude_ft": 18000,
                    "rarity_score": 98,
                },
            }
        )
        al_ack = ws.receive_json()
        assert al_ack["type"] == "alert_ack" and al_ack["delivered"] == 1
        assert len(pushed_alerts) == 1 and "AN124" in pushed_alerts[0]["title"]

        # Public Leaderboard shows LTFM-North online with zero email or LAN IP leak!
        lb = owner.get("/api/v7/leaderboard").json()
        assert lb["summary"]["total_hosters"] == 2  # with this server itself
        assert lb["summary"]["online_nodes"] == 2
        assert lb["summary"]["total_rare_passes"] == 2
        assert lb["leaders"][0]["display_handle"] == "LTFM-North"
        assert lb["leaders"][0]["is_online"] is True
        assert "owner@xtenrore.com" not in json.dumps(lb)
        assert "192.168.1.50" not in json.dumps(lb)

    # After WS disconnects, node automatically flips offline (the server notices a moment later)
    for _ in range(40):
        nodes_after = owner.get("/api/v7/nodes").json()["nodes"]
        if not nodes_after[0]["is_online"]:
            break
        time.sleep(0.05)
    assert nodes_after[0]["is_online"] == 0

    # Opt-out hides station from public leaderboard immediately
    opt_out = owner.patch(f"/api/v7/nodes/{node_id}", json={"public_opt_in": False}, headers=_csrf_headers(owner))
    assert opt_out.status_code == 200
    lb_hidden = owner.get("/api/v7/leaderboard").json()
    assert lb_hidden["summary"]["total_hosters"] == 1
    assert [row["node_id"] for row in lb_hidden["leaders"]] == ["main-server"]
    # Nothing that could be matched with public flight tracks.
    assert all(set(row) == {"aircraft_type", "rarity_score", "spotted_on"} and len(row["spotted_on"]) == 10 for row in lb_hidden["recent_flights"])

    # Unpair deletes node cleanly
    unpair = owner.delete(f"/api/v7/nodes/{node_id}", headers=_csrf_headers(owner))
    assert unpair.status_code == 200
    assert owner.get("/api/v7/nodes").json()["nodes"] == []
