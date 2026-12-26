"""Failing proofs for the databases / saving / disk area. Each test asserts the correct behaviour."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from app import local_database_v55 as local_db
from app import notification_volume_v563 as volume
from app import storage_protocol_v61 as protocol
from app import storage_runtime_v48 as storage
from app.local_database_v55 import SQLiteDatabase
from app.worker import notification_telemetry, notifications


def _state(uid: int, number: int, **extra) -> dict:
    now = datetime.now(timezone.utc)
    doc = {
        "user_id": uid,
        "aircraft_icao24": f"{number:06x}",
        "active": False,
        "stage": "candidate",
        "updated_at": now,
        "expires_at": now + timedelta(hours=2),
    }
    doc.update({f"field_{k}": 1.2345 * k for k in range(40)})  # live rows hold about 45 fields
    doc.update(extra)
    return doc


async def _state_db(path: Path, documents: list[dict]) -> SQLiteDatabase:
    db = SQLiteDatabase(path)
    states = db["approach_states"]
    # The same indexes app.database._ensure_indexes creates.
    await states.create_index([("user_id", 1), ("aircraft_icao24", 1)], unique=True)
    await states.create_index("expires_at", expireAfterSeconds=0)
    rows = []
    for position, document in enumerate(documents):
        stored = {"_id": f"{position:06d}", **document}
        rows.append(("approach_states", stored["_id"], local_db._dumps(stored)))
    db._connection.executemany("INSERT INTO plane_documents VALUES(?,?,?)", rows)
    return db


async def test_storage_1_alert_state_save_stays_fast_while_the_worker_is_busy(tmp_path, monkeypatch):
    """One save read and decoded every stored state twice, row by row.

    sqlite3 gives up the interpreter lock for every row, so while any other thread computes
    (monitor cycle, track clean-up) each row waits for its turn: 400 states took several seconds.
    """
    db = await _state_db(tmp_path / "a.db", [_state(1, n) for n in range(400)])
    decoded = 0
    real_loads = local_db._loads

    def counting_loads(payload):
        nonlocal decoded
        decoded += 1
        return real_loads(payload)

    monkeypatch.setattr(local_db, "_loads", counting_loads)
    runtime = storage.StorageRuntimeV48()
    runtime._cache_state(_state(1, 5, active=True, message_id=77), dirty=True)

    stop = threading.Event()

    def compute():
        value = 0
        while not stop.is_set():
            for _ in range(1000):
                value += 1

    worker = threading.Thread(target=compute, daemon=True)
    worker.start()
    started = time.monotonic()
    try:
        completed = await runtime.flush_once(db)
    finally:
        took = time.monotonic() - started
        stop.set()
        worker.join()
    await db.close()
    assert (completed, runtime._flush_failures) == (1, 0)
    assert decoded <= 2 and took < 1.0, f"saving one of 400 states decoded {decoded} rows in {took:.2f} s"


async def test_storage_2_slow_saves_do_not_keep_the_queue_on_its_first_record(tmp_path, monkeypatch):
    """A save that ended after its limit was still written, but it was retried first forever."""
    db = await _state_db(tmp_path / "a.db", [])
    real_run = db._run

    async def slow_run(work):
        return await real_run(lambda: (time.sleep(0.12), work())[1])

    monkeypatch.setattr(db, "_run", slow_run)  # every write takes longer than the limit
    monkeypatch.setattr(storage, "_SLOW_WRITE_S", 0.05)
    monkeypatch.setattr(storage, "_FLUSH_BATCH", 1)
    runtime = storage.StorageRuntimeV48()
    for number in range(3):
        runtime._cache_state(_state(1, number, active=True), dirty=True)
    for _ in range(9):
        runtime._next_flush_attempt_mono = 0.0  # the back-off is over
        await runtime.flush_once(db)
        await asyncio.sleep(0.15)  # the write itself finishes in its thread
    saved = {row["aircraft_icao24"] async for row in db["approach_states"].find({})}
    await db.close()
    assert saved == {"000000", "000001", "000002"}


async def test_storage_3_every_users_alert_state_gets_saved():
    """States updated every cycle go back to the end of the queue, so the last users never get a turn."""
    saved: set[tuple[int, str]] = set()

    class Collection:
        async def replace_one(self, query, _document, upsert=False):
            saved.add((query["user_id"], query["aircraft_icao24"]))
            return SimpleNamespace(matched_count=1)

    db = {"approach_states": Collection()}
    runtime = storage.StorageRuntimeV48()
    users, aircraft = 50, 10
    rounds_per_cycle = int(5.0 / storage._FLUSH_IDLE_S)  # best case: the writes take no time at all
    for _cycle in range(12):
        for uid in range(1, users + 1):
            for number in range(aircraft):
                runtime._cache_state(_state(uid, number, active=True), dirty=True)
        for _ in range(rounds_per_cycle):
            await runtime.flush_once(db)
    never_saved = {uid for uid in range(1, users + 1) if (uid, "000000") not in saved}
    assert not never_saved, f"users never saved in 12 cycles: {sorted(never_saved)}"


async def test_storage_4_shutdown_saves_the_alert_that_was_just_sent(tmp_path, monkeypatch):
    """close() cancels the save loop without a last save, so a restart repeats the alert."""
    db = await _state_db(tmp_path / "a.db", [])
    runtime = storage.StorageRuntimeV48()

    async def no_users(_db):
        return {}

    monkeypatch.setattr(runtime, "_db", lambda: db)
    monkeypatch.setattr(runtime, "_load_active_users", no_users)
    runtime.start()
    await asyncio.sleep(0.1)
    runtime.apply_approach_update(
        7, {}, {"user_id": 7, "aircraft_icao24": "4baa11"},
        {"$set": _state(7, 0, aircraft_icao24="4baa11", active=True, message_id=991)}, upsert=True,
    )
    await runtime.close()

    restarted = storage.StorageRuntimeV48()
    monkeypatch.setattr(restarted, "_load_active_users", no_users)
    await restarted.warm(db)
    await db.close()
    assert restarted.approach_states(7, ["4baa11"]).get("4baa11", {}).get("message_id") == 991


async def test_storage_5_restart_restores_active_alerts_first(tmp_path, monkeypatch):
    """The restart load stopped after its limit in storage order, active alerts included or not."""
    monkeypatch.setattr(storage, "_APPROACH_CACHE_MAX", 400)
    documents = [_state(n // 50, n) for n in range(storage._APPROACH_CACHE_MAX + 50)]
    documents.append(_state(900, 1, aircraft_icao24="4baa11", active=True, message_id=991))
    db = await _state_db(tmp_path / "a.db", documents)
    runtime = storage.StorageRuntimeV48()

    async def no_users(_db):
        return {}

    monkeypatch.setattr(runtime, "_load_active_users", no_users)
    await runtime.warm(db)
    await db.close()
    assert "4baa11" in runtime.approach_states(900, ["4baa11"])


def test_storage_6_updating_one_state_does_not_walk_all_states(monkeypatch):
    """Every update and every lookup on the event loop checks the expiry of all states of all users."""
    runtime = storage.StorageRuntimeV48()
    for number in range(2000):
        runtime._approach[(number // 50, f"{number:06x}")] = _state(number // 50, number)
    checks = 0
    real = storage._aware_datetime

    def counting(value):
        nonlocal checks
        checks += 1
        return real(value)

    monkeypatch.setattr(storage, "_aware_datetime", counting)
    for number in range(10):
        runtime.apply_approach_update(
            0, {}, {"user_id": 0, "aircraft_icao24": f"{number:06x}"},
            {"$set": {"updated_at": datetime.now(timezone.utc)}},
        )
    # One full clean-up pass now and then is fine, one per update is not.
    assert checks <= 3000, f"{checks} expiry checks for 10 updates"


_LOCK_PROBE = """
import fcntl, struct, sys
with open(sys.argv[1], 'r+b') as handle:
    wanted = struct.pack('hhqqi', fcntl.F_WRLCK, 0, 0x40000002, 510, 0)
    found = struct.unpack('hhqqi', fcntl.fcntl(handle, fcntl.F_GETLK, wanted))
