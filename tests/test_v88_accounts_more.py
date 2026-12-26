"""More tests for accounts, sign-in, email and the accounts database, beside the proofs in test_v88_accounts.py."""
from __future__ import annotations

import ast
import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import signal
import socket
import sqlite3
import stat
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI, HTTPException
import httpx
import pytest

from app import front_door
from app.v7 import auth_routes, daily_summary, housekeeping, outside, password_desk, security, user_routes
from app.v7.alert_books import alert_books
from app.v7.channels.base import FlightAlertPayload
from app.v7.channels.webpush import WebPushChannel, validate_push_subscription_keys, vapid_manager
from app.v7.db import MIGRATIONS_DIR, V7Database, v7_db
from app.v7.email import manager, providers
from app.v7.email.manager import email_manager
from app.v7.email.providers import EmailMessagePayload
from app.v7.rarity import record_spotted_pass
from app.v7.relay import relay_hub
from app.v7.threads import UrgentFirst
from app.v7.verification_dispatcher import register_email_sender
from tests.blocking_calls import blocking_calls
from tests.test_v88_accounts import PASSWORD, _add_user, _client, _iso, _login, _register, env  # noqa: F401

APP = Path(__file__).resolve().parents[1] / "app"
HOME = "192.168.1.20"
TOMORROW = datetime.combine(datetime.now(timezone.utc).date() + timedelta(days=1), datetime.min.time(), timezone.utc).isoformat()


@pytest.fixture()
def quick_passwords(monkeypatch):
    """Real hashes take 0.2 s each. These are only as good as needed to tell passwords apart."""
    monkeypatch.setattr(auth_routes, "hash_password", lambda password: f"quick:{password}")
    monkeypatch.setattr(auth_routes, "verify_password", lambda password, phc: phc in (f"quick:{password}",) or (password == PASSWORD and phc.startswith("$argon2id$")))


def _real_mail(env, *answers: httpx.Response) -> list[httpx.Request]:
    """Codes go through the real email manager; the mail service gives these answers, then takes everything."""
    register_email_sender(email_manager.send_auth_code_callback, email_manager.next_code_at)
    left, seen = list(answers), []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return left.pop(0) if left else httpx.Response(200, json={"id": "m"})

    email_manager.resend_provider.set_transport(httpx.MockTransport(answer))
    return seen


def _letter(purpose: str, to: str = "a@example.org") -> EmailMessagePayload:
    return EmailMessagePayload(to=to, subject="s", text="t", purpose=purpose)


# ── The database ─────────────────────────────────────────────────────────────


def test_no_database_call_runs_on_the_event_loop() -> None:
    allowed = {"channels/webpush.py send_to_subscription self._vapid.build_authorization_header()"}  # the key is loaded just before
    found = {f"{line.split(':')[0]} {line.split(' ')[1]} {line.rsplit(' ', 1)[1]}" for line in blocking_calls(APP / "v7")}
    assert found - allowed == set(), "use the methods with an a in front: afetch_one, aread, awrite, awrite_audit, ..."


def test_the_search_for_blocking_calls_finds_them(tmp_path) -> None:
    (tmp_path / "one.py").write_text(
        "async def direct(db):\n    db.execute('x')\n"
        "def helper(db):\n    return db.fetch_one('x')\n"
        "async def hidden(db):\n    return helper(db)\n"
        "async def fine(db):\n    def save(books):\n        books.execute('x')\n    await db.awrite(save)\n    return await db.aread(lambda books: helper(books))\n"
    )
    assert [line.split(" ")[1] for line in blocking_calls(tmp_path)] == ["direct", "hidden"]


def test_every_look_up_of_a_pass_uses_an_index(env) -> None:
    statements = {
        node.value for file in (APP / "v7").rglob("*.py") for node in ast.walk(ast.parse(file.read_text()))
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and "spotted_passes" in node.value
        and node.value.split()[:1] in (["SELECT"], ["UPDATE"], ["DELETE"]) and "server_passes_detected" not in node.value  # the total of all passes
    }
    assert len(statements) >= 10
    with v7_db.connection() as conn:
        for sql in statements:
            plan = " ".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, ("x",) * sql.count("?")))
            assert "SCAN" not in plan, sql


