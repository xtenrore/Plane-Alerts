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
