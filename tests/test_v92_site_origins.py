"""9.2.0: the website at an address of its own. Only that exact address may use somebody's sign-in."""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.config import settings
from app.front_door import FrontDoor, crowd
from app.site_origins import NeverKept, SiteOrigins, site_origins
from app.v7.relay_client import cloud_http_to_relay_ws_url
from tests.test_v88_accounts import PASSWORD, _add_user, env  # noqa: F401

SITE = "https://site.example.org"
STRANGERS = ("https://evil.example.org", "https://site.example.org.evil.com", "http://site.example.org", "https://site.example.org:8443", "null", "https://sub.site.example.org")


@pytest.fixture()
def web(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "v7_site_origins", f"{SITE}/, *, https://*.example.org, nonsense")
    app: FastAPI = env["app"]
    app.add_middleware(NeverKept)
    app.add_middleware(SiteOrigins)
    app.add_middleware(FrontDoor)
    _add_user("ada")
    client = TestClient(app, base_url="https://api.example.org", client=("127.0.0.1", 5000), headers={"cf-connecting-ip": "203.0.113.9", "x-forwarded-proto": "https"})
    assert client.post("/api/v7/auth/login", json={"identifier": "ada", "password": PASSWORD}, headers={"origin": SITE}).status_code == 200
    return client


def test_only_exact_addresses_count(web):
    assert site_origins() == {SITE}


def test_our_site_signs_in_and_changes_things_with_the_value_it_was_told(web):
    told = web.get("/api/v7/auth/config", headers={"origin": SITE})
    assert told.headers["access-control-allow-origin"] == SITE and told.headers["access-control-allow-credentials"] == "true" and "origin" in told.headers["vary"].lower()
    token = told.json()["csrf_token"]
    assert token and told.headers["cache-control"] == "no-store"
    wish = {"title": "A dark map"}
    assert web.post("/api/v7/me/requests", json=wish, headers={"origin": SITE}).status_code == 403
    assert web.post("/api/v7/me/requests", json=wish, headers={"origin": SITE, "x-csrf-token": token}).status_code == 200


@pytest.mark.parametrize("stranger", STRANGERS)
def test_other_pages_get_no_sign_in_and_no_value(web, stranger):
    answer = web.get("/api/v7/auth/config", headers={"origin": stranger})
    # Without the word "credentials" a browser does not hand over the answer to a request that carried the cookie.
    assert "access-control-allow-credentials" not in answer.headers
    assert answer.json()["csrf_token"] is None
    ahead = web.options("/api/v7/me/requests", headers={"origin": stranger, "access-control-request-method": "POST", "access-control-request-headers": "x-csrf-token"})
    assert "access-control-allow-credentials" not in ahead.headers


def test_asking_ahead_is_answered_for_our_site_and_remembered(web):
    ahead = web.options("/api/v7/me/requests", headers={"origin": SITE, "access-control-request-method": "PATCH", "access-control-request-headers": "content-type,x-csrf-token"})
    assert ahead.status_code == 204 and "PATCH" in ahead.headers["access-control-allow-methods"] and ahead.headers["access-control-max-age"] == "7200"
    assert ahead.headers["access-control-allow-origin"] == SITE


def test_a_full_server_can_be_read_by_our_site_too(web, monkeypatch):
    monkeypatch.setattr(type(crowd), "watch", lambda self: None)
    monkeypatch.setattr(crowd, "answer_s", 99.0)
    answer = web.get("/api/v7/me/profiles", headers={"origin": SITE, "cookie": ""})
    assert answer.status_code == 503 and answer.headers["access-control-allow-origin"] == SITE and answer.headers["access-control-allow-credentials"] == "true"
    assert web.get("/api/v7/me/profiles", headers={"origin": STRANGERS[0], "cookie": ""}).headers["access-control-allow-origin"] == "*"


def test_personal_answers_are_never_kept_and_public_ones_may_be(web):
    for path in ("/api/v7/auth/me", "/api/v7/me/profiles", "/api/v7/me/next60", "/api/v7/me/requests", "/api/v7/push/subscriptions", "/api/v7/nothing-here"):
        assert web.get(path).headers["cache-control"] == "no-store", path
    assert "public" in web.get("/api/v1/visibility?lat=0&lon=0").headers["cache-control"]


def test_without_the_setting_nothing_changes(web, monkeypatch):
    monkeypatch.setattr(settings, "v7_site_origins", "")
    answer = web.get("/api/v7/auth/config", headers={"origin": SITE})
    assert "access-control-allow-credentials" not in answer.headers and answer.json()["csrf_token"] is None
    token = web.cookies.get("pa_v7_csrf")
    assert web.post("/api/v7/me/requests", json={"title": "A dark map"}, headers={"x-csrf-token": token}).status_code == 200


def test_linked_stations_find_the_server_at_its_new_address():
    new = "wss://planealerts-api.xtenrore.com/api/v7/relay/connect"
    assert {cloud_http_to_relay_ws_url(url) for url in ("", "https://planealerts.xtenrore.com", "https://planealerts.xtenrore.com/", "https://planealerts-api.xtenrore.com")} == {new}
    assert cloud_http_to_relay_ws_url("http://192.168.1.5:8000") == "ws://192.168.1.5:8000/api/v7/relay/connect"
