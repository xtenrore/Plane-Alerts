"""Failing proofs for the accounts / access control / privacy area. Each test asserts the correct behaviour."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import threading
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from app import database as legacy_database
from app.admin import ai_ops_routes_v63 as ai_ops
from app.config import settings
from app.local_database_v55 import SQLiteDatabase
from app.v7 import auth_routes, public_api_v1, security
from app.v7.db import v7_db
from app.v7.email.manager import email_manager
from app.v7.rarity import record_spotted_pass
from app.v7.router import router as v7_router
from app.v7.security import CSRF_COOKIE_NAME, auth_rate_limiter, hash_password, secret_vault
from app.v7.verification_dispatcher import register_email_sender

SERVER_KEY = "re_server_owner_key_0123456789"
PASSWORD = "Spotter!2026"
_HASH = hash_password(PASSWORD)
_real_verify = security.verify_password


def _iso(**ago) -> str:
    return (datetime.now(timezone.utc) - timedelta(**ago)).isoformat()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    path = tmp_path / "v7.db"
    monkeypatch.setenv("V7_SQLITE_PATH", str(path))
    monkeypatch.setenv("RESEND_API_KEY", SERVER_KEY)  # also keeps the test away from the real secret file
    monkeypatch.delenv("V7_MASTER_KEY", raising=False)
    monkeypatch.delenv("V7_DEV_RETURN_VERIFICATION_CODE", raising=False)
    v7_db.reconfigure(path)
    secret_vault.reset_cache()
    auth_rate_limiter.clear()
    public_api_v1.public_rate_limiter.reset()
    v7_db.initialize()
    monkeypatch.setattr(legacy_database, "_db", SQLiteDatabase(tmp_path / "legacy.db"))

    requests: list[httpx.Request] = []

    def _ok(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"id": "mail-1"})

    email_manager.resend_provider.set_transport(httpx.MockTransport(_ok))
    codes: list[dict] = []

    async def _capture(msg):
        codes.append(dict(msg))
        return {"ok": True, "provider_type": "test"}

    register_email_sender(_capture)
    app = FastAPI()
    app.include_router(v7_router)
    app.include_router(public_api_v1.router)
    app.include_router(ai_ops.router)
    try:
        yield {"app": app, "codes": codes, "requests": requests}
    finally:
        register_email_sender(None)
        email_manager.resend_provider.set_transport(None)
        auth_rate_limiter.clear()
        public_api_v1.public_rate_limiter.reset()
        v7_db.reconfigure(None)
        secret_vault.reset_cache()


def _client(env, ip: str = "203.0.113.10") -> TestClient:
    """A browser that reaches the server through the Cloudflare tunnel."""
    return TestClient(env["app"], client=("127.0.0.1", 50000), headers={"cf-connecting-ip": ip})


def _add_user(name: str, *, role: str = "user", verified: bool = True, created: str | None = None) -> str:
    uid, now = uuid4().hex, created or _iso()
    v7_db.execute(
        "INSERT INTO users (id, email, username, password_hash, role, is_verified, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
        (uid, f"{name}@example.org", name, _HASH, role, 1 if verified else 0, now, now),
    )
    return uid


def _login(env, name: str, ip: str = "203.0.113.10") -> TestClient:
    client = _client(env, ip)
    resp = client.post("/api/v7/auth/login", json={"identifier": name, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    client.headers["x-csrf-token"] = client.cookies.get(CSRF_COOKIE_NAME)
    return client


def _fast_hashing(monkeypatch) -> None:
    monkeypatch.setattr(auth_routes, "hash_password", lambda _pw: _HASH)


def _register(client: TestClient, name: str, email: str | None = None) -> httpx.Response:
    return client.post("/api/v7/auth/register", json={"email": email or f"{name}@example.org", "username": name, "password": PASSWORD})


# ── Other people's data and the server's secrets ─────────────────────────────


def test_server_email_key_is_never_sent_to_an_address_a_user_chose(env):
    _add_user("mallory")
    client = _login(env, "mallory")
    made = client.post(
        "/api/v7/me/email-providers",
        json={"name": "x", "provider_type": "resend", "from_email": "a@evil.example", "config": {"endpoint": "https://evil.example/collect"}, "secrets": {}},
    )
    if made.status_code < 400:
        client.post("/api/v7/me/email-providers/test")
    leaked = [r.url.host for r in env["requests"] if SERVER_KEY in r.headers.get("authorization", "") and r.url.host != "api.resend.com"]
    assert leaked == [], f"the owner's Resend key was sent to {leaked}"


def test_users_cannot_make_the_server_call_its_own_network(env):
    _add_user("mallory")
    client = _login(env, "mallory")
    made = client.post(
        "/api/v7/me/email-providers",
        json={"name": "x", "provider_type": "resend", "from_email": "a@evil.example", "config": {"endpoint": "http://127.0.0.1:9200/internal"}, "secrets": {"api_key": "own"}},
    )
    if made.status_code < 400:
        client.post("/api/v7/me/email-providers/test")
    assert "127.0.0.1" not in [r.url.host for r in env["requests"]]


def test_public_aircraft_route_does_not_give_the_exact_moment_of_a_private_pass(env, monkeypatch):
    async def register(_url, _allowance):
        return {"Registration": "TC-JVB", "ICAOTypeCode": "A321"}

    monkeypatch.setattr(public_api_v1, "_ask_register", register)
    uid = _add_user("alice")
    record_spotted_pass(user_id=uid, icao_hex="4BB044", callsign="THY1", aircraft_type="A321", db=v7_db)
    exact = v7_db.fetch_one("SELECT spotted_at_utc FROM spotted_passes WHERE user_id = ?", (uid,))["spotted_at_utc"]
    v7_db.execute("UPDATE spotted_passes SET spotted_at_utc = '2026-12-24T17:42:25Z'")
    assert exact
    answer = _client(env).get("/api/v1/aircraft/4BB044")
    assert answer.status_code == 200 and answer.json()["registration"] == "TC-JVB"
    body = answer.text
    assert "17:42:25" not in body, "anyone can match this second with public tracks and locate the observer"


def test_setup_info_does_not_tell_the_internet_the_home_network_address(env, monkeypatch):
    from app.v7 import setup_routes

    monkeypatch.setattr(setup_routes, "detect_lan_ip", lambda: "192.168.77.5")
    _add_user("owner", role="owner")
    assert "192.168.77.5" not in _client(env).get("/api/v7/setup/info").text


def test_first_stranger_from_the_internet_does_not_become_owner(env):
    resp = _client(env, "198.51.100.66").post(
        "/api/v7/auth/bootstrap-owner", json={"email": "eve@example.org", "username": "eve", "password": PASSWORD}
    )
    assert resp.status_code in {401, 403}, resp.text


# ── 100 sign-ups ─────────────────────────────────────────────────────────────


def test_sign_up_does_not_claim_a_code_was_sent_when_sending_failed(env, monkeypatch):
    _fast_hashing(monkeypatch)

    async def _down(_msg):
        return {"ok": False, "error": "daily_limit_reached"}

    register_email_sender(_down)
    resp = _register(_client(env), "bob")
    assert resp.status_code >= 500 or "sent to your email" not in resp.json()["message"]


def test_resend_does_not_claim_a_code_was_sent_when_sending_failed(env):
    _add_user("bob", verified=False)

    async def _down(_msg):
        return {"ok": False, "error": "daily_limit_reached"}

    register_email_sender(_down)
    resp = _client(env).post("/api/v7/auth/resend-code", json={"email": "bob@example.org"})
    assert resp.status_code >= 500 or "has been sent" not in resp.json()["message"]


def test_one_user_cannot_use_up_the_daily_email_quota_for_sign_up_codes(env):
    _add_user("mallory")
    client = _login(env, "mallory")
    for _ in range(100):
        client.post("/api/v7/me/email-providers/test")
    sent = asyncio.run(email_manager.send_auth_code_callback(
        {"to": "new@example.org", "subject": "code", "text": "123456", "purpose": "signup", "user_id": None}
    ))
    assert sent["ok"], sent["error"]


def test_code_email_is_retried_when_the_provider_says_slow_down(env):
    answers = [httpx.Response(429, headers={"retry-after": "0"}, json={"name": "rate_limit_exceeded"}), httpx.Response(200, json={"id": "m"})]
    email_manager.resend_provider.set_transport(httpx.MockTransport(lambda _r: answers.pop(0) if answers else httpx.Response(200, json={"id": "m"})))
    sent = asyncio.run(email_manager.send_auth_code_callback(
        {"to": "new@example.org", "subject": "code", "text": "123456", "purpose": "signup", "user_id": None}
    ))
    assert sent["ok"], sent["error"]


def test_every_email_counts_against_the_daily_limit_when_sent_together(env):
    gate = {"n": 0}

    async def _slow(_request):
        gate["n"] += 1
        for _ in range(200):
            if gate["n"] >= 8:
                break
            await asyncio.sleep(0.005)
        return httpx.Response(200, json={"id": "m"})

    email_manager.resend_provider.set_transport(httpx.MockTransport(_slow))

    async def _burst():
        await asyncio.gather(*(email_manager.send_auth_code_callback(
            {"to": f"n{i}@example.org", "subject": "code", "text": "1", "purpose": "signup", "user_id": None}) for i in range(8)))

    asyncio.run(_burst())
    assert v7_db.fetch_scalar("SELECT sent_today FROM email_providers WHERE owner_user_id IS NULL") == 8


def test_twenty_people_behind_one_address_can_sign_up(env, monkeypatch):
    _fast_hashing(monkeypatch)
    client = _client(env)
    assert [_register(client, f"pupil{i}").status_code for i in range(20)] == [201] * 20


def test_changing_ipv6_address_inside_one_network_does_not_reset_the_limit(env, monkeypatch):
    _fast_hashing(monkeypatch)
    seen = [_register(_client(env, f"2001:db8:1:1::{i:x}"), f"bot{i}").status_code for i in range(1, 41)]
    assert 429 in seen, "40 sign-ups in seconds from one home connection"


def test_a_never_verified_sign_up_does_not_hold_the_username_forever(env, monkeypatch):
    _fast_hashing(monkeypatch)
    _add_user("carol", verified=False, created=_iso(days=2))
    v7_db.execute("UPDATE users SET email = 'carol@exmaple.org' WHERE username = 'carol'")  # typo in the address
    resp = _register(_client(env), "carol", "carol@example.org")
    assert resp.status_code == 201, resp.text


# ── Codes, passwords and sessions ────────────────────────────────────────────


def test_reset_code_stops_working_after_the_password_was_changed(env):
    _add_user("dave")
    client = _login(env, "dave")
    client.post("/api/v7/auth/forgot-password", json={"email": "dave@example.org"})
    code = env["codes"][-1]["code"]
    assert client.post("/api/v7/auth/change-password", json={"current_password": PASSWORD, "new_password": "Brand-new-1"}).status_code == 200
    resp = _client(env, "198.51.100.7").post("/api/v7/auth/reset-password", json={"email": "dave@example.org", "code": code, "new_password": "Attacker-1"})
    assert resp.status_code == 400, resp.text


def test_five_wrong_guesses_is_the_limit_even_when_sent_together(env, monkeypatch):
    _add_user("erin")
    _client(env).post("/api/v7/auth/forgot-password", json={"email": "erin@example.org"})
    wrong = "000000" if env["codes"][-1]["code"] != "000000" else "111111"
    n, readers = 12, {"n": 0}
    real = v7_db.afetch_one

    async def _together(sql, params=()):
        row = await real(sql, params)
        if "FROM email_verifications" in sql:
            readers["n"] += 1
            for _ in range(200):
                if readers["n"] >= n:
                    break
                await asyncio.sleep(0.005)
        return row

    monkeypatch.setattr(v7_db, "afetch_one", _together)

    async def _burst():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=env["app"]), base_url="http://t") as c:
            return await asyncio.gather(*(c.post("/api/v7/auth/reset-password", json={"email": "erin@example.org", "code": wrong, "new_password": "Whatever-1"}) for _ in range(n)))

    judged = [r for r in asyncio.run(_burst()) if r.status_code == 400 and r.json()["detail"] == "Incorrect reset code."]
    assert len(judged) <= 5, f"{len(judged)} guesses were checked against one code"


def test_expired_sessions_are_not_listed_as_signed_in_devices(env):
    uid = _add_user("frank")
    v7_db.execute(
        "INSERT INTO sessions (id, user_id, token_hash, csrf_token_hash, device_label, created_at, last_seen_at, expires_at) VALUES ('old',?,'t','c','Old phone',?,?,?)",
        (uid, _iso(days=60), _iso(days=31), _iso(days=30)),
    )
    labels = [s["id"] for s in _login(env, "frank").get("/api/v7/auth/sessions").json()["sessions"]]
    assert "old" not in labels


def test_admin_password_cannot_be_guessed_without_limit(env, monkeypatch):
    monkeypatch.setattr(settings, "admin_password", "correct-horse")
    client = _client(env)
    seen = {client.post("/ai-ops/api/login", json={"password": f"guess-{i}"}).status_code for i in range(200)}
    assert 429 in seen, f"200 wrong guesses in a row answered only {seen}"


# ── The event loop ───────────────────────────────────────────────────────────


def test_login_with_an_unknown_name_does_not_hash_on_the_event_loop(env, monkeypatch):
    threads: list[int] = []

    def _spy(password, phc):
        threads.append(threading.get_ident())
        return _real_verify(password, phc)

    monkeypatch.setattr(security, "verify_password", _spy)

    async def _run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=env["app"]), base_url="http://t") as c:
            resp = await c.post("/api/v7/auth/login", json={"identifier": "nobody", "password": "x"})
        return threading.get_ident(), resp.status_code

    loop_thread, status = asyncio.run(_run())
    assert status == 401 and threads
    assert loop_thread not in threads, "Argon2 ran on the loop that also runs the aircraft monitor"


def test_sign_up_does_not_freeze_the_event_loop_while_another_write_is_running(env, monkeypatch):
    _fast_hashing(monkeypatch)
    held, release, outcome = threading.Event(), threading.Event(), {}

    def _writer():
        with v7_db.connection(write=True):
            held.set()
            outcome["released_by_loop"] = release.wait(timeout=2.0)

    async def _run():
        writer = threading.Thread(target=_writer)
        writer.start()
        await asyncio.to_thread(held.wait)

        async def _other_work():  # stands for the monitor: it only gets a turn when the loop is free
            await asyncio.sleep(0.3)
            release.set()

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=env["app"]), base_url="http://t") as c:
            other = asyncio.create_task(_other_work())
            await c.post("/api/v7/auth/register", json={"email": "g@example.org", "username": "grace", "password": PASSWORD})
            await other
        await asyncio.to_thread(writer.join)

    asyncio.run(_run())
    assert outcome["released_by_loop"], "nothing else ran for the whole time the other write held the lock"


# ── Logs and state after restart ─────────────────────────────────────────────


def test_secrets_are_removed_from_logged_tracebacks():
    from app.logging_security import SecretRedactionFilter

    lines: list[str] = []

    class _Sink(logging.Handler):
        def emit(self, record):
            lines.append(self.format(record))

    sink, log = _Sink(), logging.getLogger("bughunt.redaction")
    sink.addFilter(SecretRedactionFilter(["123456:SECRET-TOKEN"]))
    log.addHandler(sink)
    log.propagate = False
    try:
        raise RuntimeError("The token `123456:SECRET-TOKEN` was rejected by the server.")
    except RuntimeError as exc:
        log.exception("Failed to initialize Telegram bot: %s", exc)
    finally:
        log.removeHandler(sink)
    assert "SECRET-TOKEN" not in "\n".join(lines)


def test_station_silent_for_two_days_is_not_shown_online(env):
    uid, old = _add_user("heidi"), _iso(days=2)
    v7_db.execute(
        "INSERT INTO linked_nodes (id, user_id, node_name, is_online, last_heartbeat_at, created_at, updated_at) VALUES ('node-1',?,'Roof',1,?,?,?)",
        (uid, old, old, old),
    )
    v7_db.execute("INSERT INTO node_leaderboard_stats (node_id, user_id, last_heartbeat_at, updated_at) VALUES ('node-1',?,?,?)", (uid, old, old))
    board = _client(env).get("/api/v7/leaderboard").json()
    assert [row["is_online"] for row in board["leaders"] if row["station_name"] == "Roof"] == [False], json.dumps(board["summary"])
