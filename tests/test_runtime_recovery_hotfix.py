from __future__ import annotations

import inspect
import json
import sqlite3
from pathlib import Path

import pytest

from app.aircraft.models import NormalizedAircraft
from app.intelligence.trajectory import TrajectoryHistoryStore
from app.worker import monitor
from app.worker import runtime_recovery_hotfix as recovery
from app.worker.scale_v53 import build_user_spatial_index
from app.worker.sky import Sky


EPOCH = 1_800_000_000.0


def _take(sky: Sky, source: str, at: float) -> bool:
    """One report of an aircraft that flies on steadily. Was it believed?"""
    aircraft = NormalizedAircraft(
        icao24="4baa53", callsign="THY1", latitude=41.0 + (at - 100.0) * 0.002, longitude=29.0, altitude=9000.0,
        velocity=222.0, heading=0.0, timestamp=EPOCH + at, aircraft_type="A321", source=source,
    )
    index = build_user_spatial_index([{"user_id": 1, "location": {"latitude": 41.0, "longitude": 29.0, "radius_km": 15.0}, "preferences": {}}])
    return bool(sky.take([aircraft], EPOCH + at + 0.5, index))


@pytest.fixture(autouse=True)
def _own_history(monkeypatch):
    monkeypatch.setattr(monitor, "_history", TrajectoryHistoryStore(max_age_s=120, max_samples=64))


def test_public_provider_switch_requires_three_consecutive_observations():
    sky = Sky()
    assert _take(sky, "adsb.fi", 100.0)
    assert not _take(sky, "adsb.lol", 102.0)
    assert not _take(sky, "adsb.lol", 105.0)
    assert _take(sky, "adsb.lol", 108.0)


def test_public_provider_switch_is_immediate_once_the_usual_source_has_gone_quiet():
    """Three confirmations at one picture a minute would hide the aircraft for three minutes."""
    sky = Sky()
    assert _take(sky, "adsb.fi", 100.0)
    assert _take(sky, "adsb.lol", 140.0)


def test_oscillation_does_not_confirm_a_replacement_source():
    sky = Sky()
    assert _take(sky, "adsb.fi", 100.0)
    for index, source in enumerate(("adsb.lol", "adsb.fi", "adsb.lol", "adsb.fi"), start=1):
        assert _take(sky, source, 100.0 + index * 5.0) is (source == "adsb.fi")


def test_local_receiver_handoff_is_immediate():
    sky = Sky()
    assert _take(sky, "adsb.fi", 100.0)
    assert _take(sky, "local", 105.0)
    assert not _take(sky, "adsb.fi", 109.0), "while our own receiver hears the aircraft it stays the source"


def test_next60_history_reader_uses_authoritative_volume_sqlite(tmp_path: Path):
    path = tmp_path / "route_history.sqlite3"
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE route_days (
            callsign TEXT NOT NULL,
            utc_date TEXT NOT NULL,
            updated_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            aircraft_type TEXT,
            points_json TEXT NOT NULL,
            PRIMARY KEY (callsign, utc_date)
        )
        """
    )
    points = [{"t": 1_790_000_000.0, "lat": 41.0, "lon": 29.0}]
    conn.execute(
        "INSERT INTO route_days VALUES (?, ?, ?, ?, ?, ?)",
        ("THY1VP", "2026-09-26", 1.0, 2.0, "B789", json.dumps(points)),
    )
    conn.commit()
    conn.close()

    docs = recovery._read_volume_routes(path, ["2026-09-26"], 30)
    assert docs == [
        {
            "callsign": "THY1VP",
            "utc_date": "2026-09-26",
            "aircraft_type": "B789",
            "points": points,
        }
    ]


def test_recovery_only_replaces_next60_history_not_pr131_live_logic():
    source = inspect.getsource(recovery._install_next60_volume_history)
    assert "_history_docs" in source
    assert "_live_docs" not in source


def test_worker_installs_recovery_before_monitor_timing_wrappers():
    import app.worker

    source = inspect.getsource(app.worker)
    assert "install_runtime_recovery_hotfix" in source
    assert source.index("install_runtime_recovery_hotfix") < source.index("install_critical_timing_guards")
