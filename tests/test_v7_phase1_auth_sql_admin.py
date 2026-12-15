"""Comprehensive Phase 1 test suite for Plane Alerts v7.0 SQL, Argon2id Auth & Unified Admin."""
from __future__ import annotations

from datetime import datetime, timezone
import os
import stat
from typing import Any
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app import database as legacy_database
from app.local_database_v55 import SQLiteDatabase
from app.v7.db import utc_now_iso, v7_db
from app.v7.router import router as v7_router
from app.v7.security import (
    CSRF_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    auth_rate_limiter,
    hash_password,
    secret_vault,
    verify_password,
)
from app.v7.verification_dispatcher import register_email_sender


@pytest.fixture()
def v7_env(tmp_path, monkeypatch):
    """Isolated v7 relational SQLite + isolated legacy v6 SQLite + captured email transport."""
    v7_path = tmp_path / "planealerts_v7.db"
    legacy_path = tmp_path / "planealerts_legacy.db"
    monkeypatch.setenv("V7_SQLITE_PATH", str(v7_path))
    monkeypatch.delenv("V7_MASTER_KEY", raising=False)
    monkeypatch.delenv("V7_DEV_RETURN_VERIFICATION_CODE", raising=False)

    v7_db.reconfigure(v7_path)
    secret_vault.reset_cache()
    auth_rate_limiter.clear()
    v7_db.initialize()

    legacy_db = SQLiteDatabase(legacy_path)
    monkeypatch.setattr(legacy_database, "_db", legacy_db)

    sent_emails: list[dict[str, Any]] = []

    async def _capture_sender(msg: dict[str, Any]) -> dict[str, Any]:
        sent_emails.append(dict(msg))
        return {"ok": True, "provider_type": "test_capture", "provider_id": "test-1"}

    register_email_sender(_capture_sender)

    test_app = FastAPI()
    test_app.include_router(v7_router)
    client = TestClient(test_app)

    try:
        yield {
            "client": client,
            "app": test_app,
            "v7_path": v7_path,
            "legacy_db": legacy_db,
            "sent_emails": sent_emails,
        }
    finally:
        register_email_sender(None)
        auth_rate_limiter.clear()
        v7_db.reconfigure(None)
        secret_vault.reset_cache()


def _csrf_headers(client: TestClient) -> dict[str, str]:
    token = client.cookies.get(CSRF_COOKIE_NAME, "")
    return {"X-CSRF-Token": token}


def _bootstrap_owner(client: TestClient, *, email: str = "owner@xtenrore.com", username: str = "xtenrore", password: str = "SuperSecure!2026"):
    resp = client.post(
        "/api/v7/auth/bootstrap-owner",
        json={
            "email": email,
            "username": username,
            "password": password,
            "display_name": "Site Owner",
            "timezone": "Europe/Istanbul",
        },
    )
    assert resp.status_code == 201, resp.text
    return resp


def test_sql_migrations_permissions_and_crypto(v7_env):
    v7_path = v7_env["v7_path"]
    assert v7_path.exists()
    if os.name != "nt":
        mode = stat.S_IMODE(v7_path.stat().st_mode)
        assert mode == 0o600

    # Idempotent re-initialization
    before_count = len(v7_db.applied_migrations())
    v7_db.initialize()
    migrations = v7_db.applied_migrations()
    assert len(migrations) == before_count and len(migrations) >= 1
    assert migrations[0]["version"] == 1
    assert migrations[0]["name"] == "initial_v7"

    # Argon2id hashing & verification
    h1 = hash_password("FlightSpotter#99")
    h2 = hash_password("FlightSpotter#99")
    assert h1.startswith("$argon2id$")
    assert h1 != h2  # Unique random salts
    assert verify_password("FlightSpotter#99", h1)
    assert not verify_password("WrongPassword", h1)

    # AES-256-GCM SecretVault with AAD binding
    enc = secret_vault.encrypt_dict({"api_key": "re_test_secret_12345"}, aad="provider:abc")
    assert enc.startswith("v7enc:1:")
    assert "re_test_secret_12345" not in enc
    assert secret_vault.decrypt_dict(enc, aad="provider:abc") == {"api_key": "re_test_secret_12345"}
    with pytest.raises(ValueError):
        secret_vault.decrypt_dict(enc, aad="provider:wrong_aad")


