"""From the decision of the round to the phone: queue, retries, push services, Telegram, crash and full database."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import sqlite3
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from telegram.error import BadRequest, Forbidden, RetryAfter, TimedOut

from app.v7 import live_bridge
from app.v7.alert_books import alert_books
from app.v7.channels import reach, webpush
from app.v7.channels.base import FlightAlertPayload
from app.v7.channels.dispatcher import NotificationDispatcher
from app.v7.db import MIGRATIONS_DIR, _split_sql_statements
from app.worker import alert_delivery as delivery_module
from app.worker import monitor, notifications
from app.worker.alert_delivery import AlertDelivery, Attempt, Message
from test_v88_alerts import _clean_bridge, _keys, _plane, _prediction, _push_channel, _web_user, matcher  # noqa: F401


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    """Pauses between tries that a test can wait for, and an empty line to Telegram."""
    monkeypatch.setattr(delivery_module, "_PAUSES_S", (0.02,))
    monkeypatch.setattr(delivery_module, "_PAUSE_BUSY_S", 0.05)
    monkeypatch.setattr(reach, "_ASK_AGAIN_S", 0.05)
    monkeypatch.setattr(notifications, "_telegram_reach", reach.Reach())
    monkeypatch.setattr(notifications, "_TELEGRAM_CHAT_REST_S", 0.0)
    monkeypatch.setattr(notifications, "_next_telegram_turn", 0.0)
    monkeypatch.setattr(notifications, "enqueue_notification_event", lambda *_a, **_k: True)
    live_bridge._partly_served.clear()
    live_bridge._own_passes.clear()


async def _until(condition, limit_s: float = 3.0):
    async with asyncio.timeout(limit_s):
        while not condition():
            await asyncio.sleep(0.005)


class _Phone:
    """Collects what is sent and what the round hears back."""

    def __init__(self):
        self.sent, self.heard, self.answers = [], [], []

    def message(self, text: str, *, useful_s: float = 60.0, final: bool = False, hold: asyncio.Event | None = None) -> Message:
        async def send(message_id, _age_s):
            if hold is not None:
                await hold.wait()
            self.sent.append((text, message_id))
            answer = self.answers.pop(0) if self.answers else None
            return answer or Attempt(message_id=message_id or len(self.sent))

        async def settle(outcome, _message_id, _reason):
            self.heard.append((text, outcome))

        return Message(send=send, settle=settle, useful_s=useful_s, final=final)


# ── the queue ────────────────────────────────────────────────────────────────


async def test_newest_version_replaces_the_one_that_waits_and_order_is_kept():
    queue, phone, hold = AlertDelivery(), _Phone(), asyncio.Event()
    queue.submit(1, "a", phone.message("first", hold=hold))
    await asyncio.sleep(0)
    queue.submit(1, "a", phone.message("02:00"))
    queue.submit(1, "a", phone.message("01:55"))
    queue.submit(1, "a", phone.message("passed", final=True))
    assert phone.sent == []
    hold.set()
    await queue.idle()
    assert phone.sent == [("first", None), ("passed", 1)]
    assert phone.heard == [("first", "sent"), ("02:00", "replaced"), ("01:55", "replaced"), ("passed", "sent")]


async def test_users_do_not_wait_for_each_other():
    queue, stuck, others = AlertDelivery(), _Phone(), _Phone()
    never = asyncio.Event()
    queue.submit(1, "a", stuck.message("hangs", hold=never))
    for user in range(2, 402):
        queue.submit(user, "a", others.message("hello"))
    await _until(lambda: len(others.sent) == 400, 1.0)
    assert stuck.sent == []
    await queue.close(limit_s=0.05)


async def test_failed_alert_is_tried_until_the_plane_has_passed_and_not_longer():
    queue, phone = AlertDelivery(), _Phone()
    phone.answers = [Attempt(again=True)] * 1000
    queue.submit(1, "a", phone.message("alert", useful_s=0.3))
    await _until(lambda: ("alert", "missed") in phone.heard)
    tries = len(phone.sent)
    assert tries >= 3
    await asyncio.sleep(0.1)
    assert len(phone.sent) == tries, "nobody wants to hear about a plane that is gone"


async def test_ending_of_an_alert_that_never_arrived_is_not_sent():
    queue, phone = AlertDelivery(), _Phone()
    phone.answers = [Attempt(again=True, retry_after_s=30.0)]
    queue.submit(1, "a", phone.message("alert"))
    await _until(lambda: phone.heard)
    queue.submit(1, "a", phone.message("passed", final=True))
    await _until(lambda: ("passed", "missed") in phone.heard, 1.0)
    assert phone.sent == [("alert", None)]
    assert queue.snapshot()["waiting"] == 0


async def test_retry_after_is_respected_and_refusal_ends_it():
    queue, phone = AlertDelivery(), _Phone()
    phone.answers = [Attempt(again=True, retry_after_s=0.4), Attempt(again=False, reason="forbidden")]
    started = time.monotonic()
    queue.submit(1, "a", phone.message("alert"))
    await _until(lambda: len(phone.sent) == 2)
    assert time.monotonic() - started >= 0.4
    queue.submit(1, "a", phone.message("update"))
    await queue.idle()
    assert len(phone.sent) == 2
    assert phone.heard == [("alert", "failed"), ("alert", "refused"), ("update", "refused")]


async def test_every_running_alert_gets_its_updates_when_the_chat_is_slow():
    queue, phone = AlertDelivery(), _Phone()
    phone.answers = [Attempt(message_id=n + 1, rest_s=0.01) for n in range(1000)]
    for _round in range(6):
        for alert in range(8):  # more alerts than fit between two rounds
            queue.submit(1, f"alert-{alert}", phone.message(f"{alert}"))
        await asyncio.sleep(0.045)
    served = {alert: sum(1 for text, _id in phone.sent if text == str(alert)) for alert in range(8)}
    assert min(served.values()) >= 2, served
    await queue.close(limit_s=0.05)


async def test_stop_finishes_what_is_under_way_and_drops_later_tries():
    queue, phone, hold = AlertDelivery(), _Phone(), asyncio.Event()
    phone.answers = [Attempt(again=True, retry_after_s=60.0)]
    queue.submit(1, "a", phone.message("waits for its next try"))
    await _until(lambda: phone.heard)
    queue.submit(2, "b", phone.message("under way", hold=hold))
    await asyncio.sleep(0)
    asyncio.get_running_loop().call_later(0.1, hold.set)
    started = time.monotonic()
    await queue.close(limit_s=5.0)
    assert time.monotonic() - started < 1.0
    assert ("under way", "sent") in phone.heard


# ── round, queue and push service together ───────────────────────────────────


@pytest.fixture()
def web(tmp_path, matcher, monkeypatch):  # noqa: F811
    """One web user, the real matcher, the real delivery and a push service that the test controls."""
    db, user = _web_user(tmp_path, monkeypatch)
    service = SimpleNamespace(answer=lambda request: httpx.Response(201), requests=[])

    def handle(request):
        service.requests.append(request)
        return service.answer(request)

    monkeypatch.setattr(live_bridge, "notification_dispatcher", NotificationDispatcher([_push_channel(db, handle)]))
    for name in ("dispatch_v7_approach_notification", "finish_v7_pass"):
        real = getattr(live_bridge, name)
        monkeypatch.setattr(live_bridge, name, lambda *a, _real=real, **k: _real(*a, **{**k, "db": db}))
    monkeypatch.setattr(monitor, "alert_delivery", AlertDelivery())

    async def one_round(plane=None, **prediction):
        monkeypatch.setattr(monitor, "predict_trajectory", lambda *_a, **_k: _prediction(**prediction))
        await monitor._match_user_aircraft(user, [plane or _plane()], {})

    def state():
        return matcher.docs[(user["user_id"], "4ca8e1")]

    return SimpleNamespace(db=db, user=user, service=service, round=one_round, state=state, states=matcher)


async def test_push_service_down_alert_arrives_once_when_it_is_back(web):
    down = [httpx.ConnectError("down"), httpx.Response(503), httpx.Response(429, headers={"Retry-After": "0"})]

    def answer(_request):
        trouble = down.pop(0) if down else httpx.Response(201)
        if isinstance(trouble, Exception):
            raise trouble
        return trouble

    web.service.answer = answer
    await web.round()
    assert web.state()["active"] is True and web.state()["delivery"] == "waiting" and not web.state()["message_id"]
    await web.round()  # the next round does not wait for the first message either
    await _until(lambda: web.state()["delivery"] == "sent")
    await web.round()
    await monitor.alert_delivery.idle()
    assert len(web.service.requests) == 4, "three failures and one success"
    assert web.state()["message_id"]
    device = web.db.fetch_one("SELECT is_active, fail_count FROM push_subscriptions")
    assert device == {"is_active": 1, "fail_count": 0}


async def test_waiting_alert_survives_a_plane_that_is_later_than_thought(web):
    web.service.answer = lambda _request: httpx.Response(503)
    await web.round(current_distance_km=12.0, time_to_cpa_s=290.0)
    await _until(lambda: web.service.requests)
    await web.round(current_distance_km=12.0, time_to_cpa_s=360.0)  # too early for an alert now, but it was decided
    web.service.answer = lambda _request: httpx.Response(201)
    await _until(lambda: web.state()["delivery"] == "sent")


async def test_alert_taken_back_before_it_arrived_can_be_given_again(web, monkeypatch):
    web.service.answer = lambda _request: httpx.Response(503)
    far = _plane(latitude=51.5007 + 0.2)  # 22 km away; the radius is 15
    seen = SimpleNamespace(speed_kts=250.0, on_ground=False, timestamp=time.time() - 200.0, latitude=far.latitude, longitude=far.longitude, altitude_m=3000.0)
    monkeypatch.setattr(monitor, "_history", SimpleNamespace(get=lambda _icao: [seen]))

    async def reports(count, **prediction):
        for _ in range(count):
            seen.timestamp += 10.0
            await web.round(far, current_distance_km=22.0, **prediction)

    coming, away = dict(projected_closest_km=4.0, time_to_cpa_s=100.0), dict(
        enters_alert_radius=False, projected_closest_km=60.0, distance_trend_km_s=0.2, state="Turning away")
    await reports(3, **coming)
    first = web.state()["notification_id"]
    await reports(4, **away)
    assert web.state()["active"] is False
    web.service.answer = lambda _request: httpx.Response(201)
    await reports(3, **coming)
    await _until(lambda: web.state()["delivery"] == "sent")
    assert web.state()["notification_id"] != first


async def test_only_the_device_that_missed_the_alert_is_tried_again(web):
    now, (p256dh, auth) = datetime.now(timezone.utc).isoformat(), _keys()
    web.db.execute(
        "INSERT INTO push_subscriptions (id, user_id, endpoint, p256dh, auth, is_active, created_at, updated_at) "
        "VALUES ('tablet', 'spotter', 'https://push.example/tablet', ?, ?, 1, ?, ?)", (p256dh, auth, now, now),
    )
    tablet_down = [1, 1]
    web.service.answer = lambda request: httpx.Response(500 if request.url.path == "/tablet" and tablet_down and tablet_down.pop() else 201)
    await web.round()
    await _until(lambda: len(web.service.requests) == 4)
    await monitor.alert_delivery.idle()
    paths = [request.url.path for request in web.service.requests]
    assert paths.count("/spotter") == 1 and paths.count("/tablet") == 3


def _forget_everything(web) -> None:
    """What a killed server does not know any more. The accounts database is still there."""
    for store in (live_bridge._recorded_pass_keys, live_bridge._dispatched_push_keys, live_bridge._dispatched_icao_cooldown,
                  live_bridge._suppressed_push_keys, live_bridge._partly_served, live_bridge._own_passes, web.states.docs):
        store.clear()
    monitor.alert_delivery = AlertDelivery()


async def test_crash_after_the_push_does_not_ring_again(web, monkeypatch):
    monkeypatch.setattr(monitor, "alert_delivery", monitor.alert_delivery)
    await web.round()
    await _until(lambda: web.state()["delivery"] == "sent")
    assert await alert_books.flushed(2.0)
    _forget_everything(web)  # killed before the alert state was saved
    await web.round()
    await _until(lambda: web.state()["delivery"] == "sent")
    assert len(web.service.requests) == 1
    assert web.db.fetch_scalar("SELECT COUNT(*) FROM spotted_passes") == 1


async def test_crash_during_the_push_sends_a_silent_replacement(web, monkeypatch):
    monkeypatch.setattr(monitor, "alert_delivery", monitor.alert_delivery)
    real = webpush.encrypt_webpush_payload
    tags = []
    monkeypatch.setattr(webpush, "encrypt_webpush_payload", lambda text, **k: tags.append(__import__("json").loads(text)["tag"]) or real(text, **k))
    await web.round()
    await _until(lambda: web.state()["delivery"] == "sent")
    assert await alert_books.flushed(2.0)
    web.db.execute("UPDATE spotted_passes SET notified_at = NULL")  # killed before the answer came
    _forget_everything(web)
    await web.round()
    await _until(lambda: web.state()["delivery"] == "sent")
    assert len(tags) == 2 and tags[0] == tags[1], "with another tag the phone would ring twice for one aircraft"


async def test_list_of_passes_shows_what_really_happened(web):
    await web.round(current_distance_km=12.0, projected_closest_km=4.0, time_to_cpa_s=100.0)
    await _until(lambda: web.state()["delivery"] == "sent")
    assert await alert_books.flushed(2.0)
    expected = web.db.fetch_one("SELECT spotted_at_utc, cpa_km FROM spotted_passes")
    ahead = datetime.fromisoformat(expected["spotted_at_utc"]) - datetime.now(timezone.utc)
    assert timedelta(seconds=90) < ahead <= timedelta(seconds=100), "it has not passed yet"

    web.state().update(observed_closest_km=1.2, last_observation_at=0.0)
    await web.round(state="Passed", already_passed=True, distance_trend_km_s=0.1)
    assert web.state()["stage"] == "passed" and web.state()["active"] is False
    assert await alert_books.flushed(2.0)
    passed = web.db.fetch_one("SELECT spotted_at_utc, cpa_km FROM spotted_passes")
    assert passed["cpa_km"] == pytest.approx(1.2)
    assert abs(datetime.fromisoformat(passed["spotted_at_utc"]) - datetime.now(timezone.utc)) < timedelta(seconds=5)


async def test_aircraft_that_turned_away_leaves_the_list_of_passes(web, monkeypatch):
    far = _plane(latitude=51.5007 + 0.2)  # 22 km away; the radius is 15
    seen = SimpleNamespace(speed_kts=250.0, on_ground=False, timestamp=time.time() - 60.0, latitude=far.latitude, longitude=far.longitude, altitude_m=3000.0)
    monkeypatch.setattr(monitor, "_history", SimpleNamespace(get=lambda _icao: [seen]))

    async def three_reports(**prediction):
        for _ in range(3):
            seen.timestamp += 10.0
            await web.round(far, current_distance_km=22.0, **prediction)

    await three_reports(projected_closest_km=4.0, time_to_cpa_s=100.0)
    await _until(lambda: web.state()["delivery"] == "sent")
    await three_reports(enters_alert_radius=False, projected_closest_km=60.0, distance_trend_km_s=0.2, state="Turning away")
    assert web.state()["stage"] == "cancelled"
    assert await alert_books.flushed(2.0)
    assert web.db.fetch_scalar("SELECT COUNT(*) FROM spotted_passes") == 0
    assert len(web.service.requests) == 1


async def test_pass_stays_in_the_list_when_the_aircraft_comes_back_and_turns_away(web):
    uid, observed = web.user["user_id"], _prediction()
    await live_bridge.dispatch_v7_approach_notification(uid, _plane(), observed, "camera_ready", "first")
    live_bridge.finish_v7_pass(uid, "first", came=True, closest_km=0.8)
    await live_bridge.dispatch_v7_approach_notification(uid, _plane(), observed, "camera_ready", "second")
    live_bridge.finish_v7_pass(uid, "second", came=False)
    assert await alert_books.flushed(2.0)
    assert [row["cpa_km"] for row in web.db.fetch_all("SELECT cpa_km FROM spotted_passes")] == [0.8]
    assert len(web.service.requests) == 1


async def test_second_pass_of_an_aircraft_is_a_second_entry_with_a_second_alert(web, monkeypatch):
    clock = SimpleNamespace(now=time.monotonic() + 86_400.0)  # the server has been running for a day
    monkeypatch.setattr(live_bridge, "time", SimpleNamespace(monotonic=lambda: clock.now))
    await web.round(current_distance_km=12.0, time_to_cpa_s=280.0)
    await _until(lambda: web.state()["delivery"] == "sent")
    assert await alert_books.flushed(2.0)
    web.states.docs.clear()
    clock.now += 660.0  # eleven minutes after the first alert, six after the pass
    await web.round()
    await _until(lambda: web.state()["delivery"] == "sent")
    assert await alert_books.flushed(2.0)
    assert len(web.service.requests) == 2
    assert web.db.fetch_scalar("SELECT COUNT(*) FROM spotted_passes") == 2


async def test_running_alert_ends_even_when_clouds_or_filters_no_longer_fit(web, monkeypatch):
    await web.round()
    await _until(lambda: web.state()["delivery"] == "sent")
    live_bridge._synthetic_to_v7[web.user["user_id"]]["poor_conditions_mode"] = "suppress"
    monkeypatch.setattr(live_bridge, "cached_cloud_cover_pct", lambda lat, lon: 100.0)
    web.state().update(observed_closest_km=1.0, last_observation_at=0.0)
    web.user["preferences"]["max_alt_ft"] = web.user["preferences"]["min_elevation_deg"] = None
    monkeypatch.setattr(monitor, "_watch_for", lambda _user, _known=monitor._watch_for(web.user): _known)
    web.user["preferences"] |= {"max_alt_ft": 5000, "min_elevation_deg": 80}  # it climbed out of the user's range
    await web.round(_plane(altitude=6000.0), state="Passed", already_passed=True, distance_trend_km_s=0.1, projected_closest_km=9.0)
    assert web.state()["stage"] == "passed" and web.state()["active"] is False


async def test_one_odd_aircraft_does_not_hide_the_others(web):
    odd = _plane("4ca8ff", latitude=None)
    await monitor._match_user_aircraft(web.user, [odd, _plane()], {})
    await _until(lambda: web.state()["delivery"] == "sent")


async def test_alert_link_keeps_the_moment_of_the_pass(web):
    payloads = []

    class _Channel:
        name = "webpush"

        async def send_to_user(self, _uid, payload, *, target_subscription_id=None):
            payloads.append(payload)
            return SimpleNamespace(channel="webpush", delivered=1, failed=0, expired=0, to_dict=dict)

    live_bridge.notification_dispatcher = NotificationDispatcher([_Channel()])
    await web.round(time_to_cpa_s=240.0, current_distance_km=12.0)
    await _until(lambda: payloads)
    at = int(parse_qs(urlsplit(payloads[0].url).query)["at"][0])
    assert at == pytest.approx(time.time() + 240, abs=3) and payloads[0].extra["passes_at"] == at
    assert payloads[0].ttl_seconds == 250, "a phone that is back after two minutes still gets it"


async def test_other_alerts_are_remembered_when_thousands_are_sent(web):
    store = live_bridge._Recent()
    store.put(("somebody", "4CA8E1"))
    for n in range(20_000):
        store.put((str(n), "AAAAAA"))
    assert store.fresh(("somebody", "4CA8E1")), "a busy server forgot who was alerted a second ago"


# ── nothing here stops the event loop ────────────────────────────────────────


async def test_slow_database_does_not_stop_the_event_loop(web, monkeypatch):
    real, threads = live_bridge.prepare_spotted_pass, []

    def slow(*a, **k):
        threads.append(threading.current_thread())
        time.sleep(0.4)
        return real(*a, **k)

    monkeypatch.setattr(live_bridge, "prepare_spotted_pass", slow)
    longest, last = 0.0, time.monotonic()
    await web.round()
    while web.state()["delivery"] != "sent":
        await asyncio.sleep(0.005)
        longest, last = max(longest, time.monotonic() - last), time.monotonic()
    assert threads and threading.main_thread() not in threads
    assert longest < 0.2, f"everything stood still for {longest:.2f} s"


async def test_ground_height_is_saved_without_waiting_for_a_locked_database(web):
    uid = web.user["user_id"]
    place = web.user["location"]
    other_program = sqlite3.connect(web.db.path, isolation_level=None)
    other_program.execute("BEGIN IMMEDIATE")
    started = time.monotonic()
    assert live_bridge.persist_v7_observer_elevation(uid, place["latitude"] + 0.5, place["longitude"], 35.0, db=web.db) is False
    assert live_bridge.persist_v7_observer_elevation(uid, place["latitude"], place["longitude"], 35.0, db=web.db) is True
    assert time.monotonic() - started < 0.05
    other_program.execute("ROLLBACK")
    other_program.close()
    assert await alert_books.flushed(8.0)
    assert live_bridge.load_active_v7_monitor_users(db=web.db)[0]["location"]["elevation_m"] == 35.0


async def test_one_bad_entry_does_not_hold_up_the_books(web):
    def bad(conn):
        conn.execute("INSERT INTO push_subscriptions (id) VALUES ('x')")

    alert_books.add(web.db, bad)
    alert_books.add(web.db, lambda conn: conn.execute("UPDATE users SET display_name = 'saved'"))
    assert await alert_books.flushed(2.0)
    assert web.db.fetch_scalar("SELECT display_name FROM users") == "saved"


async def test_pass_is_in_the_list_although_the_database_did_not_answer_at_the_alert(web, monkeypatch):
    real, trouble = live_bridge.read, [sqlite3.OperationalError("database is locked")]

    async def read(db, query):
        if trouble:
            raise trouble.pop()
        return await real(db, query)

    monkeypatch.setattr(live_bridge, "read", read)
    await web.round()
    await _until(lambda: web.state()["delivery"] == "sent")
    assert await alert_books.flushed(2.0)
    assert web.db.fetch_scalar("SELECT COUNT(*) FROM spotted_passes") == 1


async def test_highest_angle_in_the_list_counts_from_the_users_ground(web):
    live_bridge._synthetic_to_v7[web.user["user_id"]]["elevation_m"] = 2230.0
    await live_bridge.dispatch_v7_approach_notification(
        web.user["user_id"], _plane(altitude=3230.0), _prediction(projected_closest_km=1.0), "camera_ready", "n-1")
    assert await alert_books.flushed(2.0)
    assert web.db.fetch_scalar("SELECT max_elevation_deg FROM spotted_passes") == pytest.approx(45.0)


def test_profiles_are_only_worked_out_again_when_they_change(tmp_path, monkeypatch):
    db, before = _web_user(tmp_path, monkeypatch)
    assert live_bridge.load_active_v7_monitor_users(db=db)[0] is before
    db.execute("UPDATE user_profiles SET radius_km = 25.0")
    after = live_bridge.load_active_v7_monitor_users(db=db)[0]
    assert after["location"]["radius_km"] == 25.0 and after is not before


# ── devices ──────────────────────────────────────────────────────────────────


def test_time_of_the_closest_approach_is_found_between_two_reports():
    reports = [SimpleNamespace(timestamp=1000.0 + 40.0 * n, latitude=51.6 - 0.1 * n, longitude=0.02) for n in range(3)]  # 40 s apart
    at = monitor._closest_seen_at(reports, 51.53, 0.0, monitor.closest_seen_km(reports, 51.53, 0.0, since=1.0, default=99.0))
    assert at.timestamp() == pytest.approx(1028.0, abs=1.0)
    assert monitor._closest_seen_at(reports, 51.53, 0.0, 0.2) is None, "it was closer before, and nobody knows when"


def test_devices_switched_off_by_network_trouble_are_switched_on_again_once(tmp_path, monkeypatch):
    db, _user = _web_user(tmp_path, monkeypatch)
    now = datetime.now(timezone.utc).isoformat()
    rows = {
        "outage": (0, 5, "network:ConnectError:Temporary failure in name resolution"), "overload": (0, 7, "HTTP 503: busy"),
        "gone": (0, 5, "HTTP 410 subscription gone"), "missing": (0, 6, "HTTP 404 subscription gone"), "by hand": (0, 0, ""),
    }
    for name, (active, fails, error) in rows.items():
        db.execute(
            "INSERT INTO push_subscriptions (id, user_id, endpoint, p256dh, auth, is_active, fail_count, last_error, created_at, updated_at) "
            "VALUES (?, 'spotter', ?, 'p', 'a', ?, ?, ?, ?, ?)", (name, f"https://push.example/x/{name}", active, fails, error, now, now),
        )
    statements = _split_sql_statements((MIGRATIONS_DIR / "007_alert_delivery.sql").read_text())
    with db.connection(write=True) as conn:
        for statement in statements:
            if statement.lstrip().upper().startswith("UPDATE"):
                conn.execute(statement)
    active = {row["id"] for row in db.fetch_all("SELECT id FROM push_subscriptions WHERE is_active = 1")}
    assert active == {"sub-spotter", "outage", "overload"}
    assert 7 in {row["version"] for row in db.applied_migrations()}, "recorded, so it runs once"


async def test_one_push_service_that_hangs_does_not_hold_up_another(tmp_path, monkeypatch):
    db, _user = _web_user(tmp_path, monkeypatch)
    monkeypatch.setattr(webpush, "_LANE_WIDTH", 2)

    async def service(request):
        if "googleapis" in request.url.host:
            await asyncio.sleep(30)
        return httpx.Response(201)

    channel = _push_channel(db, service)
    (p256dh, auth), stuck = _keys(), []

    def device(host):
        return {"id": host, "user_id": "spotter", "endpoint": f"https://{host}/x", "p256dh": p256dh, "auth": auth}

    alert = FlightAlertPayload(title="A", body="")
    for _ in range(6):
        stuck.append(asyncio.create_task(channel.send_to_subscription(device("fcm.googleapis.com"), alert)))
    await asyncio.sleep(0.05)
    async with asyncio.timeout(1.0):
        assert (await channel.send_to_subscription(device("updates.push.services.mozilla.com"), alert))["status"] == "sent"
    for task in stuck:
        task.cancel()
    await asyncio.gather(*stuck, return_exceptions=True)


async def test_device_that_does_not_answer_does_not_hold_up_the_persons_other_device(tmp_path, monkeypatch):
    db, _user = _web_user(tmp_path, monkeypatch)
    now, (p256dh, auth), arrived = datetime.now(timezone.utc).isoformat(), _keys(), asyncio.Event()
    db.execute(
        "INSERT INTO push_subscriptions (id, user_id, endpoint, p256dh, auth, is_active, created_at, updated_at) "
        "VALUES ('old', 'spotter', 'https://hangs.example/old', ?, ?, 1, ?, '2099-01-01')", (p256dh, auth, now),
    )

    async def service(request):
        if request.url.host == "hangs.example":
            await asyncio.sleep(30)
        arrived.set()
        return httpx.Response(201)

    channel = _push_channel(db, service)
    sending = asyncio.create_task(channel.send_to_user("spotter", FlightAlertPayload(title="A", body="")))
    async with asyncio.timeout(1.0):
        await arrived.wait()
    sending.cancel()
    await asyncio.gather(sending, return_exceptions=True)


def test_push_log_does_not_grow_for_ever(tmp_path, monkeypatch):
    db, _user = _web_user(tmp_path, monkeypatch)
    for name, day in (("old", "2026-01-01T00:00:00+00:00"), ("new", datetime.now(timezone.utc).isoformat())):
        db.execute("INSERT INTO push_delivery_logs (id, user_id, status, created_at) VALUES (?, 'spotter', 'sent', ?)", (name, day))
    with db.connection(write=True) as conn:
        webpush._tidy_log(conn)
    assert [row["id"] for row in db.fetch_all("SELECT id FROM push_delivery_logs")] == ["new"]


async def test_outage_is_waited_out_with_few_tries_and_everybody_is_served_afterwards(tmp_path, monkeypatch):
    db, _user = _web_user(tmp_path, monkeypatch)
    (p256dh, auth), tries, online = _keys(), [], False

    async def service(request):
        tries.append(request.url.path)
        await asyncio.sleep(0.02)
        if not online:
            raise httpx.ConnectError("Temporary failure in name resolution", request=request)
        return httpx.Response(201)

    channel, queue, arrived = _push_channel(db, service), AlertDelivery(), set()
    alert = FlightAlertPayload(title="A", body="")

    def message(user):
        async def send(_message_id, _age_s):
            answer = await channel.send_to_subscription(
                {"id": f"s{user}", "user_id": "spotter", "endpoint": f"https://fcm.googleapis.com/{user}", "p256dh": p256dh, "auth": auth}, alert)
            return Attempt(message_id=1 if answer["status"] == "sent" else None, again=answer.get("again", False), busy=answer.get("busy", False))

        async def settle(outcome, _message_id, _reason):
            if outcome == "sent":
                arrived.add(user)

        return Message(send=send, settle=settle, useful_s=60.0)

    for user in range(200):
        queue.submit(user, "a", message(user))
    await asyncio.sleep(1.0)
    assert len(tries) < 100, f"{len(tries)} hopeless connections in a second"
    online = True
    await _until(lambda: len(arrived) == 200)
    await queue.close()


async def test_service_that_stopped_answering_is_asked_now_and_then_and_believed_at_once(monkeypatch):
    monkeypatch.setattr(reach, "_ASK_AGAIN_S", 0.05)
    service, tries = reach.Reach(), []

    async def one(answer_after_s: float | None) -> bool:
        try:
            with service.attempt():
                tries.append(1)
                await asyncio.sleep(answer_after_s or 0.3)
                if answer_after_s is None:
                    raise TimeoutError
        except (reach.Unreachable, TimeoutError):
            return False
        return True

    hanging = [asyncio.create_task(one(None)) for _ in range(5)]
    await asyncio.gather(*hanging)
    assert service.down
    more = [asyncio.create_task(one(None)) for _ in range(20)]
    await asyncio.sleep(0.01)
    assert len(tries) == 6, "one asks, nineteen wait"
    await asyncio.sleep(0.05)
    assert await one(0.001) and not service.down, "the next one does not wait for the one that hangs"
    await asyncio.gather(*more)
    assert not service.down, "the late failure is older than the answer"


async def test_accepted_push_counts_even_when_the_rest_of_the_answer_is_lost(tmp_path, monkeypatch):
    db, _user = _web_user(tmp_path, monkeypatch)

    class _Broken(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"o"
            raise httpx.ReadError("connection lost")

    channel = _push_channel(db, lambda _request: httpx.Response(201, stream=_Broken()))
    result = await channel.send_to_user("spotter", FlightAlertPayload(title="A", body=""))
    assert result.delivered == 1 and not result.again


# ── Telegram ─────────────────────────────────────────────────────────────────


class _Bot:
    def __init__(self, *answers):
        self.calls, self.answers = [], list(answers)

    async def _do(self, kind, kwargs):
        self.calls.append((kind, kwargs["chat_id"], kwargs.get("message_id"), time.monotonic()))
        answer = self.answers.pop(0) if self.answers else None
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(message_id=500 + len(self.calls))

    async def send_message(self, **kwargs):
        return await self._do("send", kwargs)

    async def edit_message_text(self, **kwargs):
        return await self._do("edit", kwargs)


@pytest.fixture()
def chat(matcher, monkeypatch):  # noqa: F811
    """One classic Telegram user with the real matcher and the real delivery."""
    monkeypatch.setattr(monitor, "alert_delivery", AlertDelivery())
    users = []

    class _Users:
        async def update_one(self, query, update):
            users.append((query["user_id"], update["$set"]))

    monkeypatch.setattr(notifications, "users_col", lambda: _Users())
    user = {
        "user_id": 7, "location": {"latitude": 51.5007, "longitude": -0.1246, "radius_km": 15.0}, "admin_control": {},
        "preferences": {"selected_categories": ["All Aircraft"], "custom_aircraft": [], "disabled_types": []},
    }

    def use(*answers):
        bot = _Bot(*answers)
        monkeypatch.setattr(notifications, "_get_bot", lambda: bot)
        return bot

    async def one_round(**prediction):
        monkeypatch.setattr(monitor, "predict_trajectory", lambda *_a, **_k: _prediction(**prediction))
        await monitor._match_user_aircraft(user, [_plane()], {})
        await monitor.alert_delivery.idle()

    return SimpleNamespace(use=use, round=one_round, state=lambda: matcher.docs[(7, "4ca8e1")], users=users)


async def test_telegram_alert_is_one_message_that_keeps_changing(chat):
    bot = chat.use()
    for _ in range(3):
        await chat.round()
    chat.state()["last_observation_at"] = 0.0
    await chat.round(state="Passed", already_passed=True, distance_trend_km_s=0.1, current_distance_km=7.0)
    assert [(kind, message) for kind, _chat, message, _at in bot.calls] == [("send", None), ("edit", 501), ("edit", 501), ("edit", 501)]
    assert chat.state()["stage"] == "passed" and chat.state()["message_id"] == 501


async def test_telegram_blocked_bot_is_left_alone(chat):
    bot = chat.use(*[Forbidden("Forbidden: bot was blocked by the user")] * 20)
    for _ in range(5):
        await chat.round()
    assert len(bot.calls) == 1
    assert chat.users == [(7, {"setup_complete": False})]
    assert chat.state()["delivery"] == "refused"


async def test_telegram_retry_after_is_respected(chat):
    bot = chat.use(RetryAfter(1))
    await chat.round()
    await chat.round()
    assert len(bot.calls) == 1, "the chat was asked to wait a second"
    await _until(lambda: len(bot.calls) == 2)
    assert bot.calls[1][3] - bot.calls[0][3] >= 1.0
    await _until(lambda: chat.state()["message_id"])


async def test_telegram_timeout_is_tried_again_by_itself(chat):
    bot = chat.use(TimedOut())
    await chat.round()
    await _until(lambda: chat.state()["delivery"] == "sent")
    assert [call[0] for call in bot.calls] == ["send", "send"]


async def test_telegram_message_the_person_deleted_does_not_come_back(chat):
    bot = chat.use(None, BadRequest("Message to edit not found"))
    for _ in range(4):
        await chat.round()
    assert [call[0] for call in bot.calls] == ["send", "edit"]


async def test_telegram_line_never_exceeds_what_the_bot_may_send():
    notifications._next_telegram_turn = 0.0
    starts = []

    async def one():
        if not await notifications._telegram_turn():
            starts.append(time.monotonic())

    await asyncio.gather(*(one() for _ in range(20)))
    starts.sort()
    assert len(starts) == 20 and starts[-1] - starts[0] >= 19 * notifications._TELEGRAM_GAP_S * 0.95
    notifications._next_telegram_turn = time.monotonic() + 3.0
    assert await notifications._telegram_turn(update=True) > 2.0, "a live update gives way when new alerts have filled the line"


async def test_real_bot_can_send_several_messages_at_once(monkeypatch):
    monkeypatch.setattr(notifications, "_bot_instance", None)
    monkeypatch.setattr(notifications.settings, "telegram_bot_token", "123456:TEST")
    pool = notifications._get_bot().request._client_kwargs["limits"]
    assert pool.max_connections == notifications._TELEGRAM_LANES > 1
