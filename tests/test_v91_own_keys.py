"""9.1.0: keys that people bring along are found in files, kept secret and only used for their owner."""
from __future__ import annotations

import json
import logging
import time

import httpx
import pytest

from app.v7 import daily_summary, own_keys as own
from app.v7.db import v7_db
from tests.test_v88_accounts import _add_user, _login, env  # noqa: F401

SECRET = "sk-SECRET-1234567890"


@pytest.mark.parametrize("text", [
    SECRET, f"  {SECRET}\n", f"ADSB_LOL_API_KEY={SECRET}", f"export ADSB_LOL_API_KEY='{SECRET}'\nOTHER_API_KEY=not-this-one-1", f"# my key\napi_key: {SECRET}",
    json.dumps({"service": {"apiKey": SECRET, "note": "x"}}), f"name,api_key\nhome,{SECRET}", f"api_key,{SECRET}", "\ufeff" + SECRET,
])
def test_a_key_is_found_in_any_usual_file(text):
    assert own.find_secret("adsb_lol", text) == {"key": SECRET}


@pytest.mark.parametrize("text", [
    json.dumps({"clientId": "me-api-client", "clientSecret": SECRET}), f"me-api-client:{SECRET}", f"OPENSKY_CLIENT_ID=me-api-client\nOPENSKY_CLIENT_SECRET={SECRET}",
])
def test_both_parts_of_an_opensky_key_are_found(text):
    assert own.find_secret("opensky", text) == {"client_id": "me-api-client", "client_secret": SECRET}


@pytest.mark.parametrize(("service", "text"), [
    ("adsb_lol", ""), ("adsb_lol", "two words"), ("adsb_lol", "{}"), ("adsb_lol", "short"), ("adsb_lol", '{"api_key": "aaaaaaaaaa", "x": {"api_key": "bbbbbbbbbb"}}'),
    ("adsb_lol", "schlüssel-äöü"), ("adsb_lol", "GROQ_API_KEY=gsk_1234567890"), ("opensky", SECRET), ("opensky", '{"clientId": "only-this-one"}'), ("adsb_lol", "[" * 5000),
])
def test_unclear_text_is_refused_with_words(service, text):
    with pytest.raises(ValueError, match=r"\w+ \w+"):
        own.find_secret(service, text)


@pytest.fixture()
def world(env, monkeypatch):  # noqa: F811
    """The services, as one pretended internet. `answers` decides what they say."""
    own._pictures.clear(), own._next_look.clear(), own._opensky_tokens.clear()
    asked: list[httpx.Request] = []
    said = {"status": 200}

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        if said["status"] != 200:
            return httpx.Response(said["status"], json={})
        if "chat/completions" in str(request.url):
            return httpx.Response(200, json={"choices": [{"message": {"content": "A quiet day with one very rare visitor."}}]})
        return httpx.Response(200, json={"now": time.time(), "ac": [
            {"hex": "abc123", "flight": "OWN1", "lat": 0.1, "lon": 0.1, "alt_baro": 10000, "gs": 300, "track": 90, "seen_pos": 1},
            {"hex": "abc124", "flight": "FAR1", "lat": 5.0, "lon": 5.0, "alt_baro": 10000, "seen_pos": 1}]})

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))

    async def get_client():
        return client

    monkeypatch.setattr(own, "get_http_client", get_client)
    people = {}
    for name in ("ada", "eve"):
        uid = _add_user(name)
        v7_db.execute("INSERT INTO user_profiles (id, user_id, name, is_active, latitude, longitude, created_at, updated_at) VALUES (?, ?, 'Home', 1, 0, 0, 'x', 'x')", (name, uid))
        people[name] = _login(env, name)
    return people, asked, said


def _save(client, service="adsb_lol", text=SECRET, **more):
    return client.post("/api/v7/me/own-keys", json={"service": service, "text": text, **more})


async def test_what_a_key_sees_goes_only_to_its_owner(world):
    from app.worker.lookout import Lookout  # noqa: F401
    from app.worker import monitor

    people, asked, _ = world
    before = len(monitor._history._samples) if hasattr(monitor._history, "_samples") else 0
    assert _save(people["ada"]).status_code == 200
    assert await own.look_round() == 1
    seen = people["ada"].get("/api/v7/me/own-sky").json()
    assert [row["callsign"] for row in seen["aircraft"]] == ["OWN1"] and seen["sources"][0]["name"] == "adsb.lol"
    assert people["eve"].get("/api/v7/me/own-sky").json() == {"sources": [], "aircraft": [], "count": 0}
    assert people["eve"].get("/api/v7/me/own-keys").json()["keys"] == []
    assert v7_db.fetch_scalar("SELECT COUNT(*) FROM spotted_passes") == 0
    assert (len(monitor._history._samples) if hasattr(monitor._history, "_samples") else 0) == before
    assert all(request.headers["x-api-key"] == SECRET and SECRET not in str(request.url) for request in asked)


