"""9.1.0: requests to the owner, reminders, the archive, and API keys that belong to an account."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.v7 import housekeeping, public_api_v1, requests_desk as desk
from app.v7.api_access import USUAL_DAY, USUAL_MINUTE, Account, ApiAccess, api_access
from app.v7.db import v7_db
from tests.test_v88_accounts import _add_user, _login, env  # noqa: F401

NOW = datetime.now(timezone.utc)


@pytest.fixture()
def post(monkeypatch):
    """Every message that goes out, and a switch to let them fail."""
    box = SimpleNamespace(mail=[], push=[], works=True)

    async def push(user_id, payload, **_):
        if box.works:
            box.push.append((user_id, payload.title))
        return {"total_delivered": int(box.works)}

    async def mail(letter, **_):
        if box.works:
            box.mail.append((letter.to, letter.subject, letter.text))
        return SimpleNamespace(ok=box.works)

    monkeypatch.setattr(desk.notification_dispatcher, "dispatch_to_user", push)
    box.mailer = SimpleNamespace(send_email=mail)
    box.round = lambda **later: asyncio.run(desk.tell_everybody(mailer=box.mailer, now=NOW + timedelta(**later)))
    return box


@pytest.fixture()
def people(env):  # noqa: F811
    api_access.__init__()
    public_api_v1.public_rate_limiter.reset()
    _add_user("boss", role="owner")
    _add_user("ada")
    _add_user("eve")
    out = {}
    for name in ("boss", "ada", "eve"):
        out[name] = _login(env, name)
    return SimpleNamespace(**out)


def _wish(client, title="Dark map at night"):
    answer = client.post("/api/v7/me/requests", json={"title": title, "description": "please"})
    assert answer.status_code == 200, answer.text
    return answer.json()["id"]


def _decide(people, request_id, approve=True, **more):
    return people.boss.post(f"/api/v7/admin/requests/{request_id}/decide", json={"approve": approve, **more})


def test_an_approved_wish_tells_the_person_once_however_often_it_is_clicked(people, post):
    wish = _wish(people.ada)
    post.round()
    assert [to for to, *_ in post.mail] == ["boss@example.org"] and "Dark map at night" in post.mail[0][2]
    assert _decide(people, wish).status_code == 200 and _decide(people, wish).status_code == 409
    post.round(), post.round()
    told = [row for row in post.mail if row[0] == "ada@example.org"]
    assert len(told) == 1 and "next release" in told[0][2] and len(post.push) == 2
    assert people.ada.get("/api/v7/me/requests").json()["requests"][0]["status"] == "approved"


def test_a_declined_wish_is_only_shown_in_the_account(people, post):
    wish = _wish(people.ada)
    post.round(), _decide(people, wish, False, answer="Too big for now"), post.round()
    assert {to for to, *_ in post.mail} == {"boss@example.org"}
    assert people.ada.get("/api/v7/me/requests").json()["requests"][0]["answer"] == "Too big for now"


def test_nobody_sees_or_answers_what_is_not_theirs(people, post):
    wish = _wish(people.ada)
    assert people.eve.get("/api/v7/me/requests").json()["requests"] == []
    assert people.eve.delete(f"/api/v7/me/requests/{wish}").status_code == 404
    assert people.eve.get("/api/v7/admin/requests").status_code == 403
    assert people.eve.post(f"/api/v7/admin/requests/{wish}/decide", json={"approve": True}).status_code == 403
    assert people.eve.post(f"/api/v7/admin/requests/{wish}/revert").status_code == 403


def test_the_owner_is_reminded_after_3_7_and_30_days_and_then_never_again(people, post):
    _wish(people.ada)
    sent = []
    for day in (0, 1, 2.9, 3.1, 3.2, 6.9, 7.1, 29, 30.1, 31, 90, 400):
        before = len(post.mail)
        post.round(days=day)
        if len(post.mail) > before:
            sent.append(day)
    assert sent == [0, 3.1, 7.1, 30.1]


def test_after_a_long_time_away_there_is_one_reminder(people, post):
    _wish(people.ada)
    post.round(), post.round(days=40), post.round(days=41)
    assert len(post.mail) == 2


def test_an_answer_ends_the_reminders(people, post):
    wish = _wish(people.ada)
    post.round(), _decide(people, wish, False), post.round(days=8)
    assert len(post.mail) == 1


def test_many_requests_in_an_hour_come_as_one_message(people, post):
    for n in range(8):
        v7_db.execute("INSERT INTO requests (id, user_id, kind, title, created_at, waiting_since) SELECT ?, id, 'feature', 't', ?, ? FROM users WHERE username = 'ada'", (f"r{n}", (NOW + timedelta(minutes=n)).isoformat(), NOW.isoformat()))
        post.round(minutes=n)
    assert len(post.mail) == 5
    post.round(minutes=70)
    assert len(post.mail) == 6 and "3 new requests" in post.mail[-1][1]


def test_when_no_message_arrives_it_is_tried_again(people, post):
    wish = _wish(people.ada)
    post.works = False
    post.round()
    post.works = True
    post.round()
    assert len(post.mail) == 1
    _decide(people, wish)
    post.works = False
    for _ in range(3):
        post.round()
    post.works = True
    post.round(), post.round()
    assert [to for to, *_ in post.mail] == ["boss@example.org", "ada@example.org"]


def test_an_open_list_has_an_end_and_a_wish_can_be_taken_back(people):
    ids = [_wish(people.ada, f"Wish {n}") for n in range(5)]
    assert people.ada.post("/api/v7/me/requests", json={"title": "Wish 6"}).status_code == 409
    assert people.ada.delete(f"/api/v7/me/requests/{ids[0]}").status_code == 200
    assert _wish(people.ada, "Wish 6")


async def test_the_archive_is_cleared_after_14_days_and_open_requests_stay(people):
    old, new, waiting = (_wish(people.ada, f"Wish {n}") for n in range(3))
    for wish, days in ((old, 15), (new, 13)):
        _decide(people, wish)
        v7_db.execute("UPDATE requests SET decided_at = ? WHERE id = ?", ((NOW - timedelta(days=days)).isoformat(), wish))
    v7_db.execute("UPDATE requests SET created_at = '2020-01-01T00:00:00+00:00' WHERE id = ?", (waiting,))
    await housekeeping.tidy_accounts()
    assert {row["id"] for row in v7_db.fetch_all("SELECT id FROM requests")} == {new, waiting}


def _key(client, name="phone"):
    return {"Authorization": f"Bearer {client.post('/api/v7/me/api-keys', json={'name': name}).json()['key']}"}


def _limits(client, key):
    return client.get("/api/v1/limits", headers=key).json()


def test_a_granted_limit_counts_at_once_for_all_keys_and_a_revert_takes_it_back(people, post):
    one, two = _key(people.ada), _key(people.ada, "server")
    assert _limits(people.ada, one)["limit_per_minute"] == USUAL_MINUTE
    ask = {"per_minute": 600, "per_day": 50_000, "reason": "A screen in our school"}
    assert people.ada.post("/api/v7/me/api-access/ask", json={**ask, "reason": "no"}).status_code == 422
    assert people.ada.post("/api/v7/me/api-access/ask", json={**ask, "per_minute": 601}).status_code == 422
    wish = people.ada.post("/api/v7/me/api-access/ask", json=ask).json()["id"]
    assert people.ada.post("/api/v7/me/api-access/ask", json=ask).status_code == 409
    assert _decide(people, wish, per_minute=300).status_code == 200
    first, second = _limits(people.ada, one), _limits(people.ada, two)
    assert (first["limit_per_minute"], first["limit_per_day"]) == (300, 50_000)
    assert second["remaining_today"] == first["remaining_today"] - 1, "the keys of one account share its day"
    post.round()
    assert any("300 requests a minute" in text for *_, text in post.mail)
    assert people.boss.post(f"/api/v7/admin/requests/{wish}/revert").status_code == 200
    assert _limits(people.ada, one)["limit_per_minute"] == USUAL_MINUTE
    before = len(post.mail)
    post.round()
    assert len(post.mail) == before, "nobody hears about the revert itself"
    _decide(people, wish, per_minute=300)
    post.round()
    assert len(post.mail) == before, "the same answer again is no news"
    people.boss.post(f"/api/v7/admin/requests/{wish}/revert"), _decide(people, wish, False)
    post.round()
    assert len(post.mail) == before + 1


async def test_a_granted_limit_stays_when_its_request_leaves_the_archive(people):
    key = _key(people.ada)
    wish = people.ada.post("/api/v7/me/api-access/ask", json={"per_minute": 200, "per_day": 9000, "reason": "A small project"}).json()["id"]
    _decide(people, wish)
    v7_db.execute("UPDATE requests SET decided_at = '2020-01-01T00:00:00+00:00'")
    await housekeeping.tidy_accounts()
    assert v7_db.fetch_scalar("SELECT COUNT(*) FROM requests") == 0
    assert _limits(people.ada, key)["limit_per_minute"] == 200


def test_keys_are_shown_once_and_stop_when_deleted_or_when_the_account_is_closed(people):
    keys = [_key(people.ada, str(n)) for n in range(3)]
    assert people.ada.post("/api/v7/me/api-keys", json={"name": "4"}).status_code == 409
    raw = keys[0]["Authorization"].split()[1]
    seen = people.ada.get("/api/v7/me/api-access")
    assert raw not in seen.text and raw not in str(v7_db.fetch_all("SELECT * FROM api_keys"))
    first = seen.json()["keys"][0]["id"]
    assert people.eve.delete(f"/api/v7/me/api-keys/{first}").status_code == 404
    assert _limits(people.ada, keys[0])["limit_per_minute"]
    assert people.ada.delete(f"/api/v7/me/api-keys/{first}").status_code == 200
    assert people.ada.get("/api/v1/limits", headers=keys[0]).status_code == 401
    uid = v7_db.fetch_scalar("SELECT id FROM users WHERE username = 'ada'")
    assert people.boss.patch(f"/api/v7/admin/users/{uid}", json={"is_suspended": True}).status_code == 200
    assert people.boss.get("/api/v1/limits", headers=keys[1]).status_code == 401


def test_without_a_key_everything_stays_as_it_was(people):
    assert people.ada.get("/api/v1/limits").json()["limit_per_minute"] == USUAL_MINUTE
    assert people.ada.get("/api/v1/limits", headers={"Authorization": "Bearer something-else"}).status_code == 200
    assert people.ada.get("/api/v1/limits", headers={"Authorization": "Bearer pa_live_guess"}).status_code == 401


async def test_the_day_is_remembered_over_a_restart(people):
    key = _key(people.ada)
    for _ in range(4):
        _limits(people.ada, key)
    await api_access.save()
    api_access.__init__()
    assert _limits(people.ada, key)["remaining_today"] == USUAL_DAY - 5


def test_higher_limits_do_not_buy_more_forecasts():
    access = ApiAccess()
    usual, high = (Account("u", minute, day, datetime.now(timezone.utc).strftime("%Y-%m-%d")) for minute, day in ((USUAL_MINUTE, USUAL_DAY), (600, 25_000)))
    for account in (usual, high):
        allowed = sum(access.take(account, heavy=True, now=1000.0)["allowed"] for _ in range(700))
        assert allowed == USUAL_MINUTE
    refused = access.take(high, heavy=True, now=1000.0)
    assert refused["reason"] == "minute_limit_exceeded" and 0 < refused["retry_after"] <= 61
    assert access.take(high, now=1061.0)["allowed"]
