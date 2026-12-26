"""9.0.0: the first sign-in starts with the Home Screen, and every email and page has the same look."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess

from fastapi.testclient import TestClient
import pytest

from app import front_door
from app.config import settings
from app.bot.next60 import one_row_for_each_aircraft
from app.main import app
from app.v7 import daily_summary, verification_dispatcher
from app.v7.email import layout

ROOT = Path(__file__).resolve().parent.parent
IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
ANDROID = "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) "
MAC = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.6 Safari/605.1.15"
BROWSERS = [
    (IPHONE + "Version/18.6 Mobile/15E148 Safari/604.1", "iPhone", 5, "ios_safari", False),
    (IPHONE + "Version/26.1 Mobile/15E148 Safari/604.1", "iPhone", 5, "ios_safari_new", False),
    (IPHONE.replace("18_6", "16_3") + "Version/16.3 Mobile/15E148 Safari/604.1", "iPhone", 5, "ios_safari", True),
    (IPHONE.replace("18_6", "16_4") + "Version/16.4 Mobile/15E148 Safari/604.1", "iPhone", 5, "ios_safari", False),
    (IPHONE + "CriOS/143.0.0.0 Mobile/15E148 Safari/604.1", "iPhone", 5, "ios_other", False),
    (IPHONE + "FxiOS/146.0 Mobile/15E148 Safari/605.1.15", "iPhone", 5, "ios_other", False),
    (IPHONE + "GSA/390.0 Mobile/15E148 Safari/604.1", "iPhone", 5, "ios_inside", False),
    (IPHONE + "Mobile/22G86 Instagram 400.0.0.0", "iPhone", 5, "ios_inside", False),
    (MAC, "MacIntel", 5, "ipad", False),
    (MAC, "MacIntel", 0, "desktop", False),
    (ANDROID + "Chrome/143.0.0.0 Mobile Safari/537.36", "Linux armv8l", 5, "android_chrome", False),
    (ANDROID + "SamsungBrowser/29.0 Chrome/136.0.0.0 Mobile Safari/537.36", "Linux armv8l", 5, "samsung", False),
    ("Mozilla/5.0 (Android 15; Mobile; rv:146.0) Gecko/146.0 Firefox/146.0", "Linux armv8l", 5, "firefox", False),
    (ANDROID + "Chrome/143.0.0.0 Mobile Safari/537.36 EdgA/143.0", "Linux armv8l", 5, "android_other", False),
    (ANDROID.replace("; K)", "; K; wv)") + "Version/4.0 Chrome/143.0.0.0 Mobile Safari/537.36", "Linux armv8l", 5, "android_inside", False),
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/143.0.0.0 Safari/537.36", "Win32", 0, "desktop", False),
]


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node")
def test_every_phone_gets_the_steps_for_its_own_browser(tmp_path):
    (tmp_path / "homescreen.ts").write_text((ROOT / "frontend/src/app/homescreen.ts").read_text(encoding="utf-8"), encoding="utf-8")
    asked = [{"ua": ua, "platform": platform, "touch": touch} for ua, platform, touch, _, _ in BROWSERS]
    (tmp_path / "ask.mjs").write_text(
        'import { STEPS, tooOld, whichPlace } from "./homescreen.ts";\n'
        f"console.log(JSON.stringify({json.dumps(asked)}.map((w) => [whichPlace(w), tooOld(w), STEPS[whichPlace(w)]?.length ?? 0])));",
        encoding="utf-8",
    )
    esbuild = ROOT / "frontend/node_modules/.bin/esbuild"
    if esbuild.exists():
        subprocess.run([esbuild, "ask.mjs", "--bundle", "--format=esm", "--outfile=ready.mjs", "--log-level=error"], cwd=tmp_path, check=True, timeout=60)
        command = ["node", "ready.mjs"]
    else:
        command = ["node", "--experimental-strip-types", "--no-warnings", "ask.mjs"]
    done = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, timeout=60)
    if any(sign in done.stderr for sign in ("bad option", "ERR_UNKNOWN_FILE_EXTENSION", "ERR_NO_TYPESCRIPT")):
        pytest.skip("this Node cannot read TypeScript")
    assert done.returncode == 0, done.stderr
    answers = json.loads(done.stdout)
    assert [(place, old) for place, old, _ in answers] == [(place, old) for _, _, _, place, old in BROWSERS]
    assert all(steps >= 3 for place, _, steps in answers if place != "desktop")


def test_emails_show_strange_names_as_text_and_work_without_an_address(monkeypatch):
    monkeypatch.setattr(settings, "v7_public_base_url", "")
    page = layout.letter("<i>Title", layout.text("<script>x</script>"), layout.rows([("<b>A", ("c&d",), "1", ("2",))]), preview="<u>", why="<s>")
    for raw in ("<i>Title", "<script>x", "<b>A", "c&d", "<u>", "<s>"):
        assert raw not in page
    assert "<img" not in page and "http" not in page
    monkeypatch.setattr(settings, "v7_public_base_url", "https://sky.example")
    assert 'src="https://sky.example/icons/icon-192.png' in layout.letter("Title")


def test_the_summary_names_the_rarest_aircraft_and_survives_missing_values():
    plane = {"callsign": "", "registration": "", "icao_hex": "abc123", "aircraft_type": "A388", "operator": None, "category": None,
             "cpa_km": None, "min_alt_ft": None, "rarity_score": 90, "rarity_reasons": None, "local_time": "14:32"}
    subject, text, html = daily_summary.render_daily_summary_email(
        username="p", local_date="2026-12-06", tz_name="UTC", narrative="One.", planes=[plane], public_url="https://sky.example/")
    assert subject == "Your sky, 6 December: A388"
    assert "abc123" in text and "abc123" in html and "None" not in text + html
    assert "https://sky.example/summaries" in html


@pytest.mark.asyncio
async def test_a_code_is_in_the_email_but_not_where_a_locked_phone_shows_it(monkeypatch):
    class Books:
        async def aget_setting(self, _name, default):
            return default

        async def aexecute(self, *_):
            return 1

    sent = []

    async def sender(letter):
        sent.append(letter)
        return {"ok": True}

    monkeypatch.setattr(verification_dispatcher, "_active_sender", sender)
    for purpose in ("signup", "password_reset", "email_change"):
        await verification_dispatcher.dispatch_auth_code_email(
            user_id="u", recipient_email="p@example.com", username="p", purpose=purpose, code="314159", ttl_minutes=15, db=Books())
    for letter in sent:
        hidden = letter["html"].split("display:none", 1)[1].split("</div>", 1)[0]
        assert "314159" in letter["html"] and "314159" in letter["text"]
        assert "314159" not in letter["subject"] + hidden
    assert len({letter["subject"] for letter in sent}) == 3


def test_the_busy_page_needs_nothing_else_from_the_server():
    page = front_door._PAGE.format(seconds=7)
    assert 'content="7"' in page and "7 seconds" in page and "{" + "{" not in page
    assert "src=" not in page and "http:" not in page and "https:" not in page and "url(" not in page


def test_old_pages_are_gone():
    with TestClient(app) as client:
        assert client.get("/admin", follow_redirects=False).headers["location"] == "/admin-v7"
        assert client.get("/admin/admin.js").status_code == 404
        telegram = client.get("/next60-ui").text
        assert "Plane?" not in telegram and "Shadow" not in telegram


def test_an_aircraft_is_listed_once_even_when_the_callsign_is_only_known_to_the_forecast():
    """Followed live by its number and expected by its callsign, one aircraft stood in the list twice, minutes apart."""
    forecast = [{"callsign": "ABC123", "aircraft_icao24": "4BB0E6", "at": 40}, {"callsign": "XYZ9", "aircraft_icao24": "", "at": 20}, {"callsign": "LATE1", "aircraft_icao24": "3c0001", "at": 50}]
    live = [{"callsign": "4BB0E6", "aircraft_icao24": "4bb0e6", "at": 7}, {"callsign": "XYZ9", "aircraft_icao24": "3c0002", "at": 19}]
    rows = one_row_for_each_aircraft(forecast, live)
    assert sorted(row["at"] for row in rows) == [7, 19, 50]


def test_every_upcoming_flight_is_in_one_part_of_the_hour():
    text = (ROOT / "frontend/src/app/Overview.tsx").read_text(encoding="utf-8")
    assert "a: [0, 15," in text and "b: [15, 30," in text and "c: [30, Infinity," in text
