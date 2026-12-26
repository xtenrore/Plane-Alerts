"""Problems the owner met on an iPad and a phone, each with the steps that led to it."""
from __future__ import annotations

from pathlib import Path
import re
from types import SimpleNamespace

import pytest

from app.v7.ai_profile_builder import add_to_profile, as_an_addition, deterministic_compile_profile, find_target_profile

ROOT = Path(__file__).resolve().parents[1]


def _profile(name="main", active=True, **more):
    return {
        "id": name, "name": name, "is_active": active, "radius_km": 15.0, "min_alt_ft": None, "max_alt_ft": None,
        "filter": {"selected_categories": ["Military"], "custom_aircraft": ["A388"], "disabled_types": ["B738"]}, "rules": {}, **more,
    }


@pytest.mark.parametrize("wish, name", [
    ("add military jets to my “main” named profile", "main"),
    ('Add B747 to my "Main" profile', "main"),
    ("add cargo planes to main", "main"),
    ("put helicopters into the profile called main", "main"),
    ("main'e kargo uçaklarını ekle, main profiline", "main"),
    ("mute Ryanair in my Summer House profile", "Summer House"),
    ("add A380s to my profile", "main"),
    ("make a new profile called main with cargo", None),
    ("only A380s", None),
    ("tell me about planes that remain below 5000 ft", None),
])
def test_the_profile_somebody_names_is_the_one_that_is_meant(wish, name):
    found, _rest = find_target_profile(wish, [_profile(), _profile("Summer House", active=False)])
    assert (found or {}).get("name") == name


def test_the_name_of_a_profile_is_not_part_of_the_wish():
    found, rest = find_target_profile("add helicopters to my Military profile", [_profile("Military")])
    assert found and "ilitary" not in rest and "helicopters" in rest


def _add(profile, wish):
    draft = deterministic_compile_profile(wish, profile_name=profile["name"])["draft"]
    return add_to_profile(profile, as_an_addition(draft, wish))


def test_adding_keeps_what_the_profile_had():
    after, changes = _add(_profile(), "add cargo planes")
    assert after["filter"]["selected_categories"] == ["Military", "Cargo"] and after["filter"]["custom_aircraft"] == ["A388"]
    assert after["filter"]["disabled_types"] == ["B738"] and after["radius_km"] == 15.0 and len(changes) == 1


def test_muting_an_airline_does_not_switch_all_aircraft_on():
    after, changes = _add(_profile(), "don't alert me for Ryanair")
    assert after["filter"]["selected_categories"] == ["Military"]
    assert after["rules"]["excluded_airlines"] == ["RYR"] and changes == ["Mute airlines: RYR"]


def test_only_replaces_and_a_wish_that_is_fulfilled_changes_nothing():
    after, _ = _add(_profile(), "only cargo")
    assert after["filter"]["selected_categories"] == ["Cargo"] and after["filter"]["custom_aircraft"] == []
    assert _add(_profile(), "add military aircraft")[1] == []


def test_the_body_of_a_window_never_starts_from_a_height_of_zero():
    """Safari 18 on an iPad: `flex: 1` left 30 of 264 pixels, measured in that engine."""
    css = (ROOT / "frontend/src/styles/ui.css").read_text(encoding="utf-8")
    body = re.search(r"\.dlg-body \{([^}]*)\}", css).group(1)
    assert "flex: 1 1 auto" in body