async def test_a_key_is_never_shown_stored_openly_or_logged(world, caplog):
    people, _, said = world
    with caplog.at_level(logging.DEBUG, logger="app"):
        _save(people["ada"])
        said["status"] = 500
        await own.look_round()
    assert SECRET not in people["ada"].get("/api/v7/me/own-keys").text and SECRET not in caplog.text
    row = v7_db.fetch_one("SELECT * FROM own_keys")
    assert SECRET not in str(row) and row["shown"] == "…7890"
    eve = v7_db.fetch_scalar("SELECT id FROM users WHERE username = 'eve'")
    with pytest.raises(ValueError):
        own.secret_vault.decrypt_dict(row["secret_encrypted"], aad=own._aad(eve, "adsb_lol"))


async def test_the_interval_and_the_day_are_kept(world):
    people, _, _ = world
    assert _save(people["ada"], every_s=5).status_code == 422 and _save(people["ada"], a_day=9999).status_code == 422
    assert _save(people["ada"], every_s=100, a_day=2).status_code == 200
    counts = [await own.look_round(now=1e9 + second) for second in (0, 50, 99, 100, 200, 300)]
    assert counts == [1, 0, 0, 1, 0, 0]


async def test_a_refused_key_stops_and_an_empty_one_waits(world):
    people, asked, said = world
    said["status"] = 403
    assert _save(people["ada"]).status_code == 422 and not v7_db.fetch_all("SELECT * FROM own_keys")
    said["status"] = 200
    _save(people["ada"])
    said["status"] = 429
    await own.look_round()
    key = people["ada"].get("/api/v7/me/own-keys").json()["keys"][0]
    assert key["enabled"] and "used up" in key["last_error"]
    asked.clear()
    await own.look_round(now=time.monotonic() + 600)
    assert not asked, "an empty key is left alone for an hour"
    said["status"] = 401
    await own.look_round(now=time.monotonic() + 4000)
    key = people["ada"].get("/api/v7/me/own-keys").json()["keys"][0]
    assert not key["enabled"] and "does not accept" in key["last_error"]


async def test_a_deleted_or_switched_off_key_is_not_used(world):
    people, asked, _ = world
    _save(people["ada"])
    await own.look_round()
    assert people["eve"].delete("/api/v7/me/own-keys/adsb_lol").status_code == 404
    assert people["ada"].patch("/api/v7/me/own-keys/adsb_lol", json={"enabled": False}).status_code == 200
    asked.clear()
    assert people["ada"].get("/api/v7/me/own-sky").json()["count"] == 0 and await own.look_round() == 0
    assert people["ada"].patch("/api/v7/me/own-keys/adsb_lol", json={"enabled": True}).status_code == 200
    assert await own.look_round() == 1
    assert people["ada"].delete("/api/v7/me/own-keys/adsb_lol").status_code == 200
    assert people["ada"].get("/api/v7/me/own-sky").json()["count"] == 0 and await own.look_round() == 0


async def test_a_suspended_person_uses_nothing(world):
    people, _, _ = world
    _save(people["ada"])
    v7_db.execute("UPDATE users SET is_suspended = 1 WHERE username = 'ada'")
    assert await own.look_round() == 0


async def test_the_summary_is_written_with_the_own_key_first(world):
    people, asked, said = world
    assert _save(people["ada"], "groq").status_code == 200
    uid = v7_db.fetch_scalar("SELECT id FROM users WHERE username = 'ada'")
    plane = {"callsign": "X", "aircraft_type": "A388", "rarity_score": 90, "rarity_reasons": []}
    text, source = await daily_summary.generate_ai_summary_narrative(username="ada", local_date="2026-12-26", planes=[plane], user_id=uid)
    assert source == "own:groq" and "rare visitor" in text and asked[-1].headers["authorization"] == f"Bearer {SECRET}"
    said["status"] = 429
    text, source = await daily_summary.generate_ai_summary_narrative(username="ada", local_date="2026-12-26", planes=[plane], user_id=uid)
    assert source != "own:groq" and text


def test_nobody_can_send_a_huge_file(world):
    assert _save(world[0]["ada"], text="x" * (own.MOST_TEXT + 1)).status_code == 422