def test_bootstrap_owner_and_cookie_security_http_vs_https(v7_env):
    client: TestClient = v7_env["client"]

    # Initially needs owner setup
    cfg = client.get("/api/v7/auth/config").json()
    assert cfg["needs_initial_owner_setup"] is True
    assert cfg["authenticated"] is False

    # Plain HTTP (LAN) omits Secure flag so non-HTTPS LAN works seamlessly
    resp = _bootstrap_owner(client)
    set_cookies = resp.headers.get_list("set-cookie")
    session_cookie_hdr = next(h for h in set_cookies if h.startswith(f"{SESSION_COOKIE_NAME}="))
    assert "httponly" in session_cookie_hdr.lower()
    assert "samesite=lax" in session_cookie_hdr.lower()
    assert "; secure" not in session_cookie_hdr.lower()
    assert "password_hash" not in resp.text

    # Second bootstrap attempt blocked
    dup = client.post(
        "/api/v7/auth/bootstrap-owner",
        json={"email": "other@example.com", "username": "other", "password": "AnotherPassword123"},
    )
    assert dup.status_code == 409

    # HTTPS (behind Cloudflare Tunnel) enforces Secure flag on cookies
    https_client = TestClient(v7_env["app"])
    login_https = https_client.post(
        "/api/v7/auth/login",
        json={"identifier": "xtenrore", "password": "SuperSecure!2026"},
        headers={"X-Forwarded-Proto": "https"},
    )
    assert login_https.status_code == 200
    https_session_hdr = next(
        h for h in login_https.headers.get_list("set-cookie") if h.startswith(f"{SESSION_COOKIE_NAME}=")
    )
    assert "httponly" in https_session_hdr.lower()
    assert "; secure" in https_session_hdr.lower()


def test_public_registration_6digit_email_verification_and_lockout(v7_env):
    client: TestClient = v7_env["client"]
    sent = v7_env["sent_emails"]
    _bootstrap_owner(client)

    user_client = TestClient(v7_env["app"])
    reg = user_client.post(
        "/api/v7/auth/register",
        json={
            "email": "spotter@gmail.com",
            "username": "skywatcher",
            "password": "MyPassword#2026",
            "timezone": "America/New_York",
        },
    )
    assert reg.status_code == 201, reg.text
    body = reg.json()
    assert body["status"] == "verification_required"
    assert "dev_verification_code" not in body
    assert "password_hash" not in reg.text
    assert len(sent) == 1
    code = sent[0]["code"]
    assert len(code) == 6 and code.isdigit()

    # Plaintext code must NEVER appear in email_delivery_logs
    log_row = v7_db.fetch_one("SELECT * FROM email_delivery_logs WHERE recipient_email = ?", ("spotter@gmail.com",))
    assert log_row is not None
    assert log_row["status"] == "sent"
    assert code not in str(log_row)

    # Cannot log in before verifying email
    blocked_login = user_client.post(
        "/api/v7/auth/login",
        json={"identifier": "spotter@gmail.com", "password": "MyPassword#2026"},
    )
    assert blocked_login.status_code == 403
    assert blocked_login.json()["detail"]["code"] == "email_not_verified"

    # Wrong code decrements remaining attempts
    bad_code = "000000" if code != "000000" else "999999"
    bad_try = user_client.post("/api/v7/auth/verify-email", json={"email": "spotter@gmail.com", "code": bad_code})
    assert bad_try.status_code == 400
    assert "4 attempt(s) remaining" in bad_try.json()["detail"]

    # Correct 6-digit code verifies and logs user in with HttpOnly cookie
    ok_verify = user_client.post("/api/v7/auth/verify-email", json={"email": "spotter@gmail.com", "code": code})
    assert ok_verify.status_code == 200, ok_verify.text
    assert ok_verify.json()["user"]["is_verified"] is True
    assert user_client.cookies.get(SESSION_COOKIE_NAME)

    # Replaying the same code fails
    replay = user_client.post("/api/v7/auth/verify-email", json={"email": "spotter@gmail.com", "code": code})
    assert replay.status_code == 409

    # Authenticated /me works & CSRF enforced on PATCH /me
    me = user_client.get("/api/v7/auth/me")
    assert me.status_code == 200
    assert me.json()["user"]["username"] == "skywatcher"

    no_csrf = user_client.patch("/api/v7/auth/me", json={"display_name": "Hacked"})
    assert no_csrf.status_code == 403

    with_csrf = user_client.patch(
        "/api/v7/auth/me",
        json={"display_name": "Sky Watcher", "timezone": "Europe/London"},
        headers=_csrf_headers(user_client),
    )
    assert with_csrf.status_code == 200
    assert with_csrf.json()["user"]["display_name"] == "Sky Watcher"
    assert with_csrf.json()["user"]["timezone"] == "Europe/London"