def test_a_draft_goes_into_the_named_profile_and_no_second_one_appears(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.v7 import smart_location
    from app.v7.db import v7_db
    from app.v7.security import AuthContext, require_auth, require_auth_csrf

    before = v7_db.path
    v7_db.reconfigure(tmp_path / "v7.db")
    try:
        v7_db.initialize()
        for user in ("u1", "u2"):
            v7_db.execute(
                "INSERT INTO users (id, username, email, password_hash, created_at, updated_at) VALUES (?, ?, ?, 'x', '2026-01-01', '2026-01-01')",
                (user, user, f"{user}@example.invalid"),
            )
        who = AuthContext(user={"id": "u1", "username": "u1", "role": "user"}, session={})
        web = FastAPI()
        web.include_router(smart_location.router)
        for guard in (require_auth, require_auth_csrf):
            web.dependency_overrides[guard] = lambda: who
        client = TestClient(web)
        prefix = next(r.path for r in smart_location.router.routes if r.path.endswith("/profiles/ai-draft")).removesuffix("/ai-draft")

        def ask(text, **more):
            return client.post(f"{prefix}/ai-draft", json={"prompt": text, "profile_name": "My rules", "use_remote_ai": False, **more}).json()

        first = ask("only military aircraft", profile_id="new")
        assert first["profile"] is None
        made = client.post(f"{prefix}/ai-apply", json={"draft": {**first["draft"], "name": "main"}, "latitude": 0.0, "longitude": 0.0}).json()
        v7_db.execute("UPDATE user_profiles SET notifications_enabled = 0, location_mode = 'live'")

        plan = ask("add cargo planes to my “main” named profile")
        assert plan["profile"]["name"] == "main" and plan["changes"] == ["Also alert for: Cargo"]
        client.post(f"{prefix}/ai-apply", json={"draft": plan["draft"], "profile_id": plan["profile"]["id"]}).raise_for_status()
        rows = v7_db.fetch_all("SELECT * FROM user_profiles")
        assert len(rows) == 1 and rows[0]["id"] == made["profile_id"] and '"Military","Cargo"' in rows[0]["filter_json"]
        assert (rows[0]["name"], rows[0]["notifications_enabled"], rows[0]["location_mode"], rows[0]["is_active"]) == ("main", 0, "live", 1)

        who.user["id"] = "u2"
        assert client.post(f"{prefix}/ai-apply", json={"draft": plan["draft"], "profile_id": plan["profile"]["id"]}).status_code == 404
        assert client.post(f"{prefix}/ai-draft", json={"prompt": "add cargo", "profile_id": plan["profile"]["id"]}).status_code == 404
    finally:
        v7_db.reconfigure(before)


def test_freed_memory_goes_back_to_the_computer():
    """In a process of its own: what other tests keep would hide the difference."""
    import subprocess
    import sys

    if not sys.platform.startswith("linux"):
        pytest.skip("only the GNU library keeps it")
    code = """
from app.spare_memory import give_back
size = lambda: int(open('/proc/self/statm').read().split()[1]) * 4 // 1024
kept, freed = [], []
for n in range(200_000):
    (kept if n % 50 == 0 else freed).append(bytes(1000))
freed.clear(); before = size()
if give_back(): print(before - size())
else: print(-1)
"""
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert int(result.stdout) == -1 or int(result.stdout) > 50, result.stdout


def test_a_track_that_is_recorded_anew_does_not_break_the_forecast(tmp_path, monkeypatch):
    """Found in the stress test under a busy sky: long tracks are thinned out when they are saved, and the place in the
    old track was then looked up in the shorter new one. That broke the whole forecast."""
    import json
    import sqlite3

    from app.intelligence import next60_passes
    from app.intelligence.route_point_index import RoutePointIndex

    start = 1_798_200_000.0

    def save(points: list[tuple[float, float]], updated_at: float) -> None:
        with sqlite3.connect(path) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO route_days VALUES ('THY123', '2026-12-25', ?, ?, 'A321', ?)",
                (updated_at, updated_at + 1e6, json.dumps([{"t": start + t, "lat": 0.0, "lon": lon, "altitude_m": 3000.0} for t, lon in points])),
            )

    path = tmp_path / "route_history.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE route_days (callsign, utc_date, updated_at, expires_at, aircraft_type, points_json, PRIMARY KEY (callsign, utc_date))")
    index = RoutePointIndex()
    monkeypatch.setattr(next60_passes, "route_point_index", index)
    whole = [(t, -0.4 + 0.001 * t) for t in range(0, 800, 10)]
    save(whole, start + 800)
    index.refresh(path)
    tracks = next60_passes.TrackPasses(0.05, 0.0, 15.0)
    tracks.look(start - 1, start + 5000)
    before = tracks.passes(start - 1, start + 5000)
    assert len(before) == 1

    save(whole[::4], start + 801)
    index._refreshed = float("-inf")
    index.refresh(path)
    after = tracks.passes(start - 1, start + 5000)

    assert len(after) == 1
    assert abs(after[0][0].at - before[0][0].at) < 2.0 and abs(after[0][0].km - before[0][0].km) < 0.05
    assert after[0][1].points[after[0][2]] <= after[0][0].at, "the position belongs to the track it comes with"


async def test_a_change_is_saved_although_its_caller_is_gone(tmp_path):
    """A station that hung up while the database was busy stayed "online": its last change left the line with it."""
    import asyncio
    import threading

    from app.v7.db import V7Database

    db = V7Database(tmp_path / "v7.db")
    await db.ainit()
    let_go = threading.Event()
    busy = asyncio.create_task(db.awrite(lambda _books: let_go.wait(5.0)))
    await asyncio.sleep(0.05)
    leaving = asyncio.create_task(db.aset_settings({"community_relay_enabled": False}))
    await asyncio.sleep(0.05)
    leaving.cancel()
    await asyncio.wait({leaving})
    let_go.set()
    await busy
    await db.awrite(lambda _books: None)

    assert await db.aget_setting("community_relay_enabled", True) is False


def test_input_that_makes_no_sense_is_refused_and_not_a_crash():
    from fastapi.testclient import TestClient

    from app.main import app
    from app.v7.profile_rules import validate_profile_rules

    client = TestClient(app, raise_server_exceptions=False)
    for body in ('{"identifier": NaN, "password": "x"}', '{"identifier": "\\ud800", "password": Infinity}'):
        answer = client.post("/api/v7/auth/login", content=body, headers={"content-type": "application/json"})
        assert answer.status_code == 422, answer.text
        assert answer.json()["detail"][0]["loc"][0] == "body"
    for mode in ([], {}, ["suppress"], 3):
        with pytest.raises(ValueError, match="poor_conditions_mode"):
            validate_profile_rules({"poor_conditions_mode": mode})