print('free' if found[0] == fcntl.F_UNLCK else 'held')
"""
_READER = """
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
print(conn.execute('SELECT COUNT(*) FROM plane_documents').fetchone()[0])
conn.close()
"""


@pytest.mark.skipif(sys.platform != "linux", reason="POSIX file locks")
async def test_storage_7_clean_up_leaves_the_open_history_database_locked(tmp_path):
    """The clean-up opens the database as a plain file; closing it drops the app's own SQLite locks.

    The next outside reader then believes it is alone and deletes the write-ahead log in use.
    """
    path = tmp_path / "runtime" / "notification_history.sqlite3"
    db = SQLiteDatabase(path)
    await db["notification_history"].insert_one({"_id": "before", "last_event_at": datetime.now(timezone.utc)})

    def outside(code: str, python: str = sys.executable) -> str:
        return subprocess.run([python, "-c", code, str(path)], capture_output=True, text=True, check=True).stdout.strip()

    assert outside(_LOCK_PROBE) == "held"
    await asyncio.to_thread(protocol.enforce_storage_protocol, root=tmp_path)
    lock_after = outside(_LOCK_PROBE)
    seen = None
    if os.access("/usr/bin/python3", os.X_OK):  # any other program that opens the file, as the owner's scripts do
        outside(_READER, "/usr/bin/python3")
        await db["notification_history"].insert_one({"_id": "after", "last_event_at": datetime.now(timezone.utc)})
        seen = outside(_READER, "/usr/bin/python3")
    await db.close()
    assert lock_after == "held", f"lock lost; rows on disk afterwards: {seen} of 2"


async def test_storage_8_abandoned_calls_do_not_use_up_the_shared_threads(tmp_path):
    """A timed-out call freed the queue but not its thread, so waiting calls blocked all other thread work."""
    loop = asyncio.get_running_loop()
    pool = ThreadPoolExecutor(max_workers=4)
    loop.set_default_executor(pool)
    db = SQLiteDatabase(tmp_path / "a.db")

    async def limited(call):
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(call, timeout=0.03)

    await limited(db._read(lambda: time.sleep(1.0)))  # one slow database call
    for _ in range(4):
        await limited(db["users"].find_one({"_id": "x"}))
    started = time.monotonic()
    await asyncio.to_thread(lambda: None)  # password check, web user database, evidence file ...
    waited = time.monotonic() - started
    await db.close()
    assert waited < 0.4, f"unrelated work waited {waited:.2f}s for a thread"


async def test_storage_9_photo_details_are_saved_when_the_history_save_fails(monkeypatch):
    """A history save that times out also throws away the snapshot behind the photo button."""
    ran = asyncio.Event()

    async def failing_history(_payload):
        raise asyncio.TimeoutError

    async def snapshot():
        ran.set()

    monkeypatch.setattr(notification_telemetry, "_persist_event", failing_history)
    monkeypatch.setattr(notification_telemetry, "_queue", None)
    monkeypatch.setattr(notification_telemetry, "_worker", None)
    notification_telemetry.enqueue_notification_event({"notification_id": "n1"}, auxiliary=snapshot)
    await asyncio.wait_for(notification_telemetry._queue.join(), timeout=2)
    await notification_telemetry.close()
    assert ran.is_set()


async def test_storage_10_tracks_of_alerted_flights_are_protected(tmp_path, monkeypatch):
    """The clean-up protects tracks by callsign, but the alert history never stores a callsign."""
    monkeypatch.setenv("NOTIFICATION_TELEMETRY_DB_PATH", str(tmp_path / "history.sqlite3"))
    await volume.close()
    payload = notifications._notification_payload(
        user_id=1,
        aircraft=SimpleNamespace(icao24="4baa11", aircraft_type="A388", callsign="THY1AB"),
        prediction=SimpleNamespace(current_distance_km=9.0, projected_closest_km=2.0, state="APPROACHING", confidence="High"),
        stage="prepare", notification_id="n1", input_message_id=None, output_message_id=5,
        delivered=True, delivery_detail="sent", observed_closest_km=9.0,
    )
    await notification_telemetry._persist_event(payload)
    protected, _feedback = protocol._load_protected_plane_keys(volume.database_path())
    await volume.close()
    assert protected == {"THY1AB"}


def test_storage_11_track_clean_up_does_not_decode_fresh_tracks(tmp_path, monkeypatch):
    """Every five minutes all stored tracks are decoded again, although fresh ones can never be thinned."""
    route_db = tmp_path / "route_history.sqlite3"
    now = time.time()
    today = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
    points = json.dumps([{"t": now, "lat": 41.0, "lon": 29.0 + n / 1000} for n in range(100)])
    conn = sqlite3.connect(route_db)
    conn.execute(
        "CREATE TABLE route_days (callsign TEXT, utc_date TEXT, updated_at REAL, expires_at REAL,"
        " aircraft_type TEXT, points_json TEXT, PRIMARY KEY (callsign, utc_date))"
    )
    conn.executemany(
        "INSERT INTO route_days VALUES (?,?,?,?,?,?)",
        [(f"TST{n}", today, now, now + 9e5, "A320", points) for n in range(300)],
    )
    conn.commit()
    conn.close()
    decoded = 0
    real_loads = json.loads

    def counting_loads(*args, **kwargs):
        nonlocal decoded
        decoded += 1
        return real_loads(*args, **kwargs)

    monkeypatch.setattr(protocol, "json", SimpleNamespace(loads=counting_loads, dumps=json.dumps))
    protocol._prune_route_db(
        route_db, tier="soft_pressure", now_ts=now, alerted_callsigns=set(),
        free_bytes_fn=lambda: 10**12, target_free_bytes=0,
    )
    assert decoded == 0, f"decoded {decoded} tracks written today"
