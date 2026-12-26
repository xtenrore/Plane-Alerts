"""Saving, disk space and the Prediction Lab under trouble: slow or full disks, locked files, crashes, too much at once."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import gc
import gzip
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from app import local_database_v55 as local_db
from app import prediction_lab_audit as audit
from app import prediction_lab_files_v55 as files
from app import prediction_lab_recorder as lab_recorder
from app import storage_pressure, storage_space
from app import storage_protocol_v61 as protocol
from app import storage_runtime_v48 as storage
from app.local_database_v55 import SQLiteDatabase
from app.prediction_lab_triage_v61 import _iter_disk_events
from app.prediction_lab_v66 import PredictionLabStorageGovernor
from app.worker import diagnostics_runtime_v6 as diagnostics
from app.worker import notification_telemetry

GB = 1024**3


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _state(uid: int, icao: str, **extra) -> dict:
    now = _now()
    return {"user_id": uid, "aircraft_icao24": icao, "active": False, "stage": "candidate", "updated_at": now, "expires_at": now + timedelta(hours=2), **extra}


async def _states_db(path: Path) -> SQLiteDatabase:
    db = SQLiteDatabase(path)
    await db["approach_states"].create_index([("user_id", 1), ("aircraft_icao24", 1)], unique=True)
    await db["approach_states"].create_index("expires_at", expireAfterSeconds=0)
    return db


def _fill_up(db: SQLiteDatabase) -> None:
    """Let SQLite itself report "database or disk is full" from the next new page on."""
    db._connection.execute(f"PRAGMA max_page_count={db._connection.execute('PRAGMA page_count').fetchone()[0]}")


def _make_room(db: SQLiteDatabase) -> None:
    db._connection.execute("PRAGMA max_page_count=1073741823")


# ---- the document store ------------------------------------------------------------------------------


async def test_full_disk_stops_saving_but_not_reading_and_nothing_is_damaged(tmp_path):
    db = await _states_db(tmp_path / "a.db")
    states = db["approach_states"]
    await states.insert_one(_state(1, "aaaaaa", expires_at=_now() - timedelta(seconds=5)))  # expired: reading used to delete it
    await states.insert_one(_state(1, "bbbbbb"))
    _fill_up(db)
    with pytest.raises(sqlite3.OperationalError, match="full"):
        for number in range(200):
            await states.insert_one(_state(2, f"{number:06x}", note="x" * 500))
    assert await states.find_one({"user_id": 1, "aircraft_icao24": "bbbbbb"})
    assert await states.count_documents({"user_id": 1}) == 1
    _make_room(db)
    await states.insert_one(_state(3, "cccccc", note="x" * 5000))
    assert await db.integrity_check() == (True, "ok")
    assert await states.count_documents({"user_id": 3}) == 1
    await db.close()


async def test_reading_goes_on_while_another_program_holds_the_database(tmp_path):
    db = await _states_db(tmp_path / "a.db")
    await db["users"].insert_one({"user_id": 1})
    other = sqlite3.connect(tmp_path / "a.db", isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    save = asyncio.create_task(db["users"].insert_one({"user_id": 2}))
    await asyncio.sleep(0.05)
    started = time.monotonic()
    assert await db["users"].find_one({"user_id": 1})
    assert time.monotonic() - started < 1.0
    assert not save.done()
    other.execute("COMMIT")
    await save  # finished as soon as the other program let go
    assert await db["users"].count_documents({}) == 2
    other.close()
    await db.close()


async def test_an_expired_document_does_not_block_its_successor(tmp_path):
    db = await _states_db(tmp_path / "a.db")
    states = db["approach_states"]
    await states.insert_one(_state(1, "aaaaaa", expires_at=_now() - timedelta(minutes=1)))
    await states.insert_one(_state(1, "aaaaaa", stage="prepare"))  # same key, another _id
    assert (await states.find_one({"user_id": 1}))["stage"] == "prepare"
    with pytest.raises(ValueError, match="unique"):
        await states.insert_one(_state(1, "aaaaaa"))
    await db.close()


async def test_a_file_of_an_older_release_is_indexed_and_keeps_every_document(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE plane_documents (collection TEXT NOT NULL, doc_key TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY (collection, doc_key))")
    old.executemany("INSERT INTO plane_documents VALUES ('users', ?, ?)", [
        ("a", '{"_id":"a","user_id":1,"name":"Ada"}'),
        ("b", '{"_id":"b","user_id":2,"score":NaN}'),  # older releases stored "not a number"
        ("c", '{"_id":"c","user_id":3,'),  # cut off
    ])
    old.commit()
    old.close()

    db = SQLiteDatabase(path)
    for _ in range(2):  # every start does this again
        await db["users"].create_index("user_id", unique=True)
    assert (await db["users"].find_one({"user_id": 1}))["name"] == "Ada"
    assert (await db["users"].find_one({"user_id": 2}))["score"] is None
    assert await db["users"].count_documents({}) == 2
    set_aside = db._connection.execute("SELECT payload FROM plane_documents WHERE collection='users.unreadable'").fetchall()
    assert [row[0] for row in set_aside] == ['{"_id":"c","user_id":3,']
    with pytest.raises(ValueError):
        await db["users"].insert_one({"user_id": 2})
    await db.close()


async def test_the_work_for_one_user_does_not_grow_with_the_number_of_users(tmp_path, monkeypatch):
    db = SQLiteDatabase(tmp_path / "a.db")
    for name in ("locations", "preferences"):
        await db[name].create_index("user_id", unique=name == "preferences")
        rows = [(name, str(uid), local_db._dumps({"_id": str(uid), "user_id": uid, "radius_km": 10.0})) for uid in range(1500)]
        db._connection.executemany("INSERT INTO plane_documents VALUES(?,?,?)", rows)
    decoded = 0
    real = local_db._loads

    def counting(payload):
        nonlocal decoded
        decoded += 1
        return real(payload)

    monkeypatch.setattr(local_db, "_loads", counting)
    await db["preferences"].update_one({"user_id": 700}, {"$set": {"radius_km": 25.0}}, upsert=True)
    await db["locations"].replace_one({"user_id": 701}, {"user_id": 701, "radius_km": 30.0}, upsert=True)
    await db["locations"].delete_one({"user_id": 702})
    found = await db["locations"].find({"user_id": {"$in": [700, 701, 702, 9999]}}).to_list()
    assert sorted(row["user_id"] for row in found) == [700, 701]
    assert await db["preferences"].count_documents({}) == 1500
    assert decoded <= 6
    await db.close()


async def test_newest_documents_come_in_the_same_order_with_and_without_a_limit(tmp_path):
    db = SQLiteDatabase(tmp_path / "a.db")
    history = db["notification_history"]
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    for number in range(40):
        document = {"_id": f"n{number}", "distance_km": number * 7 % 40}
        if number % 5:
            document["notified_at"] = start + timedelta(microseconds=number * 250_000)
        await history.insert_one(document)
    for field in ("notified_at", "distance_km"):
        for direction in (-1, 1):
            everything = await history.find({}).sort(field, direction).to_list()
            some = await history.find({}).sort(field, direction).skip(9).limit(12).to_list()
            assert [row.get(field) for row in some] == [row.get(field) for row in everything[9:21]]
    await db.close()


async def test_a_batch_keeps_newer_documents_and_survives_one_that_cannot_be_stored(tmp_path):
    db = await _states_db(tmp_path / "a.db")
    states = db["approach_states"]
    later = _now() + timedelta(minutes=5)
    await states.insert_one({"_id": "kept", **_state(1, "aaaaaa", stage="newer", updated_at=later)})
    results = await states.replace_newer(
        [_state(1, "aaaaaa"), {"user_id": 1, "stage": "no aircraft"}, _state(1, "cccccc"), _state(1, "dddddd"), _state(1, "dddddd")],
        key=("user_id", "aircraft_icao24"), clock="updated_at",
    )
    assert results[0]["stage"] == "newer"
    assert isinstance(results[1], ValueError) and isinstance(results[4], ValueError)
    assert results[2] is None and results[3] is None
    await states.replace_newer([_state(1, "aaaaaa", stage="latest", updated_at=later + timedelta(seconds=1))], key=("user_id", "aircraft_icao24"), clock="updated_at")
    assert {(row["_id"] == "kept", row["aircraft_icao24"], row["stage"]) for row in await states.find({}).to_list()} == {
        (True, "aaaaaa", "latest"), (False, "cccccc", "candidate"), (False, "dddddd", "candidate"),
    }
    await db.close()


async def test_any_text_survives_a_batch_and_broken_text_only_costs_its_own_record(tmp_path):
    db = await _states_db(tmp_path / "a.db")
    states = db["approach_states"]
    note = 'Ørsta "Volda" \\ line\nbreak \u2028 İstanbul 東京 ✈️ 🛩'
    results = await states.replace_newer(
        [_state(1, "aaaaaa", note=note), _state(1, "bbbbbb", note="\ud800"), _state(1, "cccccc", note=note)], key=("user_id", "aircraft_icao24"), clock="updated_at",
    )
    assert [isinstance(result, ValueError) for result in results] == [False, True, False]
    assert [row["note"] for row in await states.find({"user_id": 1}).to_list()] == [note, note]
    assert (await states.find_one({"note": note}))["user_id"] == 1
    await db.close()


async def test_reading_during_the_first_start_after_an_update(tmp_path):
    """The indexes are made while others already read."""
    db = SQLiteDatabase(tmp_path / "a.db")
    db._connection.executemany("INSERT INTO plane_documents VALUES('users',?,?)", [(str(n), local_db._dumps({"_id": str(n), "user_id": n})) for n in range(300)])
    making = asyncio.gather(*(db["users"].create_index(field, unique=field == "user_id") for field in ("user_id", "username", "last_active")))
    while not making.done():
        assert (await db["users"].find_one({"user_id": 42}))["_id"] == "42"
    await making
    assert await db["users"].count_documents({"user_id": {"$in": list(range(290, 400))}}) == 10
    await db.close()


# ---- alert states ------------------------------------------------------------------------------------


async def test_alert_states_outlast_a_full_disk(tmp_path):
    db = await _states_db(tmp_path / "a.db")
    _fill_up(db)
    runtime = storage.StorageRuntimeV48()
    for number in range(60):
        runtime._cache_state(_state(1, f"{number:06x}", active=True, message_id=number, note="x" * 300), dirty=True)
    assert await runtime.flush_once(db) == 0
    assert runtime.snapshot()["flush_failures"] == 1
    assert len(runtime.approach_states(1, {f"{n:06x}" for n in range(60)})) == 60  # the round goes on with all of them
    _make_room(db)
    runtime._next_flush_attempt_mono = 0.0  # the short pause is over
    await runtime.flush_once(db)
    assert runtime.snapshot()["flush_failures"] == 0
    assert await db["approach_states"].count_documents({}) == 60
    await db.close()


async def test_unconfirmed_states_cost_one_save_a_minute_and_are_saved_at_shutdown(tmp_path, monkeypatch):
    db = await _states_db(tmp_path / "a.db")
    runtime = storage.StorageRuntimeV48()
    monkeypatch.setattr(runtime, "_db", lambda: db)
    for _round in range(5):
        runtime.apply_approach_update(1, {}, {"aircraft_icao24": "aaaaaa"}, {"$set": _state(1, "aaaaaa", initial_confirmation_count=1)}, upsert=True)
        assert await runtime.flush_once(db) == 0
    clock = time.monotonic
    monkeypatch.setattr(storage.time, "monotonic", lambda: clock() + 61.0)
    assert await runtime.flush_once(db) == 1
    runtime.apply_approach_update(1, {}, {"aircraft_icao24": "aaaaaa"}, {"$set": {"initial_confirmation_count": 2, "updated_at": _now()}})
    await runtime.close()
    assert (await db["approach_states"].find_one({"user_id": 1}))["initial_confirmation_count"] == 2
    await db.close()


async def test_a_state_that_cannot_be_stored_does_not_hold_up_the_others(tmp_path):
    db = await _states_db(tmp_path / "a.db")
    runtime = storage.StorageRuntimeV48()
    runtime._cache_state(_state(2**70, "aaaaaa", active=True), dirty=True)  # no database takes a number that big
    runtime._cache_state(_state(1, "bbbbbb", active=True), dirty=True)
    await runtime.flush_once(db)
    assert await db["approach_states"].count_documents({"user_id": 1}) == 1
    assert runtime.snapshot()["critical_write_queue_depth"] == 0
    await db.close()


async def test_a_clock_that_is_set_back_does_not_freeze_the_states(tmp_path):
    db = await _states_db(tmp_path / "a.db")
    runtime = storage.StorageRuntimeV48()
    ahead = _now() + timedelta(hours=3)
    runtime.apply_approach_update(1, {}, {"aircraft_icao24": "aaaaaa"}, {"$set": _state(1, "aaaaaa", active=True, updated_at=ahead)}, upsert=True)
    await runtime.flush_once(db)
    runtime.apply_approach_update(1, {}, {"aircraft_icao24": "aaaaaa"}, {"$set": {"message_id": 7, "updated_at": _now()}})
    await runtime.flush_once(db)
    assert runtime.approach_states(1, {"aaaaaa"})["aaaaaa"]["message_id"] == 7
    assert (await db["approach_states"].find_one({"user_id": 1}))["message_id"] == 7
    await db.close()


def test_a_late_delivery_result_does_not_touch_the_next_alert():
    runtime = storage.StorageRuntimeV48()
    runtime.apply_approach_update(1, {}, {"aircraft_icao24": "aaaaaa"}, {"$set": _state(1, "aaaaaa", active=True, notification_id="second")}, upsert=True)
    query = {"user_id": 1, "aircraft_icao24": "aaaaaa", "notification_id": "first"}
    assert runtime.apply_approach_update(1, {}, query, {"$set": {"message_id": 5}}).matched_count == 0
    assert "message_id" not in runtime.approach_states(1, {"aaaaaa"})["aaaaaa"]
    assert runtime.apply_approach_update(1, {}, {**query, "notification_id": "second"}, {"$set": {"message_id": 6}}).matched_count == 1
    assert runtime.approach_states(1, {"aaaaaa"})["aaaaaa"]["message_id"] == 6


def test_too_many_states_push_out_the_oldest_without_an_alert(monkeypatch):
    monkeypatch.setattr(storage, "_APPROACH_CACHE_MAX", 100)
    runtime = storage.StorageRuntimeV48()
    for number in range(101):
        runtime._cache_state(_state(1, f"{number:06x}", active=number < 5), dirty=False)
    kept = set(runtime.approach_states(1, {f"{n:06x}" for n in range(101)}))
    assert {f"{n:06x}" for n in range(5)} <= kept and "000064" in kept
    assert "000005" not in kept and 80 <= len(kept) <= 100


# ---- who is watched for ------------------------------------------------------------------------------


def _web_users(monkeypatch, load) -> None:
    from app.v7 import live_bridge

    monkeypatch.setattr(live_bridge, "load_active_v7_monitor_users", load)


async def test_loading_the_users_takes_its_time_without_stopping_the_server(tmp_path, monkeypatch):
    """With many users the old limit of 1.5 s was never met, so nobody new was ever watched, and the load blocked everything."""
    db = SQLiteDatabase(tmp_path / "a.db")
    loop_thread, threads = threading.get_ident(), []

    def load():
        threads.append(threading.get_ident())
        time.sleep(0.3)
        return [{"user_id": -20_000, "location": {"latitude": 41.0}, "preferences": {}}]

    _web_users(monkeypatch, load)
    runtime = storage.StorageRuntimeV48()
    refresh = asyncio.create_task(runtime.refresh_config_once(db))
    longest, before = 0.0, time.monotonic()
    while not refresh.done():
        await asyncio.sleep(0.005)
        longest, before = max(longest, time.monotonic() - before), time.monotonic()
    assert await refresh is True and [user["user_id"] for user in runtime.active_users()] == [-20_000]
    assert loop_thread not in threads and longest < 0.25
    # Loading again right away would leave no time for anything else.
    runtime.invalidate_user_config()
    assert not runtime._config_refresh_due()
    await db.close()


async def test_a_change_during_the_load_is_not_forgotten_and_unchanged_users_stay_the_same_object(tmp_path, monkeypatch):
    db = SQLiteDatabase(tmp_path / "a.db")
    runtime = storage.StorageRuntimeV48()
    radius = 10.0

    def load():
        users = [{"user_id": uid, "location": {"radius_km": radius if uid == -1 else 5.0}, "preferences": {"types": ["A388"]}} for uid in (-1, -2)]
        runtime.invalidate_user_config()  # somebody saves a profile at this very moment
        return users

    _web_users(monkeypatch, load)
    assert await runtime.refresh_config_once(db)
    assert runtime._config_invalidated is True
    first = {user["user_id"]: user for user in runtime.active_users()}
    radius = 20.0
    assert await runtime.refresh_config_once(db)
    second = {user["user_id"]: user for user in runtime.active_users()}
    assert second[-2] is first[-2]
    assert second[-1] is not first[-1] and second[-1]["location"]["radius_km"] == 20.0
    await db.close()


async def test_web_users_stay_watched_while_their_database_is_locked(tmp_path, monkeypatch):
    db = SQLiteDatabase(tmp_path / "a.db")
    runtime = storage.StorageRuntimeV48()
    _web_users(monkeypatch, lambda: [{"user_id": -1, "location": {}, "preferences": {}}])
    await runtime.refresh_config_once(db)

    def locked():
        raise sqlite3.OperationalError("database is locked")

    _web_users(monkeypatch, locked)
    assert await runtime.refresh_config_once(db)
    assert [user["user_id"] for user in runtime.active_users()] == [-1]
    await db.close()


# ---- Prediction Lab ----------------------------------------------------------------------------------


@pytest.fixture
def lab(tmp_path, monkeypatch):
    """A Prediction Lab of its own, with a writer that only runs when the test says so."""
    monkeypatch.setenv("PREDICTION_LAB_ROOT", str(tmp_path / "lab"))
    recorder = lab_recorder.EvidenceRecorder(interval_s=3600.0)
    monkeypatch.setattr(audit, "recorder", recorder)
    monkeypatch.setattr(diagnostics, "recorder", recorder)
    monkeypatch.setattr(audit, "_relevant_share", lab_recorder.EvidenceShare(audit._RELEVANT_PER_MINUTE))
    monkeypatch.setattr(audit, "_background_share", lab_recorder.EvidenceShare(audit._BACKGROUND_PER_MINUTE))
    audit._last_recorded.clear()
    audit._recent_snapshots.clear()
    yield SimpleNamespace(root=tmp_path / "lab", recorder=recorder)
    recorder.close()


def _aircraft(icao: str = "4baa11") -> SimpleNamespace:
    return SimpleNamespace(icao24=icao, callsign="THY1AB", aircraft_type="A388", latitude=41.1, longitude=29.1, altitude=3000.0, heading=180.0, ground_speed=250.0)


def _prediction(closest: float = 3.0, **extra) -> SimpleNamespace:
    return SimpleNamespace(**{"projected_closest_km": closest, "current_distance_km": closest + 5.0, "time_to_cpa_s": 90.0, "state": "Approaching", "confidence": "High",
                              "confidence_score": 0.9, "enters_alert_radius": closest <= 10.0, **extra})


def _records(root: Path) -> list[dict]:
    return list(_iter_disk_events(root))


def test_the_round_never_touches_the_disk_for_the_lab(lab, monkeypatch):
    """Before, every aircraft of every user created seven folders and read a file, 0.4 ms each, on the event loop."""
    from app.aircraft.models import NormalizedAircraft
    from app.intelligence.terrain_visibility_v6 import evaluate_pass_terrain_visibility
    from app.intelligence.trajectory import HistorySample, predict_trajectory

    now = time.time()
    track = [HistorySample(timestamp=now - 10 + 5 * n, latitude=41.12 - 0.01 * n, longitude=29.0, altitude_m=3000.0, heading_deg=180.0, speed_kts=250.0) for n in range(3)]
    prediction = predict_trajectory(track, 41.0, 29.0, 10.0, now=now)
    terrain = evaluate_pass_terrain_visibility(
        observer_lat=41.0, observer_lon=29.0, observer_elevation_m=50.0, aircraft_lat=41.1, aircraft_lon=29.0, aircraft_altitude_m=3000.0,
        prediction=prediction, alert_radius_km=10.0, cache=None, trigger_fetch=False,
    )
    files.observer_ref(7)  # the secret is read once, at the start
    here, touched = threading.get_ident(), []
    for name in ("mkdir", "read_bytes", "read_text", "open", "stat"):
        real = getattr(Path, name)
        monkeypatch.setattr(Path, name, lambda self, *a, _real=real, _name=name, **k: (touched.append(_name) if threading.get_ident() == here else None, _real(self, *a, **k))[1])
    for number in range(50):
        plane = NormalizedAircraft(icao24=f"{number:06x}", callsign="THY1AB", aircraft_type="A388", latitude=41.1, longitude=29.0, altitude=3000.0, heading=180.0, ground_speed=250.0)
        context = diagnostics.prepare_phase1_evaluation_context(
            user_id=7, user_lat=41.0, user_lon=29.0, observer_elevation_m=50.0, alert_radius_km=10.0, aircraft=plane, prediction=prediction, samples=track,
            results_by_provider={}, live_qualifies=True, active=False, live_route_suppressed=False, live_route_reason="", precomputed_terrain_eval=terrain,
        )
        audit.enqueue_snapshot(user_id=7, aircraft=plane, prediction=prediction, alert_radius_km=10.0, qualifies=True, route_suppressed=False, diagnostics={"last_observation_at": now}, context=context)
        assert diagnostics.finalize_phase1_decision(context, final_decision="alert", stable_reason_code="ALERT_SENT_INITIAL", notification_id=str(number)) is not None
        audit.enqueue_outcome(user_id=7, aircraft=plane, outcome="passed", observed_closest_km=8.0, final_prediction=prediction)
    assert touched == []
    assert lab.recorder.snapshot()["waiting"] == 150


def test_records_reach_the_disk_complete_and_private(lab):
    now = time.time()
    audit.enqueue_snapshot(user_id=812345, aircraft=_aircraft(), prediction=_prediction(), alert_radius_km=10.0, qualifies=True, route_suppressed=False, diagnostics={"last_observation_at": now})
    lab.recorder.write_waiting()
    audit._closest_observation[(812345, "4baa11")] = (2.9, _now(), time.monotonic())
    audit.enqueue_outcome(user_id=812345, aircraft=_aircraft(), outcome="passed", observed_closest_km=2.9, final_prediction=_prediction(2.9), notification_id="n1")
    audit.enqueue_trajectory_change(user_id=812345, aircraft=_aircraft(), prediction=_prediction(), change_kind="trajectory_updated", notification_id="n1")
    lab.recorder.close()
    rows = _records(lab.root)
    kinds = {row["kind"] for row in rows}
    assert {"prediction", "outcome", "trajectory_updated", "shadow_evaluation"} <= kinds
    assert len({row["case_id"] for row in rows}) == 1  # one flight, one case
    assert all(row["schema"] == files.SCHEMA_VERSION and row["event_id"] for row in rows)
    text = "".join(path.read_text() for path in (lab.root / "raw").rglob("*") if path.is_file())
    assert "812345" not in text
    names = sorted(path.name.split("-")[0] for path in (lab.root / "raw").rglob("*.ndjson"))
    assert names == ["key", "routine"]


def test_too_many_records_drop_the_oldest_routine_ones_and_count_them(lab):
    recorder = lab_recorder.EvidenceRecorder(max_waiting=10, interval_s=3600.0)
    for number in range(25):
        recorder.put(lambda n=number: [{"kind": "prediction", "n": n}], routine=True)
    recorder.put(lambda: [{"kind": "outcome", "n": 1}])
    assert recorder.snapshot()["waiting"] == 11
    assert recorder.snapshot()["dropped_routine"] == 15 and recorder.snapshot()["dropped_key"] == 0
    recorder.close()
    assert sorted(row["n"] for row in _records(lab.root) if row["kind"] == "prediction") == list(range(15, 25))


def test_one_broken_record_does_not_spoil_the_batch(lab):
    def broken():
        raise RuntimeError("cannot be built")

    lab.recorder.put(broken)
    lab.recorder.put(lambda: [{"kind": "outcome", "n": 1}])
    lab.recorder.close()
    assert [row["n"] for row in _records(lab.root)] == [1]
    assert lab.recorder.snapshot()["failed"] == 1


def test_the_lab_stops_writing_on_a_full_disk_and_carries_on_afterwards(lab, monkeypatch):
    usage = SimpleNamespace(total=100 * GB, used=100 * GB, free=5 * 1024 * 1024)
    monkeypatch.setattr("shutil.disk_usage", lambda _path: usage)
    lab.recorder.put(lambda: [{"kind": "outcome", "n": 1}])
    lab.recorder.write_waiting()
    assert _records(lab.root) == [] and lab.recorder.snapshot()["dropped_key"] == 1
    usage.free = 8 * GB  # a little room again: what happened to alerts is written, samples are not
    lab.recorder.put(lambda: [{"kind": "outcome", "n": 2}])
    lab.recorder.put(lambda: [{"kind": "prediction", "n": 3}], routine=True)
    lab.recorder.write_waiting()
    usage.free = 50 * GB
    lab.recorder.put(lambda: [{"kind": "prediction", "n": 4}], routine=True)
    lab.recorder.write_waiting()
    assert sorted(row["n"] for row in _records(lab.root)) == [2, 4]


def test_a_small_server_records_everything_and_a_big_one_whole_stories(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(lab_recorder.time, "monotonic", lambda: clock[0])
    small = lab_recorder.EvidenceShare(1200)
    assert all(small.keep(uid, f"{n:06x}") for _ in range(5) for uid in range(4) for n in range(30))

    big, seen = lab_recorder.EvidenceShare(1200), []
    for _minute in range(4):
        rounds = []
        for _round in range(12):
            rounds.append({(uid, n) for uid in range(100) for n in range(40) if big.keep(uid, f"{n:06x}")})
            clock[0] += 5.0
        seen.append(rounds)
    for rounds in seen[1:]:
        assert 600 <= sum(map(len, rounds)) <= 1200
    # The same pairs all the time, not a few records of everybody.
    assert len(seen[2][0]) > 50 and seen[2][0] == seen[2][5] == seen[3][3]


def test_extras_pause_when_the_server_is_short_of_something_and_resume_later(monkeypatch):
    gauge = storage_pressure.PressureGauge()
    monkeypatch.setattr(storage_pressure, "gauge", gauge)
    share = lab_recorder.EvidenceShare(100)
    for second in range(20):
        gauge.update(0.01, 0.8, False, now=float(second))
    assert storage_pressure.extras_paused() == "" and share.keep(1, "aaaaaa")
    gauge.update(0.0, 9.0, False, now=20.0)  # one round took longer than there is time between two
    assert storage_pressure.extras_paused() == "time" and not share.keep(1, "aaaaaa")
    for second in range(21, 45):
        gauge.update(0.0, 0.5, False, now=float(second))
    assert storage_pressure.extras_paused() == "time"  # no flapping
    for second in range(45, 60):
        gauge.update(0.0, 0.5, False, now=float(second))
    assert storage_pressure.extras_paused() == ""
    gauge.update(0.0, 0.5, True, now=60.0)
    assert storage_pressure.extras_paused() == "disk"
    gauge._memory_short = True
    gauge.update(0.0, 0.5, False, now=61.0)
    assert storage_pressure.extras_paused() == "memory"


def test_paused_extras_still_record_the_steps_of_an_alert(lab, monkeypatch):
    monkeypatch.setattr(storage_pressure.gauge, "reason", "time")
    context = diagnostics.prepare_phase1_evaluation_context(
        user_id=7, user_lat=41.0, user_lon=29.0, observer_elevation_m=50.0, alert_radius_km=10.0, aircraft=_aircraft(), prediction=_prediction(), samples=[],
        results_by_provider={}, live_qualifies=True, active=False, live_route_suppressed=False, live_route_reason="",
        precomputed_terrain_eval=SimpleNamespace(status="unknown", terrain_data_version="x", terrain_data_quality="missing", reason_code="X"),
    )
    evaluated = []
    monkeypatch.setattr(diagnostics, "_collect_evidence", lambda ctx: evaluated.append(ctx))
    audit.enqueue_snapshot(user_id=7, aircraft=_aircraft(), prediction=_prediction(), alert_radius_km=10.0, qualifies=True, route_suppressed=False, context=context)
    diagnostics.finalize_phase1_decision(context, final_decision="hold", stable_reason_code="INITIAL_CONFIRMATION_PENDING")
    assert evaluated == [] and lab.recorder.snapshot()["waiting"] == 0
    diagnostics.finalize_phase1_decision(context, final_decision="alert", stable_reason_code="ALERT_SENT_INITIAL", notification_id="n1")
    assert len(evaluated) == 1


# ---- disk space --------------------------------------------------------------------------------------


def test_fifteen_gigabytes_or_a_tenth_stay_free():
    space = storage_space.DiskSpace
    assert space(2000 * GB, 100 * GB).keep_free == 15 * GB and space(2000 * GB, 100 * GB).state == "ok"
    assert space(2000 * GB, 14 * GB).state == "low" and space(2000 * GB, GB // 4).state == "full"
    assert space(32 * GB, 3 * GB).state == "low" and space(32 * GB, 4 * GB).state == "ok"


def test_a_reserve_is_given_back_when_the_disk_is_full(tmp_path, monkeypatch):
    usage = SimpleNamespace(total=1 * GB, used=0, free=GB // 2)
    monkeypatch.setattr("shutil.disk_usage", lambda _path: usage)
    monkeypatch.setattr(storage_space, "_data_folders", lambda: {"accounts": tmp_path, "prediction_lab": tmp_path / "lab"})
    monkeypatch.setattr(storage_space, "_report", {"state": "unknown"})
    storage_space.check_disks()
    held = [path for path in tmp_path.rglob("*") if path.is_file()]
    assert len(held) == 1 and 4 * 1024**2 < held[0].stat().st_size <= GB // 200
    usage.free = GB // 20  # short, but not at the end: the reserve stays
    assert storage_space.check_disks()["state"] == "low" and held[0].exists()
    usage.free = 0
    assert storage_space.check_disks()["state"] == "full" and not held[0].exists()
    usage.free = GB // 20
    storage_space.check_disks()
    assert not held[0].exists()  # only with plenty of room again
    usage.free = GB // 2
    storage_space.check_disks()
    assert held[0].exists()


def _evidence(root: Path, name: str, age_days: float, size: int = 1000) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(os.urandom(size))
    stamp = time.time() - age_days * 86400
    os.utime(path, (stamp, stamp))
    return path


def test_old_evidence_makes_room_and_nothing_else_is_touched(tmp_path, monkeypatch):
    handled = _evidence(tmp_path, "fixed/v8.0.0/2026-11-01/bundle-a.ndjson", 3)
    routine = [_evidence(tmp_path, f"archive/2026-12-0{n}/routine-{n}.ndjson.gz", 10 - n) for n in range(1, 4)]
    key = _evidence(tmp_path, "archive/2026-11-20/key-a.ndjson.gz", 30)
    fresh = _evidence(tmp_path, "raw/2026-12-24/routine-now.ndjson", 0.1)
    others = [_evidence(tmp_path, name, 90) for name in ("runtime/route_history.sqlite3", "state/privacy_salt", "route_oracle_fallback/index.db")]
    everything = [handled, *routine, key, fresh]
    disk = {"others": 0}

    def usage(_path):
        used = disk["others"] + sum(path.stat().st_size for path in everything if path.exists())
        return SimpleNamespace(total=20_000 * 1024 * 1024, used=used, free=20_000 * 1024 * 1024 - used)

    monkeypatch.setattr("shutil.disk_usage", usage)
    monkeypatch.setattr(storage_space.DiskSpace, "keep_free", property(lambda self: 10_000))
    monkeypatch.setattr(PredictionLabStorageGovernor, "compact_closed_hours", lambda self, **_k: {"compacted_files": 0, "bundles_written": 0, "bytes_saved": 0})
    governor = PredictionLabStorageGovernor(tmp_path, max_bytes=10 * GB)
    assert governor.enforce_budget()["deleted_files"] == 0

    disk["others"] = 20_000 * 1024 * 1024 - 6000 - 7500  # somebody else fills the disk: 7,500 bytes left, 10,000 wanted
    assert governor.enforce_budget()["deleted_files"] == 3
    assert not handled.exists() and [path.exists() for path in routine] == [False, False, True]
    disk["others"] += 50_000
    governor.enforce_budget()
    assert not key.exists() and fresh.exists() is False  # really full now: even today's samples go
    assert all(path.exists() for path in others)


def test_evidence_that_is_compressed_stays_complete_and_keeps_its_age(tmp_path):
    batch = _evidence(tmp_path, "raw/2026-12-20/routine-101500-abc-00002.ndjson", 4)
    batch.write_bytes(b'{"kind":"prediction","n":1}\n{"kind":"prediction","n":2}\n')
    os.utime(batch, (time.time() - 4 * 86400,) * 2)
    result = PredictionLabStorageGovernor(tmp_path).compact_closed_hours()
    target = tmp_path / "archive/2026-12-20/routine-101500-abc-00002.ndjson.gz"
    assert result["compacted_files"] == 1 and not batch.exists()
    assert [json.loads(line)["n"] for line in gzip.open(target)] == [1, 2]
    assert time.time() - target.stat().st_mtime > 3 * 86400
    assert not list(tmp_path.rglob("*.tmp"))


def test_running_out_of_room_while_compressing_loses_nothing(tmp_path, monkeypatch):
    batch = _evidence(tmp_path, "raw/2026-12-20/key-101500-abc-00002.ndjson", 4)

    def no_room(*_args):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("shutil.copyfileobj", no_room)
    assert PredictionLabStorageGovernor(tmp_path).compact_closed_hours()["compacted_files"] == 0
    assert batch.exists() and [path for path in tmp_path.rglob("*") if path.is_file()] == [batch]


def _tracks(path: Path, rows: list[tuple[str, float, int]]) -> None:
    now = time.time()
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE route_days (callsign TEXT, utc_date TEXT, updated_at REAL, expires_at REAL, aircraft_type TEXT, points_json TEXT, PRIMARY KEY (callsign, utc_date))")
    for callsign, age_days, count in rows:
        at = now - age_days * 86400
        points = json.dumps([{"t": at + n * 60, "lat": 41.0 + n * 0.05, "lon": 29.0 + (n % 7) * 0.05, "heading_deg": n * 23 % 360} for n in range(count)])
        conn.execute("INSERT INTO route_days VALUES (?,?,?,?,?,?)", (callsign, datetime.fromtimestamp(at, timezone.utc).date().isoformat(), at, now + 9e5, "A320", points))
    conn.commit()
    conn.close()


def test_every_old_track_is_thinned_once(tmp_path, monkeypatch):
    path = tmp_path / "route_history.sqlite3"
    _tracks(path, [(f"OLD{n}", 9, 150) for n in range(450)] + [("NEW1", 1, 150), ("SHORT", 4, 2), ("SEEN", 4, 2)])
    read = 0
    real = json.loads

    def counting(text):
        nonlocal read
        read += 1
        return real(text)

    monkeypatch.setattr(protocol, "json", SimpleNamespace(loads=counting, dumps=json.dumps))
    run = dict(tier="soft_pressure", now_ts=time.time(), alerted_callsigns={"SEEN"}, free_bytes_fn=lambda: 0, target_free_bytes=0)
    assert protocol._prune_route_db(path, **run) == (1, 450)
    assert read == 450
    assert protocol._prune_route_db(path, **run) == (0, 0)
    assert read == 450
    conn = sqlite3.connect(path)
    left = dict(conn.execute("SELECT callsign, json_array_length(points_json) FROM route_days").fetchall())
    conn.close()
    assert left["NEW1"] == 150 and left["SEEN"] == 2 and "SHORT" not in left and max(v for k, v in left.items() if k != "NEW1") <= 60


def test_a_nearly_full_disk_does_not_cost_all_tracks(tmp_path):
    """Deleted rows free no space before the file is rewritten, so the old loop always deleted every track."""
    path = tmp_path / "route_history.sqlite3"
    _tracks(path, [(f"TRK{n}", 1 + n / 100, 100) for n in range(100)])
    size = sqlite3.connect(path).execute("SELECT length(points_json) FROM route_days LIMIT 1").fetchone()[0]
    evicted, _ = protocol._prune_route_db(
        path, tier="critical_low_storage", now_ts=time.time(), alerted_callsigns=set(), free_bytes_fn=lambda: 1_000_000, target_free_bytes=1_000_000 + 10 * size,
    )
    assert 9 <= evicted <= 12
    evicted, _ = protocol._prune_route_db(  # somebody else fills the disk: all tracks together would not help
        path, tier="critical_low_storage", now_ts=time.time(), alerted_callsigns=set(), free_bytes_fn=lambda: 0, target_free_bytes=50 * GB,
    )
    assert evicted == 0
    assert sqlite3.connect(path).execute("SELECT COUNT(*) FROM route_days WHERE callsign='TRK0'").fetchone()[0] == 1  # the newest stay


async def test_maintenance_cleans_up_at_once_when_space_runs_short_and_survives_errors(monkeypatch):
    states = iter([{"state": "ok"}, {"state": "low"}, {"state": "low"}])
    runs = []

    def check():
        return next(states, {"state": "ok"})

    def clean_up():
        runs.append(time.monotonic())
        raise RuntimeError("something went wrong")

    monkeypatch.setattr(protocol, "check_disks", check)
    monkeypatch.setattr(protocol, "enforce_storage_protocol", clean_up)
    monkeypatch.setattr(protocol, "_DISK_CHECK_S", 0.01)
    task = asyncio.create_task(protocol.storage_maintenance_loop())
    deadline = time.monotonic() + 5.0
    while not runs and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.1)
    assert len(runs) == 1 and not task.done()
    task.cancel()


# ---- alert history -----------------------------------------------------------------------------------


async def test_alert_history_is_saved_at_shutdown_and_after_a_short_hiccup(monkeypatch):
    saved, attempts = [], {"n0": 0}

    async def persist(payload):
        if payload["notification_id"] == "n0" and attempts["n0"] == 0:
            attempts["n0"] += 1
            raise sqlite3.OperationalError("database is locked")
        await asyncio.sleep(0.002)
        saved.append(payload["notification_id"])

    monkeypatch.setattr(notification_telemetry, "_persist_event", persist)
    monkeypatch.setattr(notification_telemetry, "_RETRY_PAUSE_S", 0.01)
    monkeypatch.setattr(notification_telemetry, "_queue", None)
    monkeypatch.setattr(notification_telemetry, "_worker", None)
    for number in range(30):
        notification_telemetry.enqueue_notification_event({"notification_id": f"n{number}"})
    await notification_telemetry.close()
    assert saved == [f"n{number}" for number in range(30)]


# ---- the server itself -------------------------------------------------------------------------------


async def test_one_answer_serves_everybody_who_asks_at_the_same_time():
    from app.main import SharedAnswer

    worked = 0

    async def work():
        nonlocal worked
        worked += 1
        await asyncio.sleep(0.02)
        return {"n": worked}

    shared = SharedAnswer(work, 60.0)
    assert await asyncio.gather(*(shared() for _ in range(100))) == [{"n": 1}] * 100
    impatient = asyncio.create_task(shared())
    impatient.cancel()
    assert await shared() == {"n": 1}
    shared._fresh_until = 0.0  # the moment is over
    assert await shared() == {"n": 2}


async def test_a_start_up_step_is_repeated_until_it_works(monkeypatch):
    from app import main

    tries, tried = 0, asyncio.Event()

    async def open_database():
        nonlocal tries
        tries += 1
        if tries < 3:
            raise sqlite3.OperationalError("database is locked")

    real_sleep = asyncio.sleep
    monkeypatch.setattr(main.asyncio, "sleep", lambda _seconds: real_sleep(0))
    step = asyncio.create_task(main._until_it_works(open_database, tried))
    await tried.wait()
    assert tries == 1 and not step.done()  # the server does not wait for the next try
    await step
    assert tries == 3


def test_health_shows_a_full_disk_and_a_failed_step_does_not_stop_the_shutdown(monkeypatch):
    from unittest.mock import AsyncMock, patch

    from fastapi.testclient import TestClient

    from app import main

    closed = []

    async def broken():
        raise RuntimeError("cannot close")

    async def states_saved():
        closed.append("states")

    monkeypatch.setattr(main.alert_round, "close", broken)
    monkeypatch.setattr(main.storage_runtime, "close", states_saved)
    monkeypatch.setattr(storage_space, "_report", {"state": "full", "free_gb": 0.01})
    monkeypatch.setattr(main, "storage_maintenance_loop", AsyncMock())
    with patch("app.main.connect_db", new_callable=AsyncMock), patch("app.main.close_db", new_callable=AsyncMock) as database:
        with TestClient(main.app) as client:
            answer = client.get("/health").json()
            assert answer["status"] == "degraded" and answer["disk"]["state"] == "full"
            assert {"extras", "evidence", "storage_runtime"} <= set(answer)
            assert gc.get_freeze_count() > 10_000  # garbage collection leaves out what was loaded at the start
    assert closed == ["states"] and database.await_count == 1
