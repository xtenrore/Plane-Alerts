"""9.3.0: stopped parts start again, never in a circle, and an outage gets its real cause."""
from __future__ import annotations

import asyncio
import json
import os
import socket
import time

import pytest

from app import blackbox, recovery
from app.blackbox import BlackBox, cause_of
from app.recovery import Caretaker


@pytest.fixture()
def quick(monkeypatch):
    """Pauses pass at once, but are written down."""
    clock = {"now": 1000.0}
    monkeypatch.setattr(recovery.time, "monotonic", lambda: clock["now"])
    return clock


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


async def test_a_loop_that_ends_is_started_again_after_growing_pauses_and_then_left_alone(quick):
    care, starts, told = Caretaker(), [], []

    async def tell(name, why):
        told.append((name, why))

    async def breaks():
        starts.append(quick["now"])
        raise ValueError("broken")

    care.on_trouble = tell
    care.run("part", breaks)
    for _ in range(400):
        await _settle()
        await care.look()
        quick["now"] += 1.0
    pauses = [round(b - a) for a, b in zip(starts, starts[1:])]
    assert len(starts) == 5 and all(x <= p <= x + 2 for p, x in zip(pauses, (5, 15, 60, 300)))
    await _settle()
    assert told == [("part", "ended: ValueError")] and care.snapshot()[0]["state"] == "stopped" and not care.hopeless


async def test_failures_long_ago_do_not_count(quick):
    care, starts = Caretaker(), []

    async def breaks():
        starts.append(1)
        raise ValueError

    care.run("part", breaks)
    for _ in range(12):
        await _settle()
        await care.look()
        quick["now"] += 1000.0
        await care.look()
        quick["now"] += 1000.0
    assert len(starts) == 12 and care.snapshot()[0]["state"] != "stopped"


async def test_a_silent_loop_is_replaced_and_never_runs_twice(quick):
    care, running, most = Caretaker(), [0], [0]

    async def hangs():
        running[0] += 1
        most[0] = max(most[0], running[0])
        try:
            await asyncio.Event().wait()
        finally:
            running[0] -= 1

    care.run("alerts", hangs, silent_s=100.0, vital=True)
    await _settle()
    quick["now"] += 90
    await care.look()
    assert care.snapshot()[0]["restarts"] == 0
    care.beat("alerts")
    quick["now"] += 90
    await care.look()
    assert running == [1]
    quick["now"] += 20
    await care.look()
    assert running == [0]
    quick["now"] += 6
    await care.look()
    await _settle()
    assert running == [1] and most == [1] and care.snapshot()[0]["restarts"] == 1
    await recovery.stop_tasks(care.tasks())


async def test_a_loop_that_cannot_be_stopped_calls_for_a_restart_of_everything(monkeypatch, quick):
    care = Caretaker()
    said = []
    monkeypatch.setattr(recovery, "tell_systemd", said.append)

    async def refuse(tasks, **_):
        return set(tasks)

    care.run("alerts", asyncio.Event().wait, silent_s=10.0, vital=True)
    await _settle()
    monkeypatch.setattr(recovery, "stop_tasks", refuse)
    quick["now"] += 11
    await care.look()
    assert care.hopeless
    watch = asyncio.create_task(care.watch())
    await _settle()
    assert said == [], "the watchdog hears nothing more and starts the server again"
    care.parts["alerts"].stuck = False
    care.beat("alerts")
    watch.cancel()
    watch = asyncio.create_task(care.watch())
    await _settle()
    assert said == ["WATCHDOG=1"]
    watch.cancel()
    care.parts["alerts"].task.cancel()


def test_the_watchdog_is_really_told(tmp_path, monkeypatch):
    path = str(tmp_path / "notify")
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as line:
        line.bind(path)
        monkeypatch.setenv("NOTIFY_SOCKET", path)
        assert recovery.tell_systemd("WATCHDOG=1") and line.recv(64) == b"WATCHDOG=1"
    monkeypatch.setenv("NOTIFY_SOCKET", str(tmp_path / "gone"))
    assert not recovery.tell_systemd("WATCHDOG=1")


@pytest.mark.parametrize(("last", "machine", "cause"), [
    ({"machine": "a", "stopped": ""}, "a", "crash"), ({"machine": "a", "stopped": ""}, "b", "power"), ({"machine": "a", "stopped": "stop"}, "a", "planned"),
    ({"machine": "a", "stopped": "stop"}, "b", "planned"), ({"machine": "", "stopped": ""}, "b", "unclear"), ({"machine": "a"}, "", "unclear"),
])
def test_the_cause_follows_from_the_signs(last, machine, cause):
    assert cause_of(last, machine) == cause


@pytest.fixture()
def box(tmp_path, monkeypatch):
    monkeypatch.setattr(blackbox, "machine_start", lambda: "machine-1")
    return BlackBox(lambda: tmp_path)


