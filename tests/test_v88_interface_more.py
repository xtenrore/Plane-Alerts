"""More about the website and the Telegram bot in 8.8.0: what the first proofs do not cover."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app import alert_profiles, database
from app.bot import next60 as next60_bot
from app.config import settings
from app.intelligence.next60_desk import NotNow
from app.intelligence.profiles import resolve_camera_profile, resolve_lens_profile
from app.v7 import live_bridge

from tests.test_v88_interface import KEYS, PHONE, _alert, _home, _set_up, _watched, chat, page, shown, web  # noqa: F401


# ── the bot ──────────────────────────────────────────────────────────────────


async def test_place_sent_while_the_profile_is_being_edited_is_kept(chat):
    await _set_up(chat, 41.0, 29.0)
    await chat.text("/preferences")
    await chat.tap("Aircraft")  # an edit is open, and it still holds the old place
    menu = chat.menu
    await chat.place(52.5, 13.4)
    await chat.text("/spotting approach=off")
    chat.menu = menu  # it is still there, a little further up in the chat
    await chat.tap("Done")
    await chat.tap("Save")
    watched = await _watched(chat)
    assert (watched["location"]["latitude"], watched["location"]["longitude"]) == pytest.approx((52.5, 13.4))
    assert watched["preferences"]["spotting"]["approach_alerts"] is False


async def test_what_an_old_version_stored_beside_the_profile_is_adopted_once(chat):
    await _set_up(chat, 41.0, 29.0)
    await database.locations_col().update_one({"user_id": 77}, {"$set": {"latitude": 52.5, "longitude": 13.4, "geohash": "u33d"}})
    await database.preferences_col().update_one({"user_id": 77}, {"$set": {"spotting": {"contrail_alerts": False}}})
    await alert_profiles.migrate_existing_users()
    profile = await alert_profiles.get_active_profile(77)
    assert profile["config"]["location"]["latitude"] == 52.5 and profile["config"]["location"]["radius_km"] == 20
    assert profile["config"]["preferences"]["spotting"] == {"contrail_alerts": False}
    await alert_profiles.migrate_existing_users()
    assert (await alert_profiles.get_active_profile(77))["updated_at"] == profile["updated_at"], "nothing was left to do"


async def test_profile_that_cannot_alert_yet_is_not_called_active(chat):
    await chat.tap("Cancel")
    await chat.text("/profiles")
    said = shown(await chat.tap("Default"))
    assert "Status: Active" not in said and "location" in said


async def test_clear_all_in_all_aircraft_mode_leaves_the_group_out(chat):
    await _set_up(chat)
    await chat.text("/preferences")
    await chat.tap("Aircraft")
    await chat.tap("Turboprops")
    await chat.tap("Clear All")
    assert not [b["text"] for b in chat.menu if b["text"].startswith("✓")]
    assert "except" in shown(await chat.tap("Back"))
    await chat.tap("Turboprops")
    await chat.tap("Select All")
    await chat.tap("Back")
    await chat.tap("Done")
    await chat.tap("Save")
    assert (await _watched(chat))["preferences"]["aircraft_filter"]["excluded_types"] == []


async def test_every_tap_on_a_rule_changes_something(chat):
    await _set_up(chat)
    await chat.text("/preferences")
    await chat.tap("Advanced")
    await chat.tap("Per Category")
    before = shown(await chat.tap(chat.menu[0]["text"]))
    for label in ("Airline Mode", "Airline Mode", "Airline Mode", "Enable / Disable", "Enable / Disable"):
        now = shown(await chat.tap(label))
        assert now != before, label
        before = now


async def test_next60_button_says_so_when_there_is_no_forecast_now(chat, monkeypatch):
    async def busy(*_):
        raise NotNow("The server is busy with alerts.", 20.0)

    monkeypatch.setattr(next60_bot, "build_next60_docs", busy)
    said = shown(await chat.press(f"{next60_bot.MORE_PREFIX}THY123"))
    assert "busy with alerts" in said and "Quiet" not in said


def test_models_are_told_apart():
    camera = {typed: resolve_camera_profile(typed)["model"] for typed in ("r7", "EOS R6 mark II", "Sony Alpha 7 IV", "α1", "nikon z 8")}
    assert list(camera.values()) == ["EOS R7", "EOS R6 Mark II", "α7 IV", "α1", "Z8"]
    for other in ("Canon", "Canon EOS R5 Mark II", "Sony A1 II", "Nikon Z6"):
        assert resolve_camera_profile(other)["confidence"] < 0.5, other
    assert resolve_lens_profile("RF100-500mm")["brand"] == "Canon"
    sigma = resolve_lens_profile("Sigma 200-600mm")
    assert "brand" not in sigma and (sigma["min_focal_mm"], sigma["max_focal_mm"]) == (200, 600)


# ── the website: server side ─────────────────────────────────────────────────


async def test_time_to_the_pass_counts_from_the_prediction(web, monkeypatch):
    user_id, now = _home(web), datetime.now(timezone.utc)

    class States:
        async def find_one(self, *_):
            return {"aircraft_icao24": "4bb0e6", "active": True, "time_to_cpa_s": 240.0, "prediction_at": now - timedelta(seconds=50), "projected_closest_km": 2.4}

    monkeypatch.setattr(database, "_db", {"approach_states": States()})
    monkeypatch.setattr(live_bridge, "v7_synthetic_user_id", lambda _u: -1)
    assert user_id
    plane = web.get("/api/v7/me/plane-info?icao_hex=4BB0E6").json()["plane"]
    assert 185 <= plane["eta_seconds"] <= 190


def test_search_engines_get_the_address_of_this_server(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.v7.frontend_routes import frontend_router

    site = FastAPI()
    site.include_router(frontend_router)
    client = TestClient(site, base_url="https://planes.example")
    monkeypatch.setattr(settings, "v7_public_base_url", "")
    assert "<loc>https://planes.example/</loc>" in client.get("/sitemap.xml").text
    assert "Sitemap: https://planes.example/sitemap.xml" in client.get("/robots.txt").text
    monkeypatch.setattr(settings, "v7_public_base_url", "https://other.example/")
    assert "<loc>https://other.example/developers</loc>" in client.get("/sitemap.xml").text
    assert "Disallow: /app\n" in client.get("/robots.txt").text


# ── the website: the page itself ─────────────────────────────────────────────


def test_outage_is_explained_and_asked_again_with_growing_pauses(tmp_path):
    result = page(tmp_path, r"""