def test_password_reset_revokes_existing_sessions(v7_env):
    owner_client: TestClient = v7_env["client"]
    sent = v7_env["sent_emails"]
    _bootstrap_owner(owner_client)

    # Turn off verification temporarily so signup signs in immediately
    r = owner_client.patch(
        "/api/v7/admin/settings",
        json={"require_email_verification": False},
        headers=_csrf_headers(owner_client),
    )
    assert r.status_code == 200

    u_client = TestClient(v7_env["app"])
    reg = u_client.post(
        "/api/v7/auth/register",
        json={"email": "pilot@gmail.com", "username": "pilot1", "password": "OldPassword!1"},
    )
    assert reg.status_code == 201
    assert u_client.get("/api/v7/auth/me").status_code == 200

    # Request password reset
    fp = u_client.post("/api/v7/auth/forgot-password", json={"email": "pilot@gmail.com"})
    assert fp.status_code == 200
    reset_code = sent[-1]["code"]

    # Complete reset -> revokes all existing sessions
    rp = u_client.post(
        "/api/v7/auth/reset-password",
        json={"email": "pilot@gmail.com", "code": reset_code, "new_password": "NewPassword!2"},
    )
    assert rp.status_code == 200

    # Prior session cookie is now invalid!
    assert u_client.get("/api/v7/auth/me").status_code == 401

    # Old password fails, new password succeeds
    assert u_client.post("/api/v7/auth/login", json={"identifier": "pilot1", "password": "OldPassword!1"}).status_code == 401
    ok = u_client.post("/api/v7/auth/login", json={"identifier": "pilot1", "password": "NewPassword!2"})
    assert ok.status_code == 200


def test_admin_signup_toggles_invites_domain_rules_and_user_controls(v7_env):
    owner: TestClient = v7_env["client"]
    _bootstrap_owner(owner)

    # Blocked disposable domain rejected
    anon = TestClient(v7_env["app"])
    blocked = anon.post(
        "/api/v7/auth/register",
        json={"email": "spam@mailinator.com", "username": "spammer", "password": "Password123!"},
    )
    assert blocked.status_code == 403

    # Turn public signups OFF
    off = owner.patch(
        "/api/v7/admin/settings",
        json={"public_signups_enabled": False},
        headers=_csrf_headers(owner),
    )
    assert off.status_code == 200
    assert anon.post(
        "/api/v7/auth/register",
        json={"email": "a@gmail.com", "username": "user_a", "password": "Password123!"},
    ).status_code == 403

    # Switch to invite-only mode + create 1-use invite
    inv_on = owner.patch(
        "/api/v7/admin/settings",
        json={"invite_only_mode": True, "require_email_verification": False},
        headers=_csrf_headers(owner),
    )
    assert inv_on.status_code == 200

    created_inv = owner.post(
        "/api/v7/admin/invites",
        json={"label": "VIP Spotter", "max_uses": 1, "expires_in_hours": 24},
        headers=_csrf_headers(owner),
    )
    assert created_inv.status_code == 201
    invite_code = created_inv.json()["code"]
    assert invite_code.startswith("PA-")

    # Without invite fails; wrong invite fails; valid invite succeeds; second use fails
    assert anon.post(
        "/api/v7/auth/register",
        json={"email": "vip@gmail.com", "username": "vipuser", "password": "Password123!"},
    ).status_code == 403
    assert anon.post(
        "/api/v7/auth/register",
        json={"email": "vip@gmail.com", "username": "vipuser", "password": "Password123!", "invite_code": "PA-BAD0-BAD0-BAD0"},
    ).status_code == 403

    vip_client = TestClient(v7_env["app"])
    vip_reg = vip_client.post(
        "/api/v7/auth/register",
        json={"email": "vip@gmail.com", "username": "vipuser", "password": "Password123!", "invite_code": invite_code},
    )
    assert vip_reg.status_code == 201
    vip_id = vip_reg.json()["user"]["id"]

    # Regular user cannot access /admin endpoints
    assert vip_client.get("/api/v7/admin/overview").status_code == 403

    # Single-use invite exhausted
    assert anon.post(
        "/api/v7/auth/register",
        json={"email": "vip2@gmail.com", "username": "vipuser2", "password": "Password123!", "invite_code": invite_code},
    ).status_code == 403

    # Owner suspends VIP user -> immediately revokes VIP's active session!
    susp = owner.patch(
        f"/api/v7/admin/users/{vip_id}",
        json={"is_suspended": True, "suspended_reason": "Abuse test"},
        headers=_csrf_headers(owner),
    )
    assert susp.status_code == 200
    assert vip_client.get("/api/v7/auth/me").status_code == 401

    # Owner cannot demote or delete the last owner
    owner_id = owner.get("/api/v7/auth/me").json()["user"]["id"]
    assert owner.patch(
        f"/api/v7/admin/users/{owner_id}",
        json={"role": "user"},
        headers=_csrf_headers(owner),
    ).status_code == 409
    assert owner.delete(f"/api/v7/admin/users/{owner_id}", headers=_csrf_headers(owner)).status_code == 409