def test_only_a_crash_is_a_bug_and_unplugging_the_router_is_not(box, monkeypatch):
    now = time.time()
    assert box.came_back(now) is None, "the first start is no outage"
    box.write_alive(now=now - 500)
    crash = box.came_back(now - 400)
    box.write_alive(now=now - 300)
    monkeypatch.setattr(blackbox, "machine_start", lambda: "machine-2")
    power = box.came_back(now - 200)
    box.write_alive(stopped="stop", now=now - 190)
    planned = box.came_back(now - 186)
    looks = [box.note_internet(works, now - 150 + n * 30) for n, works in enumerate((True, False, False, False, True))]
    net = looks[-1]
    assert [row["cause"] for row in (crash, power, planned, net)] == ["crash", "power", "planned", "internet"]
    assert [row["is_bug"] for row in (crash, power, planned, net)] == [True, False, False, False]
    assert net["ended"] - net["began"] == 90 and looks[:4] == [None] * 4
    report = box.report(1, now)
    assert report["down_s"] == 100 + 100 + 90 and report["own_fault_s"] == 100 and report["restarts"] == 3


def test_a_short_hiccup_is_no_outage(box):
    assert [box.note_internet(works) for works in (False, False, True, False, True)] == [None] * 5
    assert box.report(1)["outages"] == []


def test_two_reasons_at_the_same_time_count_once(box):
    now = time.time()
    box.add_outage(now - 1000, now - 500, "internet")
    box.add_outage(now - 800, now - 400, "crash")
    assert box.report(1, now)["down_s"] == 600


def test_minutes_have_an_end_and_outages_stay(box):
    now = time.time()
    box.readings = lambda: {"round_ms": 120.0, "answer_ms": 9.0, "data_age_s": 4.0}
    box.add_outage(now - 200 * 86400, now - 200 * 86400 + 60, "crash")
    for days in (91, 89, 0):
        box.requests = 7
        box.note_minute(now - days * 86400)
    with box._open() as books:
        assert books.execute("SELECT COUNT(*) FROM minutes").fetchone()[0] == 2
        assert books.execute("SELECT COUNT(*) FROM outages").fetchone()[0] == 1
    report = box.report(7, now)
    assert report["highs"]["round_ms_most"] == 120.0 and report["highs"]["requests_most"] == 7 and report["highs"]["rss_mb_most"] > 1


def test_a_damaged_sign_of_life_or_a_wrong_clock_stops_nothing(box, tmp_path):
    for text in ("", "{", "[]", '{"at": "x"}', json.dumps({"at": time.time() + 9999})):
        (tmp_path / "alive.json").write_text(text)
        assert box.came_back() is None


def test_the_report_stays_small_for_90_days(box):
    now = time.time()
    with box._open() as books:
        books.executemany("INSERT INTO minutes VALUES (?, 900, 20, 0, 50, 100, 5, 30, 4, 1)", ((int(now // 60 - n) * 60,) for n in range(90 * 1440)))
    began = time.perf_counter()
    report = box.report(90, now)
    assert len(report["series"]) <= 245 and time.perf_counter() - began < 1.5
    assert os.path.getsize(box._folder() / "uptime.sqlite3") < 25_000_000


def test_the_uptime_page_shows_what_the_watcher_saw_from_outside(tmp_path):
    import http.server
    import threading

    now = time.time()
    body = json.dumps({"away": None, "outages": [{"began": now - 900, "ended": now - 300, "why": "HTTP 530"}, {"began": now - 90 * 86400, "ended": now - 89 * 86400, "why": "x"}]}).encode()

    class Answer(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Answer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    box = BlackBox(lambda: tmp_path)
    assert box.report(7)["outside"] is None, "without a watcher the page does not mention one"
    box.ask_watcher(f"http://127.0.0.1:{server.server_port}/")
    server.shutdown()
    assert [row["seconds"] for row in box.report(7)["outside"]] == [600]


async def test_the_leaderboard_counts_only_the_hours_the_server_was_on(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from app.v7 import node_routes
    from app.v7.db import V7Database

    books, box = V7Database(tmp_path / "v7.db"), BlackBox(lambda: tmp_path)
    books.initialize()
    first = datetime.now(timezone.utc) - timedelta(hours=50)
    monkeypatch.setattr(node_routes, "v7_db", books)
    monkeypatch.setattr(node_routes, "blackbox", box)
    real = books.afetch_one

    async def one(sql, *a):
        return {"server_aircraft_tracked": 3, "server_passes_detected": 4, "server_rare_passes": 1, "first_spotted_at": first.isoformat()} if "first_spotted_at" in sql else await real(sql, *a)

    monkeypatch.setattr(books, "afetch_one", one)
    began = first.timestamp() + 3600
    box.add_outage(began, began + 10 * 3600, "power")
    box.add_outage(began + 5 * 3600, began + 12 * 3600, "crash")  # overlaps, counted once
    box.add_outage(began + 20 * 3600, began + 30 * 3600, "internet")  # it was running
    row = (await node_routes._make_board("score"))["leaders"][0]
    assert (row["uptime_hours"], row["current_streak_days"], row["total_passes_detected"]) == (38.0, 3, 4)