let down = false; const on = (a) => () => (down ? [503, { detail: { code: "busy", message: "The server is busy with alerts. Try again in 9 s.", retry_after_s: 9 } }] : typeof a === "function" ? a() : [200, a]);
await b.open(DIST, "/app", serve({ "/api/v7/me/next60": on(healthy["/api/v7/me/next60"]), "/api/v7/me/passes": on({ items: [] }) }));
await b.until(() => seen().includes("Quiet sky"), "overview"); down = true; const from = b.calls.length;
await b.pass(600_000); const during = b.calls.slice(from).filter((c) => c[1].startsWith("/api/v7/me/next60")).length, said = seen();
down = false; await b.pass(90_000); say({ during, said, after: seen() });
""")
    assert "The server is busy with alerts. Trying again by itself." in result["said"]
    assert 8 <= result["during"] <= 18, f"{result['during']} requests in ten minutes"
    assert "busy" not in result["after"]


def test_page_opened_without_a_connection_finds_its_way_alone(tmp_path):
    result = page(tmp_path, r"""
let down = true; const flaky = (p) => () => { if (down) lost(); return [200, healthy[p]]; };
await b.open(DIST, "/app?tab=profiles", serve({ "/api/v7/auth/config": flaky("/api/v7/auth/config"), "/api/v7/auth/me": flaky("/api/v7/auth/me") }));
await b.pass(1000); const said = b.text(); down = false; await b.pass(60_000); await b.until(() => b.text().includes("Highest height"), "profiles");
say({ said, where: b.path() });
""")
    assert "cannot be reached" in result["said"] and result["where"] == "/app?tab=profiles"


def test_ended_sign_in_leads_to_the_sign_in_page_and_says_why(tmp_path):
    result = page(tmp_path, r"""