@pytest.mark.asyncio
async def test_unified_admin_overview_search_encrypted_email_providers_and_combined_telegram(v7_env):
    owner: TestClient = v7_env["client"]
    legacy_db: SQLiteDatabase = v7_env["legacy_db"]
    _bootstrap_owner(owner)
    owner_id = owner.get("/api/v7/auth/me").json()["user"]["id"]

    # Seed push devices (iOS PWA, Android, Desktop + 1 stale) & paired LAN node
    now = utc_now_iso()
    for plat, active, label in (
        ("ios_pwa", 1, "iPhone 16 Pro"),
        ("android", 1, "Pixel 9"),
        ("desktop", 1, "MacBook Chrome"),
        ("android", 0, "Old Phone"),
    ):
        v7_db.execute(
            """
            INSERT INTO push_subscriptions (
                id, user_id, device_label, platform, browser, endpoint, p256dh, auth,
                is_active, fail_count, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'Safari', ?, 'p256', 'auth', ?, 0, ?, ?)
            """,
            (uuid4().hex, owner_id, label, plat, f"https://push.example/{uuid4().hex}", active, now, now),
        )
    v7_db.execute(
        """
        INSERT INTO linked_nodes (
            id, user_id, node_name, lan_url, exposure_mode, app_version, is_online, created_at, updated_at
        ) VALUES (?, ?, 'Roof Raspberry Pi', 'http://192.168.1.50:8000', 'lan_plus_cloud', '7.0.0', 1, ?, ?)
        """,
        (uuid4().hex, owner_id, now, now),
    )

    # Seed legacy Telegram user, location & profile
    await legacy_db["users"].insert_one(
        {
            "user_id": 555001,
            "username": "tg_spotter",
            "first_name": "Kaan",
            "setup_complete": True,
            "is_admin": False,
            "created_at": datetime.now(timezone.utc),
            "last_active": datetime.now(timezone.utc),
        }
    )
    await legacy_db["locations"].insert_one(
        {"user_id": 555001, "latitude": 41.01, "longitude": 28.97, "radius_km": 20.0}
    )
    await legacy_db["preferences"].insert_one(
        {"user_id": 555001, "selected_categories": ["Military", "Large Airliners"]}
    )

    # Create encrypted email provider (Resend API) -> secrets never echoed back
    prov_resp = owner.post(
        "/api/v7/admin/email-providers",
        json={
            "name": "Primary Resend Fallback",
            "provider_type": "resend",
            "priority": 20,
            "from_email": "planealerts-summary@mail.xtenrore.com",
            "config": {"endpoint": "https://api.resend.com/emails"},
            "secrets": {"api_key": "re_live_super_secret_token"},
            "daily_limit": 100,
        },
        headers=_csrf_headers(owner),
    )
    assert prov_resp.status_code == 201, prov_resp.text
    assert "re_live_super_secret_token" not in prov_resp.text
    assert prov_resp.json()["provider"]["has_secrets"] is True

    # Verify DB stored AES-256-GCM ciphertext, not plaintext
    raw_prov = v7_db.fetch_one("SELECT encrypted_secrets FROM email_providers WHERE id = ?", (prov_resp.json()["provider"]["id"],))
    assert raw_prov is not None
    assert raw_prov["encrypted_secrets"].startswith("v7enc:1:")
    assert "re_live_super_secret_token" not in raw_prov["encrypted_secrets"]

    # Unified Overview shows BOTH v7 push device breakdown AND legacy Telegram stats
    ov = owner.get("/api/v7/admin/overview")
    assert ov.status_code == 200, ov.text
    data = ov.json()
    assert data["push_devices"]["active"] == 3
    assert data["push_devices"]["stale"] == 1
    assert data["push_devices"]["by_platform"]["ios_pwa"] == 1
    assert data["push_devices"]["by_platform"]["android"] == 1
    assert data["push_devices"]["by_platform"]["desktop"] == 1
    assert data["linked_nodes"]["online"] == 1
    assert data["legacy_telegram"]["telegram_total_users"] == 1
    assert data["legacy_telegram"]["telegram_active_users"] == 1

    # Global search finds push devices, nodes, and legacy Telegram users
    s_dev = owner.get("/api/v7/admin/search", params={"q": "iPhone"}).json()
    assert len(s_dev["devices"]) == 1
    s_node = owner.get("/api/v7/admin/search", params={"q": "Raspberry"}).json()
    assert len(s_node["nodes"]) == 1
    s_tg = owner.get("/api/v7/admin/search", params={"q": "tg_spotter"}).json()
    assert len(s_tg["telegram"]) == 1

    # Combined Telegram Owner Dashboard controls work cleanly under v7 Admin cookie+CSRF
    tg_ctrl = owner.patch(
        "/api/v7/admin/telegram/users/555001/controls",
        json={"priority_enabled": True, "delay_seconds": 10.0, "radius_km": 35.0},
        headers=_csrf_headers(owner),
    )
    assert tg_ctrl.status_code == 200, tg_ctrl.text
    assert tg_ctrl.json()["controls"]["priority_enabled"] is True
    assert tg_ctrl.json()["radius_km"] == 35.0

    # Link legacy Telegram user to v7 owner account & auto-import their Telegram location/profile!
    link_resp = owner.post(
        "/api/v7/admin/telegram/link",
        json={"v7_user_id": owner_id, "telegram_user_id": 555001, "telegram_username": "tg_spotter", "import_profiles": True},
        headers=_csrf_headers(owner),
    )
    assert link_resp.status_code == 200, link_resp.text
    assert link_resp.json()["imported_profiles"] == 1

    # Inspector shows imported profile + legacy Telegram link
    insp = owner.get(f"/api/v7/admin/users/{owner_id}").json()
    assert insp["legacy_telegram"]["telegram_user_id"] == 555001
    assert len(insp["profiles"]) == 1
    assert insp["profiles"][0]["radius_km"] == 35.0

    # Prune stale push devices
    pruned = owner.post("/api/v7/admin/push-devices/prune-stale", headers=_csrf_headers(owner))
    assert pruned.status_code == 200
    assert pruned.json()["removed"] == 1

    # Audit log recorded all actions
    audit = owner.get("/api/v7/admin/audit").json()
    actions = {item["action"] for item in audit["items"]}
    assert {"bootstrap_owner", "admin_create_email_provider", "telegram_update_controls", "telegram_link_account", "admin_prune_push_devices"}.issubset(actions)


