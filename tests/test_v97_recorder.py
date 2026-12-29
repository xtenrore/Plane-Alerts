"""The recorder keeps what arrives, only where and while it should, and never harms the alerts."""
import asyncio
import json
import sqlite3
import time

import pytest

from app.aircraft.models import NormalizedAircraft
from app.config import settings
from app.worker import recorder as module
from app.worker.recorder import Recorder


def _plane(icao, lat, lon, at):
    return NormalizedAircraft(icao24=icao, callsign="TST1", latitude=lat, longitude=lon, altitude=1000.0, velocity=100.0, heading=90.0, timestamp=at, observed_at=at)


def _rows(folder):
    found = []
    for file in folder.glob("flights-*.sqlite3"):
        with sqlite3.connect(file) as books:
            found += books.execute("SELECT icao, source FROM seen ORDER BY icao").fetchall()
    return found


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "flight_record_dir", str(tmp_path))
    monkeypatch.setattr(module, "FREE_BYTES", 0)  # the disk of a test machine may be small
    (tmp_path / "places.json").write_text(json.dumps([{"name": "edge", "lat": 0.0, "lon": 179.9, "km": 100}]))
    return tmp_path


def test_off_by_default(tmp_path):
    assert settings.flight_record_dir == "" and Recorder.folder() is None


def test_the_world_is_kept_only_around_the_places_and_each_position_once(folder):
    now, keeper = time.time(), Recorder()
    rows = [_plane("aaaaaa", 0.1, -179.9, now), _plane("bbbbbb", 0.1, 170.0, now), _plane("cccccc", 5.0, 179.9, now)]
    for _ in range(2):
        asyncio.run(keeper.keep(rows, "opensky", everywhere=False))
    assert _rows(folder) == [("aaaaaa", "opensky")]
    asyncio.run(keeper.keep(rows, "adsb.fi", everywhere=True))
    assert len(_rows(folder)) == 4


def test_the_stop_file_and_a_full_disk_end_it_quietly(folder, monkeypatch):
    rows, keeper = [_plane("aaaaaa", 0.0, 179.9, time.time())], Recorder()
    monkeypatch.setattr(module, "FREE_BYTES", 1 << 62)
    asyncio.run(keeper.keep(rows, "opensky", everywhere=True))
    monkeypatch.setattr(module, "FREE_BYTES", 0)
    (folder / "STOP").touch()
    asyncio.run(keeper.keep(rows, "opensky", everywhere=True))
    assert _rows(folder) == []
    (folder / "STOP").unlink()
    asyncio.run(keeper.keep(rows, "opensky", everywhere=True))
    assert len(_rows(folder)) == 1


def test_damaged_places_do_not_reach_the_alerts(folder):
    (folder / "places.json").write_text("{")
    asyncio.run(Recorder().keep([_plane("aaaaaa", 0.0, 0.0, time.time())], "opensky", everywhere=False))
    assert _rows(folder) == []
