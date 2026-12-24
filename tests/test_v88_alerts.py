"""Failing proofs for the alert loop and notification area. Each test asserts the correct behaviour."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import sqlite3
import time
from types import SimpleNamespace

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
import httpx
import pytest
from telegram.error import Forbidden

from app import storage_runtime_v48
from app.aircraft.filtering import compile_filter
from app.intelligence.route_history import RouteGateResult
from app.intelligence.trajectory import HistorySample
from app.local_database_v55 import SQLiteDatabase
from app.v7 import live_bridge
from app.v7.channels.base import FlightAlertPayload
from app.v7.channels.dispatcher import NotificationDispatcher
from app.v7.channels.telegram_legacy import LegacyTelegramChannel
from app.v7.channels.webpush import VapidKeyManager, WebPushChannel, b64url_encode
from app.v7.db import V7Database
from app.v7.security import SecretVault
from app.worker import monitor, notifications, optional_work, v35, v36
from app.worker.scale_v53 import partition_aircraft_by_user

LAT, LON = 51.5007, -0.1246


# ── helpers ──────────────────────────────────────────────────────────────────


def _keys() -> tuple[str, str]:
    public = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    return b64url_encode(public), b64url_encode(b"0123456789abcdef")


@pytest.fixture(autouse=True)
def _clean_bridge(monkeypatch):
    for store in (
        live_bridge._synthetic_to_v7,
        live_bridge._recorded_pass_keys,
        live_bridge._dispatched_push_keys,
        live_bridge._dispatched_icao_cooldown,
        live_bridge._suppressed_push_keys,
        v36._last_user_processed_mono,
    ):
        store.clear()
    monkeypatch.setattr(live_bridge, "cached_cloud_cover_pct", lambda lat, lon: 10.0)
    notifications.set_last_delivery_suppressed_reason(None)


def _web_user(tmp_path, monkeypatch, name: str = "spotter", *, telegram: bool = False):
    """One web account with one push device (or one linked Telegram chat) and one profile."""
    monkeypatch.setenv("V7_MASTER_KEY", "bughunt-master-key-0123456789abcdef")
    db = V7Database(tmp_path / f"{name}.db")
    db.initialize()
    now = datetime.now(timezone.utc).isoformat()
    p256dh, auth = _keys()
    with db.connection(write=True) as conn:
        conn.execute(
            "INSERT INTO users (id, email, username, password_hash, role, is_verified, created_at, updated_at) "
            "VALUES (?, ?, ?, 'hash', 'user', 1, ?, ?)",
            (name, f"{name}@example.com", name, now, now),
        )
        if telegram:
            conn.execute(
                "INSERT INTO legacy_telegram_links (user_id, telegram_user_id, enabled, linked_at, updated_at) "
                "VALUES (?, 4242, 1, ?, ?)",
                (name, now, now),
            )
        else:
            conn.execute(
                "INSERT INTO push_subscriptions (id, user_id, endpoint, p256dh, auth, is_active, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
                (f"sub-{name}", name, f"https://push.example/{name}", p256dh, auth, now, now),
            )
        conn.execute(
            "INSERT INTO user_profiles (id, user_id, name, is_active, latitude, longitude, radius_km, filter_json, "
            "rules_json, notifications_enabled, created_at, updated_at) "
            "VALUES (?, ?, 'Home', 1, ?, ?, 15.0, '{\"selected_categories\":[\"All Aircraft\"]}', '{}', 1, ?, ?)",
            (f"prof-{name}", name, LAT, LON, now, now),
        )
    users = live_bridge.load_active_v7_monitor_users(db=db)
    assert len(users) == 1
    return db, users[0]


def _push_channel(db: V7Database, handler) -> WebPushChannel:
    vault = SecretVault()
    return WebPushChannel(db=db, vapid=VapidKeyManager(db, vault), transport=httpx.MockTransport(handler))


def _plane(icao: str = "4ca8e1", **over):
    base = dict(
        has_position=True, icao24=icao, callsign="RYR12AB", aircraft_type="B738", display_type="B738",
        latitude=LAT + 0.05, longitude=LON, altitude=3000.0, ground_speed=250.0, heading=180.0, velocity=128.0,
        vertical_rate_mps=0.0, position_age_s=0.0, registration="EI-ABC", operator="Ryanair", source="adsb.lol",
    )
    base.update(over)
    return SimpleNamespace(**base)


def _prediction(**over):
    """A fresh aircraft that is inside the radius and about to pass overhead."""
    base = dict(
        stale=False, already_passed=False, state="Approaching", current_distance_km=5.5, projected_closest_km=1.0,
        time_to_cpa_s=20.0, confidence="High", confidence_score=0.9, enters_alert_radius=True, turn_rate_deg_s=0.0,
        distance_trend_km_s=-0.1, path=[],
    )
    base.update(over)
    return SimpleNamespace(**base)


class _States:
    def __init__(self, docs=()):
        self.docs = {(d["user_id"], d["aircraft_icao24"]): dict(d) for d in docs}

    async def find_one(self, query, *_a, **_k):
        doc = self.docs.get((query["user_id"], query["aircraft_icao24"]))
        return dict(doc) if doc else None

    async def update_one(self, query, update, upsert=False, **_k):
        key = (query.get("user_id"), query.get("aircraft_icao24"))
        if key == (None, None):
            key = next(k for k, d in self.docs.items() if d.get("_id") == query["_id"])
        doc = self.docs.setdefault(key, {"_id": f"s-{len(self.docs)}", "user_id": key[0], "aircraft_icao24": key[1]})
        doc.update(update.get("$set") or {})
        for field in update.get("$unset") or {}:
            doc.pop(field, None)


@pytest.fixture()
def matcher(monkeypatch):
    """The real per-user matcher with network, storage and prediction inputs replaced."""
    states = _States()

    class _Db:
        def __getitem__(self, name):
            assert name == "approach_states"
            return states

    async def _gate(ac, *_a, **_k):
        return RouteGateResult(False, ac.callsign, "clear")

    async def _nothing(*_a, **_k):
        return None

    async def _oracle(**_k):
        return SimpleNamespace(status="OFF", decision=None)

    monkeypatch.setattr(monitor, "get_db", lambda: _Db())
    monkeypatch.setattr(
        monitor, "_history",
        SimpleNamespace(
            get=lambda _icao: [
                HistorySample(
                    timestamp=time.time(), latitude=LAT + 0.05, longitude=LON, altitude_m=3000.0, speed_kts=250.0,
                    heading_deg=180.0, vertical_rate_mps=0.0, position_age_s=0.0,
                )
            ],
            prune=lambda: None,
        ),
    )
    monkeypatch.setattr(monitor, "predict_trajectory", lambda *_a, **_k: _prediction())
    monkeypatch.setattr(monitor, "live_flow", SimpleNamespace(refine=lambda pred, *_a, **_k: pred))
    monkeypatch.setattr(monitor.route_history_service, "evaluate", _gate)
    monkeypatch.setattr(monitor.route_oracle_client, "poll_or_start_evaluation", _oracle)
    monkeypatch.setattr(
        monitor, "evaluate_pass_terrain_visibility",
        lambda **_k: SimpleNamespace(status="clear", reason_code="TERRAIN_CLEAR"),
    )
    monkeypatch.setattr(monitor, "prepare_phase1_evaluation_context", lambda **_k: None)
    monkeypatch.setattr(monitor, "enqueue_snapshot", lambda **_k: None)
    monkeypatch.setattr(monitor, "enqueue_outcome", lambda **_k: None)
    monkeypatch.setattr(monitor, "_camera", _nothing)
    monkeypatch.setattr(monitor, "_environment", _nothing)
    return states


def _monitor_user(uid: int, lat: float = LAT, lon: float = LON) -> dict:
    return {
        "user_id": uid,
        "location": {"latitude": lat, "longitude": lon, "radius_km": 15.0},
        "preferences": {"selected_categories": ["All Aircraft"], "custom_aircraft": [], "disabled_types": []},
        "admin_control": {},
    }


def _cached_poll(aircraft) -> v35.PollResult:
    return v35.PollResult(list(aircraft), {}, False, True, 0, "adsb.fi", 1.0)


@pytest.fixture()
def cycle(monkeypatch):
    """The real scheduling cycle with bookkeeping writes disabled."""

    async def _nothing(*_a, **_k):
        return None

    async def _same(users):
        return users

    monkeypatch.setattr(v36, "_attach_admin_controls", _same)
    monkeypatch.setattr(v36, "_record_v36_metrics", _nothing)
    monkeypatch.setattr(monitor, "_record_worker_heartbeat", _nothing)

    def _set_users(users):
        async def _users():
            return users

        monkeypatch.setattr(monitor, "_get_active_users", _users)

    return _set_users


# ── delivery ─────────────────────────────────────────────────────────────────


async def test_alerts_1_short_network_outage_does_not_switch_push_off_for_good(tmp_path, monkeypatch):
    db, user = _web_user(tmp_path, monkeypatch)
    online = False

    def push_service(request):
        if not online:
            raise httpx.ConnectError("Temporary failure in name resolution", request=request)
        return httpx.Response(201)

    monkeypatch.setattr(live_bridge, "notification_dispatcher", NotificationDispatcher([_push_channel(db, push_service)]))

    # The worker retries an undelivered alert with each new position (every 5 to 10 s), and every other
    # aircraft nearby adds its own tries, so an outage of under a minute is enough for five.
    for _ in range(5):
        assert await live_bridge.dispatch_v7_approach_notification(
            user["user_id"], _plane(), _prediction(), "camera_ready", "n-1", db=db
        ) is None
    online = True

    row = db.fetch_one("SELECT is_active, last_error FROM push_subscriptions")
    assert "network:ConnectError" in row["last_error"]
    assert row["is_active"] == 1, "our own outage must not unsubscribe a healthy device"
    assert live_bridge.load_active_v7_monitor_users(db=db), "the user must still be monitored after the outage"


async def test_alerts_2_busy_database_after_delivery_does_not_repeat_the_push(tmp_path, monkeypatch):
    db, user = _web_user(tmp_path, monkeypatch)
    pushes = []

    def push_service(request):
        pushes.append(request)
        return httpx.Response(201)

    channel = _push_channel(db, push_service)

    async def _busy(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "aexecute", _busy)  # only the bookkeeping after the push uses it
    monkeypatch.setattr(live_bridge, "notification_dispatcher", NotificationDispatcher([channel]))

    for _ in range(3):  # three worker cycles
        await live_bridge.dispatch_v7_approach_notification(
            user["user_id"], _plane(), _prediction(), "camera_ready", "n-1", db=db
        )
    assert len(pushes) == 1, f"the same alert was pushed {len(pushes)} times"


async def test_alerts_3_same_aircraft_next_day_is_not_a_silent_replacement(tmp_path, monkeypatch):
    db, user = _web_user(tmp_path, monkeypatch)
    sent = []

    class _Channel:
        name = "webpush"

        async def send_to_user(self, _uid, payload, *, target_subscription_id=None):
            sent.append(payload.to_webpush_json())
            return SimpleNamespace(channel="webpush", delivered=1, failed=0, expired=0, to_dict=dict)

    monkeypatch.setattr(live_bridge, "notification_dispatcher", NotificationDispatcher([_Channel()]))
    clock = {"now": 1000.0}
    monkeypatch.setattr(live_bridge, "time", SimpleNamespace(monotonic=lambda: clock["now"]))

    for pass_id in ("pass-today", "pass-tomorrow"):
        await live_bridge.dispatch_v7_approach_notification(
            user["user_id"], _plane(), _prediction(), "camera_ready", pass_id, db=db
        )
        clock["now"] += 86400.0

    assert len(sent) == 2
    # Notifications API: a new notification with the tag of one still in the tray replaces it
    # without sound or vibration unless renotify is set.
    assert sent[0]["tag"] != sent[1]["tag"] or sent[1]["renotify"] is True


async def test_alerts_4_two_aircraft_do_not_share_one_push_topic(tmp_path, monkeypatch):
    db, _user = _web_user(tmp_path, monkeypatch)
    topics = []

    def push_service(request):
        topics.append(request.headers["Topic"])
        return httpx.Response(201)

    channel = _push_channel(db, push_service)
    for icao in ("4CA8E1", "4CA8E2"):
        await channel.send_to_user("spotter", FlightAlertPayload(title=icao, body="", tag=f"plane-pass-{icao}"))
    # RFC 8030: a waiting message is replaced by a later one with the same topic.
    assert len(set(topics)) == 2, f"both aircraft were sent with topic {topics[0]}"


async def test_alerts_5_telegram_chat_that_blocked_the_bot_is_not_retried_every_cycle(tmp_path, monkeypatch):
    db, user = _web_user(tmp_path, monkeypatch, telegram=True)
    attempts = []

    async def blocked(chat_id, _text):
        attempts.append(chat_id)
        raise Forbidden("Forbidden: bot was blocked by the user")

    monkeypatch.setattr(
        live_bridge, "notification_dispatcher", NotificationDispatcher([LegacyTelegramChannel(db=db, sender=blocked)])
    )
    for _ in range(10):  # ten worker cycles
        await live_bridge.dispatch_v7_approach_notification(
            user["user_id"], _plane(), _prediction(), "camera_ready", "n-1", db=db
        )
    assert len(attempts) == 1, f"a blocked chat was contacted {len(attempts)} times for one aircraft"


async def test_alerts_6_removed_web_user_is_never_sent_to_telegram(monkeypatch):
    calls = []

    class _Bot:
        async def send_message(self, **kwargs):
            calls.append(kwargs["chat_id"])
            return SimpleNamespace(message_id=1)

    monkeypatch.setattr(notifications, "_get_bot", lambda: _Bot())
    monkeypatch.setattr(notifications, "enqueue_notification_event", lambda *_a, **_k: True)
    # The profile was switched off while the cycle that still holds this user was running.
    uid = live_bridge.v7_synthetic_user_id("gone")
    await notifications.send_or_update_approach(uid, _plane(), _prediction(), "camera_ready", "n-1")
    assert calls == [], "a web user's internal number was used as a Telegram chat id"


# ── one user or area against all others ──────────────────────────────────────


async def test_alerts_7_error_for_one_user_does_not_stop_the_rest_of_the_area(matcher, monkeypatch):
    first, second = _monitor_user(1), _monitor_user(2)

    def terrain(**kwargs):
        if kwargs["observer_elevation_m"] == 1.0:
            raise NameError("name 'time' is not defined")  # what production logged on 15-21 December
        return SimpleNamespace(status="clear", reason_code="TERRAIN_CLEAR")

    first["location"]["elevation_m"] = 1.0
    sent = []

    async def send(uid, *_a, **_k):
        sent.append(uid)
        return 77

    async def poll(*_a, **_k):
        return _cached_poll([_plane()])

    monkeypatch.setattr(monitor, "evaluate_pass_terrain_visibility", terrain)
    monkeypatch.setattr(monitor, "send_or_update_approach", send)
    monkeypatch.setattr(v35._shared_poller, "poll", poll, raising=False)
    region = v35.SharedPollRegion("area", [first, second], LAT, LON, 100)
    try:
        await v35._process_shared_region(region, cycle_number=0, stagger=False)
    except NameError:
        pass  # v36 logs this as v4_shared_region_failed and goes on to the next area
    assert sent == [2]


async def test_alerts_8_slow_delivery_to_one_user_does_not_hold_up_the_others(matcher, cycle, monkeypatch):
    cycle([_monitor_user(1), _monitor_user(2)])
    release = asyncio.Event()
    reached_second = asyncio.Event()

    async def send(uid, *_a, **_k):
        if uid == 1:
            await release.wait()  # a push server or Telegram that does not answer
        else:
            reached_second.set()
        return 77

    async def poll(*_a, **_k):
        return _cached_poll([_plane()])

    monkeypatch.setattr(monitor, "send_or_update_approach", send)
    monkeypatch.setattr(v35._shared_poller, "poll", poll, raising=False)
    task = asyncio.create_task(v36._monitor_cycle_v36())
    try:
        await asyncio.wait_for(reached_second.wait(), 1.0)
        served = True
    except asyncio.TimeoutError:
        served = False
    release.set()
    await task
    assert reached_second.is_set()
    assert served, "user 2 only got the alert after the delivery to user 1 had ended"


async def test_alerts_9_slow_area_does_not_hold_up_the_other_areas(matcher, cycle, monkeypatch):
    cycle([_monitor_user(1), _monitor_user(2, lat=-33.9, lon=151.2)])
    release = asyncio.Event()
    polled: list[int] = []
    other_done = asyncio.Event()

    async def poll(region, **_k):
        uid = region.users[0]["user_id"]
        polled.append(uid)
        if len(polled) == 1:
            await release.wait()  # this area's flight-data source does not answer
        else:
            other_done.set()
        return _cached_poll([])

    monkeypatch.setattr(v35._shared_poller, "poll", poll, raising=False)
    task = asyncio.create_task(v36._monitor_cycle_v36())
    try:
        await asyncio.wait_for(other_done.wait(), 1.0)
        served = True
    except asyncio.TimeoutError:
        served = False
    release.set()
    await task
    assert sorted(polled) == [1, 2]
    assert served, "the second area was not even polled until the first one had finished"


# ── late or missing alerts ───────────────────────────────────────────────────


async def test_alerts_10_hot_area_is_refreshed_every_cycle_despite_jitter(monkeypatch):
    clock = {"now": 5000.0}
    monkeypatch.setattr(v35, "time", SimpleNamespace(monotonic=lambda: clock["now"], time=lambda: clock["now"]))
    poller = v35.SharedRegionPoller()

    async def query(_region, name):
        return [_plane()], {name: [_plane()]}

    monkeypatch.setattr(poller, "_query_one", query)
    monkeypatch.setattr(monitor, "_provider_manager", SimpleNamespace(opensky=SimpleNamespace(can_request_now=lambda: False)))
    region = v35.SharedPollRegion("area", [_monitor_user(1)], LAT, LON, 100)
    fresh = []
    for cycle_number in range(6):
        # Cycles start every 5 s; the poll itself starts a few milliseconds earlier or later in each.
        clock["now"] = 5000.0 + 5.0 * cycle_number + (0.02 if cycle_number % 2 == 0 else 0.01)
        fresh.append((await poller.poll(region, cycle_number=cycle_number, stagger_new_regions=False)).fresh)
    assert fresh == [True] * 6, f"positions were only refreshed in cycles {[i for i, f in enumerate(fresh) if f]}"


async def test_alerts_11_aircraft_that_comes_back_after_a_cancelled_alert_is_announced(tmp_path, matcher, monkeypatch):
    db, user = _web_user(tmp_path, monkeypatch)
    uid = user["user_id"]
    pushes = []

    class _Channel:
        name = "webpush"

        async def send_to_user(self, _uid, payload, *, target_subscription_id=None):
            pushes.append(payload.title)
            return SimpleNamespace(channel="webpush", delivered=1, failed=0, expired=0, to_dict=dict)

    monkeypatch.setattr(live_bridge, "notification_dispatcher", NotificationDispatcher([_Channel()]))
    real_dispatch = live_bridge.dispatch_v7_approach_notification

    async def dispatch(*args, **kwargs):
        return await real_dispatch(*args, **{**kwargs, "db": db})

    monkeypatch.setattr(live_bridge, "dispatch_v7_approach_notification", dispatch)
    monkeypatch.setattr(notifications, "enqueue_notification_event", lambda *_a, **_k: True)
    # 25 minutes ago the user was told the aircraft had turned away. Now it is 5.5 km away, inside the radius.
    matcher.docs[(uid, "4ca8e1")] = {
        "_id": "old", "user_id": uid, "aircraft_icao24": "4ca8e1", "notification_id": "first", "message_id": 555,
        "active": False, "stage": "cancelled", "route_callsign": "RYR12AB", "projected_closest_km": 40.0,
        "last_observation_at": time.time() - 1500, "updated_at": datetime.now(timezone.utc) - timedelta(minutes=25),
    }
    await monitor._match_user_aircraft(user, [_plane()], {})
    assert matcher.docs[(uid, "4ca8e1")]["active"] is True, "the worker believes the user was alerted"
    assert len(pushes) == 1, "nothing was sent for an aircraft inside the radius"


def test_alerts_12_users_just_east_of_the_date_line_get_aircraft_from_the_west():
    # Taveuni, Fiji: the date line runs through the island. The aircraft is 7.5 km away.
    user = _monitor_user(1, lat=-16.8, lon=-179.98)
    found, _stats = partition_aircraft_by_user([user], [_plane(latitude=-16.8, longitude=179.95)])
    assert len(found[1]) == 1


def test_alerts_13_larger_radius_for_one_category_is_used_for_matching():
    user = _monitor_user(1)
    user["preferences"] = {
        "aircraft_filter": {"mode": "all"},
        "filter_rules": {"profile": {}, "categories": {}, "aircraft": {"C17": {"radius_km": 150.0}}},
    }
    aircraft = _plane(aircraft_type="C17", callsign="RCH123", latitude=LAT + 1.26, longitude=LON)  # 140 km away
    decision = compile_filter(user["preferences"]).evaluate(aircraft, 15.0)
    assert decision.matched and decision.radius_km == 150.0
    found, _stats = partition_aircraft_by_user([user], [aircraft])
    assert len(found[1]) == 1, "the aircraft is inside the radius the user set but never reaches the matcher"


async def test_alerts_14_camera_settings_do_not_vanish_while_they_are_refreshed(monkeypatch):
    clock = {"now": 100.0}
    monkeypatch.setattr(optional_work, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
    monkeypatch.setattr(monitor, "enrichment", optional_work.OptionalCache())
    monkeypatch.setattr(monitor, "recommend_camera", lambda **_k: SimpleNamespace(low_light_advisory=""))

    class _Profiles:
        async def find_one(self, _query):
            return {"camera": {"name": "R7"}, "lens": None}

    monkeypatch.setattr(monitor, "get_db", lambda: {"camera_profiles": _Profiles()})
    user = _monitor_user(1)
    shown = []
    for _ in range(12):  # one minute of live updates of one alert
        shown.append(
            await monitor._camera(1, _plane(), _prediction(), user, monitor._spotting_settings({}), None) is not None
        )
        await asyncio.sleep(0.005)  # the refresh itself finishes long before the next cycle
        clock["now"] += 5.0
    assert all(shown[1:]), f"camera settings shown per update: {shown}"


# ── state ────────────────────────────────────────────────────────────────────


def _state(uid: int, icao: str, **over) -> dict:
    return {"user_id": uid, "aircraft_icao24": icao, "updated_at": datetime.now(timezone.utc), **over}


def test_alerts_15_aircraft_lost_from_coverage_do_not_fill_the_state_memory():
    runtime = storage_runtime_v48.StorageRuntimeV48()
    long_ago = datetime.now(timezone.utc) - timedelta(days=3)
    # Alerts whose aircraft dropped out of coverage before a pass or cancellation could be seen.
    for number in range(storage_runtime_v48._APPROACH_CACHE_MAX):
        key = (number % 100 + 1, f"{number:06x}")
        runtime._approach[key] = _state(*key, active=True, message_id=1, updated_at=long_ago, expires_at=long_ago)
    # A new aircraft gets its first of three confirmations.
    runtime.apply_approach_update(
        7, {}, {"user_id": 7, "aircraft_icao24": "4ca8e1"},
        {"$set": _state(7, "4ca8e1", active=False, stage="camera_ready", initial_confirmation_count=1,
                        expires_at=datetime.now(timezone.utc) + timedelta(hours=2))},
        upsert=True,
    )
    kept = runtime.approach_states(7, {"4ca8e1"})
    assert kept.get("4ca8e1", {}).get("initial_confirmation_count") == 1, "the confirmation count restarts every cycle"


async def test_alerts_16_restart_does_not_forget_an_alert_that_was_just_sent(tmp_path, monkeypatch):
    database = SQLiteDatabase(tmp_path / "state.db")
    monkeypatch.setattr(storage_runtime_v48.StorageRuntimeV48, "_db", staticmethod(lambda: database))
    monkeypatch.setattr(live_bridge, "load_active_v7_monitor_users", lambda *_a, **_k: [])
    before = storage_runtime_v48.StorageRuntimeV48()
    await before.warm()
    before.start()
    await asyncio.sleep(0.05)
    before.apply_approach_update(
        7, {}, {"user_id": 7, "aircraft_icao24": "4ca8e1"},
        {"$set": _state(7, "4ca8e1", active=True, message_id=555, stage="camera_ready", notification_id="n-1",
                        expires_at=datetime.now(timezone.utc) + timedelta(hours=2))},
        upsert=True,
    )
    await before.close()  # an ordinary restart
    after = storage_runtime_v48.StorageRuntimeV48()
    await after.warm()
    remembered = after.approach_states(7, {"4ca8e1"})
    await database.close()
    assert remembered.get("4ca8e1", {}).get("message_id") == 555, "the same aircraft is announced again after the restart"