let ended = false; const own = (a) => () => (ended ? [401, { detail: "Not signed in." }] : typeof a === "function" ? a() : [200, a]);
await b.open(DIST, "/app", serve({ "/api/v7/me/next60": own(healthy["/api/v7/me/next60"]), "/api/v7/auth/config": () => [200, { ...healthy["/api/v7/auth/config"], authenticated: !ended }] }));
await b.until(() => seen().includes("Quiet sky"), "overview"); ended = true; const from = b.calls.length;
await b.pass(35_000); await b.until(() => b.path().startsWith("/auth"), "sign-in page"); say({ where: b.path(), said: toast(), asked: b.calls.length - from });
""")
    assert result["where"].startswith("/auth?next=") and "signed out" in result["said"]
    assert result["asked"] < 12


async def test_message_that_arrives_late_shows_the_time_that_is_left(web, tmp_path, monkeypatch):
    message = await _alert(web, monkeypatch, 240.0)
    assert "ETA 04:00" in message["body"]
    bodies = page(tmp_path, PHONE + r"""
for (const late of [100_000, 400_000]) { now = given.message.timestamp_ms + late; await fire("push", { data: { json: () => given.message } }); }
say(notes.map((n) => n.body));
""", message=message)
    assert "ETA 04:00" in bodies[0]
    assert "ETA 02:" in bodies[1] and "04:00" not in bodies[1]
    assert "Has passed" in bodies[2] and "ETA" not in bodies[2]


def test_half_sent_summary_names_what_failed(tmp_path):
    toast = page(tmp_path, r"""
const sum = { settings: { enabled: true, send_local_time: "08:00", timezone: "UTC", deliver_push: true, deliver_email: true, max_planes: 10, include_ai_narrative: false, last_sent_local_date: null } };
const rar = { rarity: { preset: "rare_and_first_time", min_rarity_score: 60, categories: [], always_rare_types: [], always_rare_prefixes: [], ignore_types: [], novelty_window_days: 30 }, available_categories: [] };
await b.open(DIST, "/app?tab=summary", serve({ "/api/v7/me/rarity": rar, "/api/v7/me/daily-summary": sum, "/api/v7/me/daily-summary/history": { items: [] }, "/api/v7/me/daily-summary/preview": { summary: { plane_count: 1, narrative: "x", local_date: "2026-12-25", push_status: "sent", email_status: "failed" } } }));
await b.until(() => b.find("Send it now"), "summary page"); await b.click(b.find("Send it now")); await b.until(() => toast(), "an answer"); say(toast());
""")
    assert "sent as a notification" in toast and "email did not go out" in toast


PUSH = r"""
const posted = [], removed = []; let current, made = 0;
const make = (endpoint) => ({ endpoint, options: { applicationServerKey: null }, toJSON: () => ({ endpoint, keys: given.keys }), unsubscribe: async () => { current = null; return true; } });
current = make("https://fcm.googleapis.com/fcm/send/old");
const reg = { pushManager: { getSubscription: async () => current, subscribe: async () => (current = make(`https://fcm.googleapis.com/fcm/send/new${++made}`)) }, update: async () => {}, addEventListener() {} };
const store = { "pa-push": given.own };
const answers = { "/api/v7/push/vapid-public-key": { public_key: "AQID" }, "/api/v7/push/subscriptions": { subscriptions: given.rows },
  "POST /api/v7/push/subscribe": (x) => { posted.push(x.endpoint); return [201, { subscription: { id: "s9" } }]; }, "DELETE /api/v7/push/subscriptions/s1": () => { removed.push("s1"); return [200, {}]; } };
const site = serve(answers); let first = true;
await b.open(DIST, "/app", async (...a) => { if (first) { first = false;
  globalThis.localStorage = { getItem: (k) => store[k] ?? null, setItem: (k, v) => { store[k] = v; }, removeItem() {} }; globalThis.PushManager = class {}; globalThis.Notification = { permission: "granted" };
  navigator.serviceWorker = { register: async () => reg, ready: Promise.resolve(reg), addEventListener() {}, removeEventListener() {}, getRegistration: async () => reg }; } return site(...a); });
await b.until(() => b.find("Refresh"), "overview"); await b.pass(3000); say({ posted, removed, own: store["pa-push"] });
"""


@pytest.mark.parametrize("own, rows, renewed", [
    ("s1", [{"id": "s1", "is_active": 1, "last_error": "HTTP 403: bad key"}], True),
    ("s1", [{"id": "s1", "is_active": 0, "last_error": "HTTP 410"}], True),
    ("s1", [{"id": "s1", "is_active": 1, "last_error": ""}], False),
    ("s1", [{"id": "s2", "is_active": 1, "last_error": "HTTP 403"}], False),  # this device was removed by hand
    (None, [], False),
])
def test_device_that_can_no_longer_receive_is_connected_again(tmp_path, own, rows, renewed):
    result = page(tmp_path, PUSH, own=own, rows=rows, keys=KEYS)
    assert bool(result["posted"]) is renewed, result
    if renewed:
        assert result["removed"] == ["s1"] and result["own"] == "s9"


def test_heights_are_read_the_way_people_write_them(tmp_path):
    saved = page(tmp_path, r"""