def test_removing_a_person_reads_no_whole_table(env) -> None:
    with v7_db.connection() as conn:
        links = [
            (table["name"], link["from"]) for table in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
            for link in conn.execute(f"PRAGMA foreign_key_list({table['name']})").fetchall()
            if table["name"] not in {"system_settings", "invite_codes", "node_leaderboard_stats"}  # a handful of rows
        ]
        for table, column in links:
            plan = " ".join(row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN SELECT rowid FROM {table} WHERE {column} = ?", ("x",)))
            assert "SCAN" not in plan, f"{table}.{column}"


async def test_reading_goes_on_while_somebody_writes(env) -> None:
    held, release = threading.Event(), threading.Event()

    def slow(_books) -> None:
        held.set()
        release.wait(5.0)

    writing = asyncio.create_task(v7_db.awrite(slow))
    await asyncio.to_thread(held.wait)
    async with asyncio.timeout(2.0):
        assert await v7_db.aget_setting("max_nodes_per_user") == 5
    release.set()
    await writing


async def test_a_change_is_saved_as_a_whole_or_not_at_all(env) -> None:
    def half(books) -> None:
        books.set_settings({"maintenance_mode": True})
        raise HTTPException(status_code=409)

    with pytest.raises(HTTPException):
        await v7_db.awrite(half)
    assert await v7_db.aget_setting("maintenance_mode") is False
    assert await v7_db.aexecute("UPDATE system_settings SET updated_at = 'x' WHERE key = 'maintenance_mode'") == 1


async def test_alerts_are_saved_before_the_website(env) -> None:
    order, held, release = [], threading.Event(), threading.Event()

    def slow(_books) -> None:
        held.set()
        release.wait(5.0)

    waiting = [asyncio.create_task(v7_db.awrite(slow))]
    await asyncio.to_thread(held.wait)
    waiting += [asyncio.create_task(v7_db.awrite(lambda _books, n=n: order.append(f"page {n}"))) for n in range(20)]
    await asyncio.sleep(0.05)
    entry = alert_books.add(v7_db, lambda _books: order.append("alert"))
    await asyncio.sleep(0.05)
    release.set()
    assert await alert_books.wait(entry, 2.0)
    await asyncio.gather(*waiting)
    assert order[0] == "alert" and len(order) == 21


async def test_a_database_locked_from_outside_is_noticed_once_not_by_everybody_in_turn(env, monkeypatch) -> None:
    monkeypatch.setattr("app.v7.db._BUSY_MS", 600)
    other = sqlite3.connect(v7_db.path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    started = time.monotonic()
    refused = await asyncio.gather(*(v7_db.aexecute("DELETE FROM sessions") for _ in range(6)), return_exceptions=True)
    assert all(isinstance(exc, sqlite3.OperationalError) for exc in refused)
    assert time.monotonic() - started < 0.6 + 5 * 0.25 + 0.6
    other.execute("ROLLBACK")
    other.close()
    assert await v7_db.aexecute("DELETE FROM sessions") == 0


async def test_urgent_work_does_not_wait_for_the_rest() -> None:
    threads, order, release = UrgentFirst(1, "test"), [], threading.Event()
    threads.submit(release.wait, 5.0)
    await asyncio.sleep(0.05)
    jobs = [threads.submit(order.append, n) for n in range(5)] + [threads.submit(order.append, "urgent", urgent=True)]
    assert threads.ahead_of() == 6 and threads.ahead_of(urgent=True) == 1
    jobs[2].cancel()
    release.set()
    await asyncio.gather(*(asyncio.wrap_future(job) for job in jobs if not job.cancelled()))
    assert order == ["urgent", 0, 1, 3, 4]


def test_a_database_of_8_7_keeps_its_data(tmp_path, monkeypatch) -> None:
    db = V7Database(tmp_path / "old.db")
    every = db._discover_migrations()
    assert [version for version, _, _ in every][-1] >= 8 and len({version for version, _, _ in every}) == len(every)
    monkeypatch.setattr(db, "_discover_migrations", lambda: [step for step in every if step[0] <= 6])  # what 8.7.0 had
    db.initialize()
    db.execute("INSERT INTO users (id, email, username, password_hash, created_at, updated_at) VALUES ('u', 'u@e.org', 'u', 'x', '2026', '2026')")
    db.execute("INSERT INTO email_providers (id, name, provider_type, sent_today, created_at, updated_at) VALUES ('p', 'Mine', 'resend', 7, '2026', '2026')")
    db.execute("INSERT INTO daily_summaries (id, user_id, local_date, ai_narrative, html_body, created_at) VALUES ('s', 'u', '2026-12-01', 'text', '<p>', '2026')")
    monkeypatch.setattr(db, "_discover_migrations", lambda: every)
    for _ in range(2):
        db.reconfigure(tmp_path / "old.db")
        db.initialize()
    assert db.fetch_one("SELECT sent_today, extras_today, paused_until FROM email_providers") == {"sent_today": 7, "extras_today": 0, "paused_until": ""}
    assert db.fetch_one("SELECT ai_narrative, html_body FROM daily_summaries") == {"ai_narrative": "text", "html_body": ""}
    # what 8.7.0 writes still fits afterwards
    db.execute("INSERT INTO email_providers (id, name, provider_type, created_at, updated_at) VALUES ('q', 'Old', 'brevo', '2026', '2026')")
    assert "DROP" not in (MIGRATIONS_DIR / "008_accounts.sql").read_text().upper()


async def test_old_rows_are_cleared_and_everything_else_stays(env) -> None:
    keep, gone = _add_user("keeper"), _add_user("ghost", verified=False, created=_iso(days=8))
    _add_user("late", verified=False, created=_iso(days=6))
    v7_db.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (_iso(days=400), _add_user("quiet", verified=False, created=_iso(days=400))))
    record_spotted_pass(user_id=keep, icao_hex="4BB044", spotted_at_utc=_iso(days=900), db=v7_db)
    with v7_db.connection(write=True) as conn:
        for n in range(450):
            conn.execute("INSERT INTO sessions (id, user_id, token_hash, csrf_token_hash, created_at, last_seen_at, expires_at) VALUES (?,?,?,'c','x','x',?)", (f"s{n}", keep, f"t{n}", _iso(days=31 if n else 29)))
        for days, action in ((400, "admin_update_user"), (300, "admin_update_user"), (91, "login_success"), (89, "login_success")):
            conn.execute("INSERT INTO audit_logs (id, action, created_at) VALUES (?, ?, ?)", (uuid4().hex, action, _iso(days=days)))
        for days in (91, 89):
            conn.execute("INSERT INTO email_delivery_logs (id, recipient_email, purpose, subject, status, created_at) VALUES (?, 'a', 'signup', 's', 'sent', ?)", (uuid4().hex, _iso(days=days)))
        for name, owner, days in (("open", None, 2), ("new", None, 0), ("mine", keep, 500)):
            conn.execute("INSERT INTO linked_nodes (id, user_id, node_name, created_at, updated_at) VALUES (?, ?, 'n', ?, ?)", (name, owner, _iso(days=days), _iso(days=days)))
    assert await housekeeping.tidy_accounts() == {"sessions": 449, "email_delivery_logs": 1, "audit_logs": 2, "linked_nodes": 1, "users": 1}
    assert {row["username"] for row in v7_db.fetch_all("SELECT username FROM users")} == {"keeper", "late", "quiet"} and gone
    assert {row["id"] for row in v7_db.fetch_all("SELECT id FROM linked_nodes")} == {"new", "mine"}
    assert v7_db.fetch_scalar("SELECT COUNT(*) FROM spotted_passes") == 1
    with v7_db.connection() as conn:
        for table, rule, _ in housekeeping._OLD:
            assert "SCAN" not in " ".join(row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN SELECT rowid FROM {table} WHERE {rule} LIMIT 1", ("x",)))


# ── Passwords ────────────────────────────────────────────────────────────────


async def test_passwords_are_hashed_in_another_process(monkeypatch) -> None:
    here = os.getpid()
    monkeypatch.setattr(password_desk.argon2_helper, "answer", lambda _request: pytest.fail(f"hashed in process {here}, which stops the alerts"))
    desk = password_desk.PasswordDesk(width=1)
    phc = await desk.run(security.hash_password, "a-password")
    assert phc.startswith("$argon2id$v=19$m=65536,t=2,p=2$")
    assert [await desk.run(security.verify_password, word, phc) for word in ("a-password", "another")] == [True, False]


async def test_a_helper_that_ends_is_replaced(monkeypatch) -> None:
    desk = password_desk.PasswordDesk(width=1)
    phc = await desk.run(security.hash_password, "a-password")
    pid = await desk.run(lambda: password_desk._here.helper._process.pid)
    os.kill(pid, signal.SIGKILL)
    monkeypatch.setattr(password_desk.argon2_helper, "answer", lambda _request: pytest.fail("not hashed by a helper"))
    assert await desk.run(security.verify_password, "a-password", phc)
    assert await desk.run(lambda: password_desk._here.helper._process.pid) != pid


async def test_without_helper_processes_signing_in_still_works(monkeypatch) -> None:
    def refuse(*_args, **_kwargs):
        raise PermissionError("no processes here")

    monkeypatch.setattr(password_desk.subprocess, "Popen", refuse)
    desk = password_desk.PasswordDesk(width=1)
    assert await desk.run(security.verify_password, "a-password", await desk.run(security.hash_password, "a-password"))


async def test_a_long_line_is_told_at_once_and_people_who_sign_in_go_first(monkeypatch) -> None:
    desk, order, release = password_desk.PasswordDesk(width=1), [], threading.Event()
    desk._usual_s = 1.0
    first = asyncio.create_task(desk.run(release.wait, 5.0))
    await asyncio.sleep(0.05)
    line = [asyncio.create_task(desk.run(order.append, n)) for n in range(15)]
    signing_in = asyncio.create_task(desk.run(order.append, "sign-in", urgent=True))
    await asyncio.sleep(0.05)
    refused = [task.exception() for task in line if task.done()]
    assert 3 <= len(refused) <= 5 and {exc.status_code for exc in refused} == {503}
    numbers = [int(exc.headers["Retry-After"]) for exc in refused]
    # The numbers are whole seconds, so a millisecond between two questions can take one off.
    assert numbers[0] >= 11 and numbers == sorted(numbers) and numbers[-1] - numbers[0] >= len(numbers) - 2, "one after the other"
    assert refused[0].detail["code"] == "busy"
    release.set()
    await asyncio.gather(first, signing_in, *(task for task in line if not (task.done() and task.exception())))
    assert order[0] == "sign-in"


# ── Signing up ───────────────────────────────────────────────────────────────


def test_signing_up_again_before_confirming_just_works(env, quick_passwords) -> None:
    client = _client(env)
    first = _register(client, "grace").json()
    again = _register(client, "grace")  # the page gave up waiting for the first answer
    assert again.status_code == 201 and again.json()["user"]["id"] == first["user"]["id"]
    assert len(env["codes"]) == 1, "a second email within a minute costs one of a hundred a day"
    assert again.json()["email_delivery"] == {"status": "sent"}
    done = client.post("/api/v7/auth/verify-email", json={"email": "grace@example.org", "code": env["codes"][0]["code"], "password": PASSWORD})
    assert done.status_code == 200, done.text
    taken = _register(client, "grace")
    assert taken.status_code == 409 and "email" in taken.json()["detail"]


def test_a_mistyped_address_can_be_corrected_at_once(env, quick_passwords) -> None:
    client = _client(env)
    assert _register(client, "heidi", "heidi@exmaple.org").status_code == 201
    assert _register(client, "heidi", "heidi@example.org").status_code == 201
    assert [code["to"] for code in env["codes"]] == ["heidi@exmaple.org", "heidi@example.org"]
    assert [row["email"] for row in v7_db.fetch_all("SELECT email FROM users")] == ["heidi@example.org"]
    old = client.post("/api/v7/auth/verify-email", json={"email": "heidi@example.org", "code": env["codes"][0]["code"]})
    assert old.status_code == 400 or env["codes"][0]["code"] == env["codes"][1]["code"]


def test_nobody_else_can_take_a_fresh_name(env, quick_passwords) -> None:
    client = _client(env)
    _register(client, "ivan")
    stranger = client.post("/api/v7/auth/register", json={"email": "other@example.org", "username": "ivan", "password": "Something-else-1"})
    assert stranger.status_code == 409 and "username" in stranger.json()["detail"]
    v7_db.execute("UPDATE users SET is_suspended = 1, updated_at = ?", (_iso(days=9),))
    assert _register(client, "ivan").status_code == 409, "a suspended sign-up stays blocked"


def test_the_password_typed_with_the_code_is_the_one_that_counts(env, quick_passwords) -> None:
    client = _client(env)
    _register(client, "judy")
    v7_db.execute("UPDATE email_verifications SET created_at = ?", (_iso(minutes=2),))
    other = client.post("/api/v7/auth/register", json={"email": "judy@example.org", "username": "judy", "password": "Not-from-judy-1"})
    assert other.status_code == 201 and len(env["codes"]) == 2
    done = client.post("/api/v7/auth/verify-email", json={"email": "judy@example.org", "code": env["codes"][-1]["code"], "password": PASSWORD})
    assert done.status_code == 200, done.text
    answers = [_client(env).post("/api/v7/auth/login", json={"identifier": "judy", "password": word}).status_code for word in (PASSWORD, "Not-from-judy-1")]
    assert answers == [200, 401]


def test_an_invite_is_not_used_up_by_trying_again(env, quick_passwords) -> None:
    code, prefix = security.generate_invite_code()
    v7_db.execute("INSERT INTO invite_codes (id, code_hash, code_prefix, created_at) VALUES ('i', ?, ?, 'x')", (security.sha256_hex(code), prefix))
    v7_db.set_settings({"invite_only_mode": True})
    sign_up = {"email": "kim@example.org", "username": "kim", "password": PASSWORD, "invite_code": code}
    client = _client(env)
    assert [client.post("/api/v7/auth/register", json=sign_up).status_code for _ in range(2)] == [201, 201]
    assert v7_db.fetch_scalar("SELECT used_count FROM invite_codes") == 1
    assert client.post("/api/v7/auth/register", json=sign_up | {"email": "leo@example.org", "username": "leo"}).status_code == 403


def test_when_no_code_can_be_sent_everybody_hears_from_when_on(env, quick_passwords) -> None:
    _add_user("mia")
    client = _client(env)
    quota = httpx.Response(429, json={"name": "daily_quota_exceeded", "message": "You have exceeded your daily email sending quota."})
    asked = _real_mail(env, quota)
    assert client.get("/api/v7/auth/config").json()["email_codes"] == {"available": True, "retry_at": None}
    first = _register(client, "nora").json()
    assert first["email_delivery"] == {"status": "failed", "reason": "used_up", "retry_at": TOMORROW}
    assert "00:00 UTC" in first["message"] and "saved" in first["message"]
    assert client.get("/api/v7/auth/config").json()["email_codes"] == {"available": False, "retry_at": TOMORROW}
    answers = [client.post("/api/v7/auth/resend-code", json={"email": "nora@example.org"})]
    answers += [client.post("/api/v7/auth/forgot-password", json={"email": email}) for email in ("mia@example.org", "nobody@example.org")]
    for answer in answers:
        assert answer.status_code == 503 and answer.json()["detail"]["retry_at"] == TOMORROW
        assert 0 < int(answer.headers["retry-after"]) <= 86400
    assert answers[1].json() == answers[2].json(), "this must not tell whether an account exists"
    assert len(asked) == 1, "the service said no for today, so it is not asked again and again"
    v7_db.execute("UPDATE email_providers SET paused_until = ?", (_iso(minutes=1),))  # midnight has passed
    assert client.post("/api/v7/auth/resend-code", json={"email": "nora@example.org"}).status_code == 200


def test_a_code_that_could_not_be_sent_leaves_the_one_before_valid(env, quick_passwords) -> None:
    client = _client(env)
    _register(client, "otto")
    v7_db.execute("UPDATE email_verifications SET created_at = ?", (_iso(minutes=2),))

    async def refused(_msg):
        return {"ok": False, "error": "secret details of the service", "reason": "refused"}

    register_email_sender(refused)
    answer = client.post("/api/v7/auth/resend-code", json={"email": "otto@example.org"})
    assert answer.status_code == 503 and "secret details" not in answer.text
    assert client.post("/api/v7/auth/verify-email", json={"email": "otto@example.org", "code": env["codes"][0]["code"]}).status_code == 200


async def test_asking_twice_while_a_code_is_on_its_way_sends_one(env, monkeypatch) -> None:
    monkeypatch.setattr(auth_routes, "_ANSWER_WITHIN_S", 0.1)
    sent, release = [], asyncio.Event()

    async def slow(msg):
        sent.append(msg["code"])
        await release.wait()
        return {"ok": True}

    register_email_sender(slow)
    who = {"user_id": _add_user("pia", verified=False), "email": "pia@example.org", "username": "pia", "purpose": "signup"}
    answers = [await auth_routes._issue_verification_code(**who) for _ in range(2)]
    assert [delivery for _, delivery in answers] == [{"status": "queued"}] * 2 and len(sent) == 1
    assert v7_db.fetch_scalar("SELECT COUNT(*) FROM email_verifications") == 0, "it counts once the service has taken it"
    release.set()
    await asyncio.gather(*(task for _, task in auth_routes._on_their_way.values()))
    assert v7_db.fetch_scalar("SELECT COUNT(*) FROM email_verifications") == 1


def test_codes_for_one_person_are_limited(env) -> None:
    uid = _add_user("quin")
    sent = []
    for n in range(16):
        ip = "198.51.100.7" if n < 8 else f"203.0.113.{n}"
        assert _client(env, ip).post("/api/v7/auth/forgot-password", json={"email": "quin@example.org"}).status_code == 200
        v7_db.execute("UPDATE email_verifications SET created_at = ? WHERE user_id = ? AND created_at > ?", (_iso(minutes=30 - n), uid, _iso(minutes=1)))
        sent.append(len(env["codes"]))
    assert sent[7] == 5, "one network cannot use up what a person may get in a day"
    assert sent[-1] == auth_routes._CODES_A_DAY


# ── The first account ────────────────────────────────────────────────────────

OWNER = {"email": "owner@example.org", "username": "owner", "password": PASSWORD}


def _at_home(env, host: str = "192.168.1.5"):
    from fastapi.testclient import TestClient

    return TestClient(env["app"], client=(HOME, 50000), base_url=f"http://{host}:8000")


def test_the_owner_signs_up_at_home_even_after_others(env, quick_passwords) -> None:
    assert _register(_client(env), "early").status_code == 201
    client = _at_home(env)
    config = client.get("/api/v7/auth/config").json()
    assert config["needs_initial_owner_setup"] and not config["setup_code_needed"]
    made = client.post("/api/v7/auth/bootstrap-owner", json=OWNER)
    assert made.status_code == 201 and made.json()["user"]["role"] == "owner"
    assert client.post("/api/v7/auth/bootstrap-owner", json=OWNER | {"email": "two@example.org", "username": "two"}).status_code == 409


def test_from_outside_the_setup_code_is_needed(env, quick_passwords) -> None:
    client = _client(env, "198.51.100.66")
    assert client.get("/api/v7/auth/config").json()["setup_code_needed"] is True
    refused = client.post("/api/v7/auth/bootstrap-owner", json=OWNER | {"setup_code": "PA-AAAA-AAAA-AAAA"})
    assert refused.status_code == 403 and refused.json()["detail"]["code"] == "setup_code_needed"
    file = v7_db.path.parent / "setup-code.txt"
    assert stat.S_IMODE(file.stat().st_mode) == 0o600 and file.read_text().strip() not in refused.text
    made = client.post("/api/v7/auth/bootstrap-owner", json=OWNER | {"setup_code": file.read_text().strip().lower()})
    assert made.status_code == 201, made.text
    assert not file.exists()


def test_a_foreign_name_that_points_home_is_not_home(env) -> None:
    assert _at_home(env, "rebound.example").post("/api/v7/auth/bootstrap-owner", json=OWNER).status_code == 403


# ── Signing in ───────────────────────────────────────────────────────────────


def _try(env, name: str, ip: str, password: str = "wrong") -> int:
    return _client(env, ip).post("/api/v7/auth/login", json={"identifier": name, "password": password}).status_code


def test_a_stranger_cannot_keep_somebody_out(env, quick_passwords) -> None:
    _add_user("rosa")
    assert [_try(env, "rosa", "198.51.100.9") for _ in range(11)] == [401] * 10 + [429]
    assert _try(env, "ROSA@example.org", "198.51.100.9", PASSWORD) == 429, "name and email count together"
    assert _try(env, "rosa", "203.0.113.77", PASSWORD) == 200


def test_guesses_from_everywhere_stop_at_places_nobody_knows(env, quick_passwords) -> None:
    _add_user("sam")
    assert _try(env, "sam", "2001:db8:7:7::1", PASSWORD) == 200
    seen = [_try(env, "sam", f"198.51.{n}.1") for n in range(101)]
    assert seen == [401] * 100 + [429]
    assert _try(env, "sam", "203.0.113.200", PASSWORD) == 429
    assert _try(env, "sam", "2001:db8:7:7::99", PASSWORD) == 200, "the home network this person has signed in from before"


def test_a_whole_school_can_sign_in(env, quick_passwords) -> None:
    for n in range(70):
        _add_user(f"pupil{n}")
    assert {_try(env, f"pupil{n}", "203.0.113.10", PASSWORD) for n in range(70)} == {200}


def test_limits_are_kept_for_as_long_as_they_last(monkeypatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(security.time, "monotonic", lambda: clock[0])
    limiter = security.SlidingWindowRateLimiter()
    for _ in range(3):
        assert limiter.check("long", limit=3, window_seconds=900)[0]
    clock[0] += 400
    limiter.check("short", limit=5, window_seconds=60)  # tidying up must not go by the window of whoever comes next
    assert limiter.check("long", limit=3, window_seconds=900) == (False, 501)
    limiter.give_back("long")
    assert limiter.check("long", limit=3, window_seconds=900)[0]
    clock[0] += 2000
    limiter.check("short", limit=5, window_seconds=60)
    assert set(limiter._buckets) == {"short"}


# ── Email ────────────────────────────────────────────────────────────────────


async def test_seventy_codes_still_go_out_whatever_else_is_sent(env, monkeypatch) -> None:
    seen = _real_mail(env)
    monkeypatch.setattr(manager, "_GAP_S", {})  # not eight a second, that takes too long here
    extras = [await email_manager.send_email(_letter("daily_summary")) for _ in range(40)]
    codes = [await email_manager.send_email(_letter("signup")) for _ in range(75)]
    assert [res.ok for res in extras] == [True] * 30 + [False] * 10
    assert [res.ok for res in codes] == [True] * 70 + [False] * 5 and len(seen) == 100
    assert codes[-1].reason == extras[-1].reason == "used_up" and codes[-1].retry_at == TOMORROW


async def test_a_message_is_not_sent_twice_when_the_answer_gets_lost(env) -> None:
    keys = []

    def flaky(request: httpx.Request) -> httpx.Response:
        keys.append(request.headers["idempotency-key"])
        if len(keys) == 1:
            raise httpx.ReadTimeout("no answer", request=request)
        return httpx.Response(200, json={"id": "m"})

    email_manager.resend_provider.set_transport(httpx.MockTransport(flaky))
    assert (await email_manager.send_email(_letter("signup"))).ok
    assert len(keys) == 2 and keys[0] == keys[1], "with the same key the service sends it only once"
    assert v7_db.fetch_scalar("SELECT sent_today FROM email_providers") == 1


async def test_a_refused_message_costs_nothing_and_is_not_repeated(env) -> None:
    seen = _real_mail(env, httpx.Response(422, json={"name": "validation_error"}))
    result = await email_manager.send_email(_letter("signup"))
    assert (result.ok, result.reason, len(seen)) == (False, "refused", 1)
    assert v7_db.fetch_scalar("SELECT sent_today FROM email_providers") == 0
    assert "422" in v7_db.fetch_scalar("SELECT last_error FROM email_providers")


async def test_a_switched_off_sender_is_not_used(env) -> None:
    email_manager.ensure_default_providers()
    v7_db.execute("UPDATE email_providers SET enabled = 0")
    result = await email_manager.send_email(_letter("signup"))
    assert (result.ok, result.reason) == (False, "not_set_up") and env["requests"] == []
    assert await email_manager.next_code_at() == ""


def _own_sender(uid: str, provider_type: str, config: dict, *, secrets: dict | None = None) -> None:
    pid = uuid4().hex
    v7_db.execute(user_routes._INSERT_SENDER_SQL, (
        pid, uid, "Mine", provider_type, 1, "me@example.org", "Me", json.dumps(config),
        security.secret_vault.encrypt_dict(secrets, aad=f"email_provider:{pid}") if secrets else "", "x", "x",
    ))


def test_testing_an_own_sender_tests_that_one(env) -> None:
    uid = _add_user("tess")
    client = _login(env, "tess")
    _own_sender(uid, "resend", {})  # without a key it cannot work
    answer = client.post("/api/v7/me/email-providers/test").json()
    assert not answer["ok"] and "not configured" in answer["error"] and env["requests"] == []


def test_one_person_cannot_use_up_the_emails_for_summaries(env) -> None:
    for name in ("greedy", "modest"):
        _add_user(name)
    greedy = _login(env, "greedy")
    answers = [greedy.post("/api/v7/me/email-providers/test").status_code for _ in range(3)]
    answers += [greedy.post("/api/v7/me/daily-summary/preview", json={"deliver": True}).status_code for _ in range(2)]
    assert answers == [200, 200, 200, 429, 429]
    assert _login(env, "modest").post("/api/v7/me/email-providers/test").json()["ok"]
    long = {"name": "x", "provider_type": "resend", "from_email": "a@example.org", "config": {"x": "y" * 9000}}
    assert greedy.post("/api/v7/me/email-providers", json=long).status_code == 400


def test_people_do_not_see_what_the_servers_mail_service_said(env) -> None:
    _add_user("uma")
    _real_mail(env, *[httpx.Response(403, text="key re_123 is suspended")] * 5)
    answer = _login(env, "uma").post("/api/v7/me/email-providers/test").json()
    assert not answer["ok"] and "re_123" not in json.dumps(answer) and answer["error"]


# ── Addresses that users choose ──────────────────────────────────────────────


@contextmanager
def _neighbour(monkeypatch):
    """A program in our own network, reached by names that somebody else controls. Yields its port and who connected."""
    connected: list[str] = []
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]

        def serve() -> None:
            while True:
                try:
                    peer, _ = server.accept()
                except OSError:
                    return
                connected.append("connected")
                peer.sendall(b"554 go away\r\n")
                peer.close()

        threading.Thread(target=serve, daemon=True).start()
        monkeypatch.setattr(
            socket, "getaddrinfo",
            lambda host, asked_port, *_args, **_kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", int(asked_port or port)))],
        )
        yield port, connected


@pytest.mark.parametrize("address", [
    "127.0.0.1", "10.0.0.8", "172.20.1.1", "192.168.1.1", "100.64.3.2", "169.254.169.254", "0.0.0.0", "224.0.0.1", "255.255.255.255",
    "::1", "::", "fe80::1", "fd00::1", "fec0::1", "ff02::1", "::ffff:127.0.0.1", "::ffff:192.168.1.1", "64:ff9b::a00:1", "2002:7f00:1::1",
])
def test_addresses_inside(address: str) -> None:
    assert not outside.is_outside(address) and outside.looks_inside(address)


def test_addresses_outside(monkeypatch) -> None:
    monkeypatch.setattr(outside, "_own_ranges", lambda _now: ())
    for address in ("8.8.8.8", "142.250.1.95", "2606:4700::1111", "64:ff9b::808:808"):
        assert outside.is_outside(address)
    for name in ("fcm.googleapis.com", "web.push.apple.com", "smtp.example.org"):
        assert not outside.looks_inside(name)
    for name in ("localhost", "nas", "printer.local", "router.lan", "a.internal", "x.localhost."):
        assert outside.looks_inside(name)


def test_devices_next_to_the_server_are_inside_even_with_public_addresses(monkeypatch) -> None:
    import ipaddress

    monkeypatch.setattr(outside, "_own_ranges", lambda _now: (ipaddress.ip_network("2a02:810:1:200::/56"), ipaddress.ip_network("198.41.0.4/32")))
    assert not outside.is_outside("2a02:810:1:2ff::9") and not outside.is_outside("198.41.0.4")
    assert outside.is_outside("2a02:810:1:300::9") and outside.is_outside("198.41.0.5")


async def test_a_users_mail_server_must_be_outside_but_the_owners_may_not(env, monkeypatch) -> None:
    letter, uid, owner = _letter("diagnostic"), _add_user("vic"), _add_user("boss", role="owner")
    with _neighbour(monkeypatch) as (port, connected):
        for use_ssl in (False, True):
            _own_sender(uid, "custom_smtp", {"host": "mail.somebody.example", "port": port, "use_ssl": use_ssl})
        _own_sender(uid, "local_smtp", {"port": port})
        refused = await email_manager.send_email(letter, owner_user_id=uid, only_own=True)
        assert (refused.ok, refused.reason, connected) == (False, "refused", []) and "not a public address" in refused.error
        _own_sender(owner, "custom_smtp", {"host": "mail.home.example", "port": port, "starttls": False})
        await email_manager.send_email(letter, owner_user_id=owner, only_own=True)
        assert connected == ["connected"], "the people who run the server may use a mail server at home"


def test_a_mail_server_at_home_is_refused_when_it_is_entered(env) -> None:
    _add_user("wim")
    client = _login(env, "wim")
    sender = {"name": "x", "from_email": "a@example.org", "secrets": {"password": "p"}}
    answers = [
        client.post("/api/v7/me/email-providers", json=sender | more).status_code for more in (
            {"provider_type": "local_smtp"}, {"provider_type": "custom_smtp", "config": {"host": "192.168.1.1"}},
            {"provider_type": "custom_smtp", "config": {"host": "localhost"}}, {"provider_type": "custom_smtp", "config": {"host": "smtp.example.org"}},
        )
    ]
    assert answers == [403, 400, 400, 201]
    assert [client.post("/api/v7/me/email-providers", json=sender | {"provider_type": "resend"}).status_code for _ in range(5)] == [201] * 4 + [403]


async def test_a_mail_server_that_never_finishes_is_given_up(env, monkeypatch) -> None:
    monkeypatch.setattr(providers, "_SMTP_LIMIT_S", 0.5)
    with socket.create_server(("127.0.0.1", 0)) as server:
        def drip() -> None:
            peer, _ = server.accept()
            try:
                while True:
                    peer.sendall(b"220-wait\r\n")
                    time.sleep(0.05)
            except OSError:
                pass

        threading.Thread(target=drip, daemon=True).start()
        started = time.monotonic()
        result = await providers.SMTPProvider().send(_letter("diagnostic"), config={"host": "127.0.0.1", "port": server.getsockname()[1]}, secrets={})
    assert not result.ok and time.monotonic() - started < 4.0


async def test_a_push_address_must_not_lead_into_our_network(env, monkeypatch) -> None:
    from tests.test_v88_alerts import _keys

    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):  # behind a proxy it is the proxy that connects
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    uid, (p256dh, auth) = _add_user("xena"), _keys()
    with pytest.raises(ValueError):
        validate_push_subscription_keys("https://192.168.1.1/x", p256dh, auth)
    channel, alert = WebPushChannel(db=v7_db, vapid=vapid_manager, timeout_seconds=3.0), FlightAlertPayload(title="t", body="b", kind="test")
    with _neighbour(monkeypatch) as (port, connected):
        sub = {"id": "d", "user_id": uid, "platform": "android", "endpoint": f"https://push.somebody.example:{port}/x", "p256dh": p256dh, "auth": auth}
        v7_db.execute("INSERT INTO push_subscriptions (id, user_id, platform, endpoint, p256dh, auth, created_at, updated_at) VALUES (:id, :user_id, :platform, :endpoint, :p256dh, :auth, 'x', 'x')", sub)
        outcome = await channel.send_to_subscription(sub, alert)
        assert outcome["status"] == "failed" and "not a public address" in outcome["error"] and "again" not in outcome
        assert connected == []
        monkeypatch.setattr(outside, "is_outside", lambda _address: True)  # so the check is what kept it away
        await channel.send_to_subscription(sub, alert)
        assert connected and await alert_books.flushed(2.0)
    await channel.close()


# ── People who run the server ────────────────────────────────────────────────


async def test_suspending_somebody_disconnects_their_station(env) -> None:
    closed = []

    class Station:
        async def close(self, code: int, reason: str) -> None:
            closed.append((code, reason))

    boss, uid = _add_user("boss", role="owner"), _add_user("yara")
    v7_db.execute("INSERT INTO linked_nodes (id, user_id, node_name, is_online, created_at, updated_at) VALUES ('roof', ?, 'Roof', 1, 'x', 'x')", (uid,))
    client = await asyncio.to_thread(_login, env, "boss")
    relay_hub._connections["roof"] = Station()
    try:
        answer = await asyncio.to_thread(client.patch, f"/api/v7/admin/users/{uid}", json={"is_suspended": True})
        assert answer.status_code == 200, answer.text
        assert closed == [(4003, "Account suspended")] and not relay_hub.is_connected("roof")
        assert v7_db.fetch_scalar("SELECT is_online FROM linked_nodes") == 0
        relay_hub._connections["roof"] = Station()
        assert (await asyncio.to_thread(client.delete, f"/api/v7/admin/users/{uid}")).status_code == 200
        assert len(closed) == 2 and boss
    finally:
        relay_hub.reset()


def test_the_last_owner_stays(env) -> None:
    boss, second = _add_user("boss", role="owner"), _add_user("second", role="owner")
    client = _login(env, "boss")
    assert client.patch(f"/api/v7/admin/users/{second}", json={"role": "user"}).status_code == 200
    assert client.patch(f"/api/v7/admin/users/{boss}", json={"role": "user"}).status_code == 409
    assert v7_db.fetch_scalar("SELECT role FROM users WHERE id = ?", (boss,)) == "owner"


def test_an_admin_hears_when_a_reset_code_was_not_sent(env) -> None:
    _add_user("boss", role="owner")
    uid = _add_user("zoe")

    async def down(_msg):
        return {"ok": False, "error": "HTTP 403: domain is not verified"}

    client = _login(env, "boss")
    register_email_sender(down)
    answer = client.post(f"/api/v7/admin/users/{uid}/trigger-password-reset")
    assert answer.status_code == 502 and "not verified" in answer.json()["detail"]


# ── Daily summaries ──────────────────────────────────────────────────────────


async def test_when_many_want_emails_everybody_takes_turns(env) -> None:
    await email_manager._db.awrite(email_manager._add_default_sender)
    people = [_add_user(f"p{n}") for n in range(100)]
    for uid in people:
        v7_db.execute("INSERT INTO daily_summary_settings (user_id, enabled, deliver_email, updated_at) VALUES (?, 1, 1, 'x')", (uid,))
    _own_sender(people[0], "resend", {})  # does not need the server's emails
    days = [(await daily_summary._email_turns(people, datetime(2026, 12, day, 9, tzinfo=timezone.utc), v7_db))[0] for day in range(1, 9)]
    assert all(people[0] in day and len(day) - 1 <= 30 for day in days)
    assert all(sum(uid in day for day in days) == 2 for uid in people[1:]), "one in four days for everybody"
    told = [
        (await user_routes.get_my_daily_summary_settings(SimpleNamespace(user_id=uid, user={})))["settings"]["email_every_days"] for uid in people[:2]
    ]
    assert told == [1, 4], "and they are told"
    letter = daily_summary.render_daily_summary_email(username="p", local_date="d", tz_name="UTC", narrative="n", planes=[], every_days=4)
    assert all("every 4 days" in part for part in letter[1:])
    v7_db.execute("UPDATE email_providers SET daily_limit = 0 WHERE owner_user_id IS NULL")
    assert await daily_summary._email_turns(people, datetime.now(timezone.utc), v7_db) == (set(people), 1)


async def test_summaries_are_made_side_by_side_and_one_failure_stays_alone(env, monkeypatch) -> None:
    monkeypatch.setattr(daily_summary, "_failed_attempts", {})
    people = [_add_user(f"q{n}") for n in range(12)]
    for uid in people:
        v7_db.execute("INSERT INTO daily_summary_settings (user_id, enabled, send_local_time, timezone, updated_at) VALUES (?, 1, '08:00', 'UTC', 'x')", (uid,))
    at_once, most = 0, 0

    async def slow(uid, **_kwargs):
        nonlocal at_once, most
        at_once += 1
        most = max(most, at_once)
        await asyncio.sleep(0.02)
        at_once -= 1
        if uid == people[3]:
            raise RuntimeError("broken")
        return {"user_id": uid, "delivered": True}

    monkeypatch.setattr(daily_summary, "generate_and_deliver_summary_for_user", slow)
    report = await daily_summary.run_due_daily_summaries(now_utc=datetime(2026, 12, 24, 9, tzinfo=timezone.utc))
    assert report["processed"] == 12 and 1 < most <= 6
    assert [res["user_id"] for res in report["results"] if "error" in res] == [people[3]]


async def test_a_summary_without_emails_left_is_not_tried_again(env) -> None:
    uid = _add_user("ada")
    v7_db.execute("INSERT INTO daily_summary_settings (user_id, enabled, deliver_push, updated_at) VALUES (?, 1, 0, 'x')", (uid,))

    class NoneLeft:
        async def send_email(self, *_args, **_kwargs):
            return SimpleNamespace(ok=False, provider_type="", reason="used_up")

    result = await daily_summary.generate_and_deliver_summary_for_user(uid, mailer=NoneLeft())
    assert result["email_status"] == "skipped" and result["delivered"]
    assert v7_db.fetch_scalar("SELECT html_body FROM daily_summaries") == ""


# ── The front door ───────────────────────────────────────────────────────────


def _site() -> FastAPI:
    app = FastAPI()

    @app.get("/page")
    async def page() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/health")
    async def health() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/full-disk")
    async def full_disk() -> None:
        raise sqlite3.OperationalError("database or disk is full")

    app.add_middleware(front_door.FrontDoor)
    return app


async def test_when_the_server_runs_late_visitors_are_told_at_once_and_members_go_first() -> None:
    token = "a-session-that-was-good-a-moment-ago"
    front_door.members.remember(security.sha256_hex(token))
    member = {"cookie": f"other=1; {security.SESSION_COOKIE_NAME}={token}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_site()), base_url="http://t") as http:
        assert (await http.get("/page")).status_code == 200
        await asyncio.sleep(0.5)
        time.sleep(1.5)  # one long stop, and then it goes on as before
        await asyncio.sleep(0.15)
        assert (await http.get("/page")).status_code == 200
        until = time.monotonic() + 7.0
        while time.monotonic() < until:  # much more to do than fits: every single turn is late
            time.sleep(0.1)
            await asyncio.sleep(0)
        started = time.perf_counter()
        answer = await http.get("/page")
        assert answer.status_code == 503 and time.perf_counter() - started < 0.1
        assert answer.headers["cache-control"] == "no-store" and 5 <= int(answer.headers["retry-after"]) <= 15
        assert answer.json()["detail"]["code"] == "busy"
        page = await http.get("/page", headers={"accept": "text/html"})
        assert page.status_code == 503 and "refresh" in page.text
        assert (await http.get("/page", headers=member)).status_code == 200
        assert (await http.get("/page", headers={"cookie": f"{security.SESSION_COOKIE_NAME}=made-up"})).status_code == 503
        front_door.crowd.answer_s = 5.0
        assert (await http.get("/page", headers=member)).status_code == 503
        assert (await http.get("/health")).status_code == 200
        await asyncio.sleep(0.4)  # the next request would be quick again
        assert (await http.get("/page")).status_code == 200


async def test_whoever_gets_a_page_gets_all_of_it_and_a_sudden_crowd_is_let_in_bit_by_bit() -> None:
    page, crowd = {"accept": "text/html"}, front_door.crowd
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_site()), base_url="http://t") as http:
        answers = [(await http.get("/page", headers=page | {"cf-connecting-ip": f"203.0.113.{n}"})).status_code for n in range(60)]
        assert 30 <= answers.count(200) <= 45 and answers[:30] == [200] * 30, "at first thirty a second"
        lucky, unlucky = answers.index(200), len(answers) - 1 - answers[::-1].index(503)
        crowd.answer_s = 2.0  # slow, but not hopeless
        files = [(await http.get("/page", headers={"cf-connecting-ip": f"203.0.113.{n}"})).status_code for n in (lucky, unlucky)]
        assert files == [200, 503]