def test_rate_limiting_code_lockout_lockdown_and_rbac_boundaries(v7_env):
    owner: TestClient = v7_env["client"]
    sent = v7_env["sent_emails"]
    _bootstrap_owner(owner)

    # Register user with email verification ON
    u1 = TestClient(v7_env["app"])
    reg = u1.post(
        "/api/v7/auth/register",
        json={"email": "lockout@gmail.com", "username": "lockuser", "password": "Password#123"},
    )
    assert reg.status_code == 201
    real_code = sent[-1]["code"]
    wrong_code = "111111" if real_code != "111111" else "222222"

    # Immediate resend blocked by 60s cooldown
    resend_fast = u1.post("/api/v7/auth/resend-code", json={"email": "lockout@gmail.com"})
    assert resend_fast.status_code == 429
    assert int(resend_fast.headers["retry-after"]) >= 1

    # 5 wrong attempts lock out the code even if the 6th attempt uses the real code
    for _ in range(5):
        r = u1.post("/api/v7/auth/verify-email", json={"email": "lockout@gmail.com", "code": wrong_code})
        assert r.status_code == 400
    locked = u1.post("/api/v7/auth/verify-email", json={"email": "lockout@gmail.com", "code": real_code})
    assert locked.status_code == 429

    # Owner force-verifies user and promotes to admin
    user_id = reg.json()["user"]["id"]
    promoted = owner.patch(
        f"/api/v7/admin/users/{user_id}",
        json={"is_verified": True, "role": "admin"},
        headers=_csrf_headers(owner),
    )
    assert promoted.status_code == 200
    assert promoted.json()["user"]["role"] == "admin"
    assert promoted.json()["user"]["is_verified"] is True

    # Promoted admin logs in on two sessions; change-password revokes the OTHER session
    admin_s1 = TestClient(v7_env["app"])
    admin_s2 = TestClient(v7_env["app"])
    assert admin_s1.post("/api/v7/auth/login", json={"identifier": "lockuser", "password": "Password#123"}).status_code == 200
    assert admin_s2.post("/api/v7/auth/login", json={"identifier": "lockuser", "password": "Password#123"}).status_code == 200

    cp = admin_s1.post(
        "/api/v7/auth/change-password",
        json={"current_password": "Password#123", "new_password": "NewAdminPass#456"},
        headers=_csrf_headers(admin_s1),
    )
    assert cp.status_code == 200
    assert admin_s1.get("/api/v7/auth/me").status_code == 200  # Current stays alive
    assert admin_s2.get("/api/v7/auth/me").status_code == 401  # Other session revoked

    # Non-owner admin CANNOT modify or delete owner, nor promote roles
    owner_id = owner.get("/api/v7/auth/me").json()["user"]["id"]
    assert admin_s1.patch(
        f"/api/v7/admin/users/{owner_id}",
        json={"display_name": "Pwned"},
        headers=_csrf_headers(admin_s1),
    ).status_code == 403
    assert admin_s1.delete(
        f"/api/v7/admin/users/{owner_id}",
        headers=_csrf_headers(admin_s1),
    ).status_code == 403

    # Create a regular user & verify read_only_lockdown blocks non-admin writes while owner can unlock
    assert owner.patch(
        "/api/v7/admin/settings",
        json={"require_email_verification": False, "allowed_email_domains": ["xtenrore.com", "gmail.com"], "max_users_cap": 3},
        headers=_csrf_headers(owner),
    ).status_code == 200

    reg_user = TestClient(v7_env["app"])
    assert reg_user.post(
        "/api/v7/auth/register",
        json={"email": "disallowed@yahoo.com", "username": "bad_dom", "password": "Password#123"},
    ).status_code == 403
    assert reg_user.post(
        "/api/v7/auth/register",
        json={"email": "third@gmail.com", "username": "thirduser", "password": "Password#123"},
    ).status_code == 201
    # 4th user hits max_users_cap=3
    assert TestClient(v7_env["app"]).post(
        "/api/v7/auth/register",
        json={"email": "fourth@gmail.com", "username": "fourthuser", "password": "Password#123"},
    ).status_code == 403

    # Enable read_only_lockdown -> non-admin PATCH /me gets 503, owner can still unlock
    assert owner.patch(
        "/api/v7/admin/settings",
        json={"read_only_lockdown": True},
        headers=_csrf_headers(owner),
    ).status_code == 200
    assert reg_user.patch(
        "/api/v7/auth/me",
        json={"display_name": "Blocked"},
        headers=_csrf_headers(reg_user),
    ).status_code == 503
    assert owner.patch(
        "/api/v7/admin/settings",
        json={"read_only_lockdown": False},
        headers=_csrf_headers(owner),
    ).status_code == 200
    assert reg_user.patch(
        "/api/v7/auth/me",
        json={"display_name": "Allowed"},
        headers=_csrf_headers(reg_user),
    ).status_code == 200

    # Logout revokes session
    assert reg_user.post("/api/v7/auth/logout", headers=_csrf_headers(reg_user)).status_code == 200
    assert reg_user.get("/api/v7/auth/me").status_code == 401


def test_main_app_mounts_v7_router(v7_env):
    from app.main import app as main_app

    paths = {getattr(route, "path", "") for route in main_app.routes}
    assert "/api/v7/auth/config" in paths
    assert "/api/v7/auth/register" in paths
    assert "/api/v7/auth/verify-email" in paths
    assert "/api/v7/admin/overview" in paths
    assert "/api/v7/admin/search" in paths
    assert "/api/v7/admin/telegram/users" in paths
    assert "/api/v7/admin/email-providers" in paths
