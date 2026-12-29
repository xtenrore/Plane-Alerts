"""9.2.0: a captcha that never locks out everybody, and open pages that hear about changes at once."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import time

import httpx
import pytest

from app.config import settings
from app.v7 import captcha as guard, live_pages as live
from app.v7.live_pages import LivePages, live_pages
from tests.test_v88_accounts import PASSWORD, _add_user, _client, _login, env  # noqa: F401


@pytest.fixture()
def turnstile(env, monkeypatch):  # noqa: F811
    said, asked = {"answer": {"success": True}}, []

    def answer(request):
        asked.append(dict(httpx.QueryParams(request.content.decode())))
        if isinstance(said["answer"], int):
            return httpx.Response(said["answer"])
        return httpx.Response(200, json=said["answer"])

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))

    async def get():
        return client

    monkeypatch.setattr(guard, "get_http_client", get)
    monkeypatch.setattr(settings, "turnstile_site_key", "site")
    monkeypatch.setattr(settings, "turnstile_secret_key", "secret-key")
    _add_user("ada")
    return _client(env), said, asked


def _sign_in(client, **headers):
    return client.post("/api/v7/auth/login", json={"identifier": "ada", "password": PASSWORD}, headers=headers)


def test_sign_in_needs_the_proof_and_the_server_checks_it(turnstile):
    client, said, asked = turnstile
    config = client.get("/api/v7/auth/config")
    assert config.json()["captcha_site_key"] == "site" and "secret-key" not in config.text
    refused = _sign_in(client)
    assert refused.status_code == 403 and refused.json()["detail"]["code"] == "captcha" and not asked
    assert _sign_in(client, **{"x-captcha": "good"}).status_code == 200
    assert asked[0]["secret"] == "secret-key" and asked[0]["response"] == "good" and asked[0]["remoteip"] == "203.0.113.10"
    said["answer"] = {"success": False, "error-codes": ["timeout-or-duplicate"]}
    assert "run out" in _sign_in(client, **{"x-captcha": "used"}).json()["detail"]["message"]
    for path, body in (("register", {"email": "b@example.org", "username": "bob", "password": PASSWORD}), ("forgot-password", {"email": "ada@example.org"})):
        assert client.post(f"/api/v7/auth/{path}", json=body).status_code == 403


@pytest.mark.parametrize("answer", [500, {"success": False, "error-codes": ["invalid-input-secret"]}, {"success": False, "error-codes": ["internal-error"]}, {}])
def test_trouble_at_the_service_or_a_wrong_setting_locks_nobody_out(turnstile, answer):
    client, said, _ = turnstile
    said["answer"] = answer
    assert _sign_in(client, **{"x-captcha": "x"}).status_code == 200


@pytest.mark.parametrize(("site", "secret"), [("", ""), ("site", ""), ("", "secret")])
def test_it_is_off_unless_both_keys_are_set(turnstile, monkeypatch, site, secret):
    client, _, asked = turnstile
    monkeypatch.setattr(settings, "turnstile_site_key", site)
    monkeypatch.setattr(settings, "turnstile_secret_key", secret)
    assert client.get("/api/v7/auth/config").json()["captcha_site_key"] is None and _sign_in(client).status_code == 200 and not asked


def _state(minutes=5.0, km=3.0, stage="confirmed", active=True, doubt=""):
    return {"prediction_at": datetime.now(timezone.utc), "time_to_cpa_s": minutes * 60, "projected_closest_km": km, "stage": stage, "active": active, "candidate_state": doubt}


async def test_a_page_hears_only_about_changes_that_matter():
    pages = LivePages()
    pages.note(1, "a", _state())
    assert not pages._shown, "nobody is looking"
    page = pages.open(1)

    def heard(state, icao="a", user=1):
        page.clear()
        pages.note(user, icao, state)
        return page.is_set()

    assert heard(_state()) and not heard(_state()) and not heard(_state(5.3, 3.2))
    assert heard(_state(6.0)) and heard(_state(6.0, 4.0)) and heard(_state(6.0, 4.0, "imminent")) and heard(_state(), "b")
    assert not heard(_state(), "a", user=2)
    assert heard(_state(doubt="Moving away")) and not heard(_state(doubt="Moving away")) and not heard(_state(active=False), "never-shown")
    old = _state()
    old["prediction_at"] -= timedelta(minutes=30)
    assert not heard(old, "c")
    pages.close(1, page)
    assert not pages._pages and not pages._shown


async def test_one_person_cannot_take_all_lines():
    pages = LivePages()
    mine = [pages.open(1) for _ in range(live.MOST_EACH + 1)]
    assert mine[-1] is None and pages.open(2) is not None and len(pages) == live.MOST_EACH + 1


async def test_the_line_says_look_waits_and_ends_with_the_sign_in(monkeypatch):
    monkeypatch.setattr(live, "QUIET_S", 0.05)
    monkeypatch.setattr(live, "BEAT_S", 0.05)
    signed_in = [True]

    async def who(_):
        return object() if signed_in[0] else None

    monkeypatch.setattr(live, "get_optional_auth", who)
    page = live_pages.open(7)
    lines = live._lines(None, 7, page)
    assert b"retry" in await anext(lines)
    assert await anext(lines) == b": still here\n\n"
    page.set(), page.set()
    began = time.perf_counter()
    assert b"event: look" in await anext(lines)
    page.set()
    assert b"event: look" in await anext(lines) and time.perf_counter() - began >= 0.05
    monkeypatch.setattr(live, "STILL_HIM_S", 0.0)
    signed_in[0] = False
    said = [line async for line in lines]
    assert said[-1] == b"event: over\ndata: 1\n\n" and len(live_pages) == 0


async def test_a_page_that_is_closed_leaves_nothing_behind():
    page = live_pages.open(8)
    lines = live._lines(None, 8, page)
    await anext(lines)
    task = asyncio.create_task(anext(lines))
    await asyncio.sleep(0.01)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert len(live_pages) == 0


def test_the_line_needs_a_sign_in(env):  # noqa: F811
    assert _client(env).get("/api/v7/me/live").status_code == 401


def test_the_second_check_goes_to_its_own_service_and_never_stands_alone(turnstile, monkeypatch):
    client, said, asked = turnstile
    assert client.get("/api/v7/auth/config").json()["captcha_second_site_key"] is None
    _sign_in(client, **{"x-captcha": "recaptcha:good"})
    assert asked[-1]["secret"] == "secret-key", "without its keys the prefix means nothing"
    monkeypatch.setattr(settings, "recaptcha_site_key", "second")
    monkeypatch.setattr(settings, "recaptcha_secret_key", "second-secret")
    config = client.get("/api/v7/auth/config")
    assert config.json()["captcha_second_site_key"] == "second" and "second-secret" not in config.text
    assert _sign_in(client, **{"x-captcha": "recaptcha:" + "g" * 3000}).status_code == 200
    assert asked[-1]["secret"] == "second-secret" and asked[-1]["response"] == "g" * 3000
    assert _sign_in(client, **{"x-captcha": "good"}).status_code == 200 and asked[-1]["secret"] == "secret-key"
    before = len(asked)
    assert _sign_in(client, **{"x-captcha": "recaptcha:"}).status_code == 403 and len(asked) == before
    said["answer"] = {"success": False, "error-codes": ["invalid-input-response"]}
    assert _sign_in(client, **{"x-captcha": "recaptcha:bad"}).status_code == 403
    monkeypatch.setattr(settings, "turnstile_secret_key", "")
    assert client.get("/api/v7/auth/config").json()["captcha_second_site_key"] is None
