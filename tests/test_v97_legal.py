"""9.7.0: the legal pages exist, are found, and a deleted account leaves no name or address behind."""
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.v7.db import v7_db
from app.v7.frontend_routes import LEGAL, frontend_router
from tests.test_v88_accounts import _add_user, _iso, _login, env  # noqa: F401

ROOT = Path(__file__).parents[1]


@pytest.mark.parametrize("page", LEGAL)
def test_each_page_opens_and_is_in_the_list_for_search_engines(page):
    site = FastAPI()
    site.include_router(frontend_router)
    client = TestClient(site)
    assert client.get(page).status_code == 200
    assert f"{page}</loc>" in client.get("/sitemap.xml").text
    for file in ("frontend/src/App.tsx", "frontend/vite.config.ts", "frontend/src/ui/LegalLinks.tsx", "frontend/src/pages/Legal.tsx"):
        assert f'"{page}"' in (ROOT / file).read_text(), file


def test_the_texts_keep_their_names_and_point_to_pages_that_exist():
    import re
    texts = [ROOT / "privacypolicy", ROOT / "termofservice", *(ROOT / "legal").iterdir()]
    assert len(texts) == len(LEGAL)
    for text in texts:
        said = text.read_text()
        assert "https://xtenrore.com" not in said
        assert set(re.findall(r"https://planealerts\.xtenrore\.com(/[a-z-]+)", said)) <= set(LEGAL), text.name


def test_a_deleted_account_leaves_no_name_or_address_behind(env):  # noqa: F811
    _add_user("boss", role="owner")
    ada, bob = _add_user("ada"), _add_user("bob")
    _login(env, "ada")
    for n, (user, to) in enumerate(((ada, "ada@example.org"), (None, "Ada@example.org"), (bob, "bob@example.org"))):
        v7_db.execute("INSERT INTO email_delivery_logs (id, user_id, recipient_email, purpose, subject, status, created_at) VALUES (?,?,?,?,?,?,?)", (f"m{n}", user, to, "code", "Your code", "sent", _iso()))
    for n, (who, target) in enumerate(((ada, ""), (bob, ada), (bob, bob))):
        v7_db.execute("INSERT INTO audit_logs (id, actor_user_id, actor_label, action, target_id, ip_address, details_json, created_at) VALUES (?,?,?,?,?,?,?,?)",
                      (f"a{n}", who, "ada" if who == ada else "bob", "test", target, "203.0.113.10", '{"email": "%s@example.org"}' % ("bob" if target == bob else "ada"), _iso()))
    boss = _login(env, "boss")
    reply = boss.delete(f"/api/v7/admin/users/{ada}", headers={"X-CSRF-Token": boss.cookies["pa_v7_csrf"]})
    assert reply.status_code == 200, reply.text
    left = []
    for table in v7_db.fetch_all("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"):
        left += [(table["name"], dict(row)) for row in v7_db.fetch_all(f"SELECT * FROM {table['name']}") if "ada@example.org" in str(dict(row)).lower() or "'ada'" in str(dict(row))]
    assert not left
    assert len(v7_db.fetch_all("SELECT id FROM audit_logs WHERE action = 'test'")) == 3 and len(v7_db.fetch_all("SELECT id FROM email_delivery_logs")) == 1
    assert "bob@example.org" in v7_db.fetch_one("SELECT details_json FROM audit_logs WHERE id = 'a2'")["details_json"]


def test_browsers_are_told_the_rules_and_telegram_can_still_show_its_page():
    from fastapi.responses import HTMLResponse, JSONResponse

    from app.site_origins import Guarded
    site = FastAPI()
    for path in ("/auth", "/next60-ui"):
        site.add_api_route(path, lambda: HTMLResponse("x"))
    site.add_api_route("/data", lambda: JSONResponse({}, headers={"Referrer-Policy": "no-referrer"}))
    site.add_middleware(Guarded)
    client = TestClient(site)
    page, telegram, data = client.get("/auth").headers, client.get("/next60-ui").headers, client.get("/data").headers
    assert page["x-frame-options"] == "DENY" and "frame-ancestors 'none'" in page["content-security-policy"]
    assert "x-frame-options" not in telegram and "https://web.telegram.org" in telegram["content-security-policy"]
    assert data["x-content-type-options"] == "nosniff" and data["referrer-policy"] == "no-referrer" and "content-security-policy" not in data