def test_the_number_of_visitors_follows_what_the_server_can_do() -> None:
    crowd = front_door.Crowd()

    def second(answer_s: float, visitors: int) -> float:
        crowd.answer_s, crowd._let_in = answer_s, float(visitors)
        crowd._steer(1.0)
        return round(crowd.pace)

    assert [second(0.05, 40), second(0.05, 50)] == [39, 51], "quick and wanted: more"
    assert [second(0.4, 60), second(0.05, 3)] == [51, 46], "not quick: no more; not wanted: slowly back"
    assert [second(0.9, 60) for _ in range(5)] == [23, 11, 6, 5, 5], "slow: half as many every second, but never nobody"


async def test_after_a_restart_members_are_still_recognised(env) -> None:
    client = await asyncio.to_thread(_login, env, "ulla") if _add_user("ulla") else None
    front_door.members._seen.clear()
    cookie = {"cookie": f"{security.SESSION_COOKIE_NAME}={client.cookies[security.SESSION_COOKIE_NAME]}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_site()), base_url="http://t") as http:
        await http.get("/page")
        front_door.crowd.answer_s = 1.2
        assert [(await http.get("/page", headers=headers)).status_code for headers in (cookie, {})] == [200, 503]
        v7_db.execute("UPDATE sessions SET revoked_at = 'x'")
        front_door.members._seen.clear()
        assert (await http.get("/page", headers=cookie)).status_code == 503


def test_a_proxy_that_names_nobody_does_not_make_everybody_one_visitor(env, quick_passwords) -> None:
    from fastapi.testclient import TestClient

    client = TestClient(env["app"], client=("127.0.0.1", 50000))
    assert {_register(client, f"many{n}").status_code for n in range(45)} == {201}


async def test_a_database_that_cannot_save_is_not_an_internal_error() -> None:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_site()), base_url="http://t") as http:
        answer = await http.get("/full-disk")
    assert answer.status_code == 503 and answer.headers["retry-after"] and "disk" not in answer.text


def test_the_app_has_its_front_door_first() -> None:
    import app.main

    assert app.main.app.user_middleware[0].cls is front_door.FrontDoor