const saved = [];
await b.open(DIST, "/app?tab=profiles", serve({ "PATCH /api/v7/me/profiles/p1": (body) => { saved.push([body.min_alt_ft, body.max_alt_ft, body.latitude]); return [200, { profile: { ...home, ...body } }]; } }));
await b.until(() => b.text().includes("Highest height"), "profile form");
await b.type("Lowest height", "1.500"); await b.type("Highest height", "10 000"); await b.type("Latitude", "41,123"); await b.click(b.find("Save changes")); await b.pass(100); say(saved);
""")
    assert saved == [[1500, 10000, 41.123]]


def test_sources_of_the_data_are_named_with_links(tmp_path):
    links = page(tmp_path, r"""
await b.open(DIST, "/app", serve()); await b.until(() => document.querySelector(".sources"), "sources");
say(document.querySelectorAll("a").filter((a) => a.closest(".sources")).map((a) => a.getAttribute("href")));
""")
    assert {"https://adsb.fi", "https://adsb.lol", "https://open-meteo.com", "https://opensky-network.org"} <= set(links)


async def test_somebody_with_very_many_bot_profiles_can_still_open_the_list(chat):
    """Every copy made the list longer, until Telegram refused it and nobody got to their profiles any more."""
    from app.alert_profiles import create_profile, list_profiles

    await _set_up(chat)
    first = (await list_profiles(chat.uid))[0]
    for number in range(120):
        await create_profile(chat.uid, f"A rather long name for a place <{number}>", first["config"])
    for command in ("/profiles", "/profiles"):
        sent = [body for name, body in await chat.text(command) if name in ("sendMessage", "editMessageText")]
        assert sent and len(sent[-1]["text"]) <= 4096 and "more below" in sent[-1]["text"]
        assert len(chat.menu) <= 100 and chat.menu[0]["callback_data"].endswith(first["profile_id"]), "the one in use comes first"
    assert "the most a chat can hold" in shown(await chat.press(f"pf:d:{first['profile_id']}"))
    assert "the most a chat can hold" in shown(await chat.press("ux54:new"))
    assert len(await list_profiles(chat.uid)) == 121


async def test_a_bot_button_pressed_twice_is_not_called_a_failure(chat, monkeypatch):
    ordinary = chat.server.do_request

    async def as_telegram_does(url, method, request_data=None, **more):
        if url.endswith("/editMessageText"):
            return 400, b'{"ok":false,"error_code":400,"description":"Bad Request: message is not modified: it is the same"}'
        return await ordinary(url, method, request_data, **more)

    monkeypatch.setattr(chat.server, "do_request", as_telegram_does)
    assert "couldn't finish" not in shown(await chat.press("terms:cancel"))


async def test_a_whole_essay_is_not_taken_for_a_camera(chat):
    """It was saved, and from then on every answer with its name in it was too long for Telegram."""
    for command in ("/camera", "/lens"):
        await chat.text(command)
        assert "too long" in shown(await chat.text("Canon R7 " * 400))
        assert "too long" not in shown(await chat.text("Canon R7" if command == "/camera" else "RF 200-800mm"))


async def test_one_slow_forecast_does_not_keep_everybody_else_waiting(chat, monkeypatch):
    """The bot takes one message after the other, so whoever asked for a forecast held up the whole bot."""
    import asyncio

    from app.bot import next60
    from app.photography import telegram as photography

    await _set_up(chat)
    ready = asyncio.Event()

    async def slow(*_a, **_k):
        await ready.wait()
        raise RuntimeError("only the waiting matters here")

    monkeypatch.setattr(next60, "build_next60_docs", slow)
    monkeypatch.setattr(photography, "get_conditions_for_user", slow)
    for command in ("/next60", "/forecast", "/conditions"):
        await asyncio.wait_for(chat.text(command), 2.0)
    assert shown(await asyncio.wait_for(chat.text("/status"), 2.0)), "somebody else is answered in between"
    before = len(chat.server.calls)
    ready.set()
    await asyncio.sleep(0.2)
    assert "couldn't finish" in shown(chat.server.calls[before:]), "a failure is still told"
