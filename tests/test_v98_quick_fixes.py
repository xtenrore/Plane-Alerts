"""9.8.0: take a video back, followers, why a video was rejected, who used the site today, and limits that accept 0."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import time

import pytest

from app.v7 import admin_routes, videos as desk, youtube
from app.v7.db import utc_now_iso, v7_db
from app.v7.limits import limit_of
from tests.test_v88_accounts import _add_user, _login, env  # noqa: F401
from tests.test_v94_videos import ALL, _published, approve, come_back, connect, put, take, world  # noqa: F401

OLD = " ".join((youtube.UPLOAD_RIGHT, youtube.READ_RIGHT, youtube.FIGURES_RIGHT))


def later(**ahead):
    asyncio.run(desk.look_after(datetime.now(timezone.utc) + timedelta(**ahead)))


def act(world, what, n=0, **body):  # noqa: F811
    return world.boss.post(f"{ALL}/{world.video(n)['id']}/{what}", **body)


# ---- videos --------------------------------------------------------------------------------------


def test_a_video_can_be_taken_back_and_shown_again(world):  # noqa: F811
    video = _published(world)
    world.google.videos[video]["status"] |= {"embeddable": False, "license": "creativeCommon"}
    assert act(world, "unpublish").status_code == 200
    state = world.google.videos[video]["status"]
    assert state["privacyStatus"] == "private" and state["embeddable"] is False and state["license"] == "creativeCommon" and state["selfDeclaredMadeForKids"] is False
    assert world.video()["hidden"] and world.video()["privacy"] == "private"
    later(minutes=5)
    assert not world.page()["youtube"]["locked"] and not world.told, "the owner did this, not YouTube"
    assert act(world, "republish").status_code == 200
    assert state is not world.google.videos[video]["status"] and world.google.videos[video]["status"]["privacyStatus"] == "public"
    assert not world.video()["hidden"] and world.video()["privacy"] == "public"


def test_a_look_that_was_under_way_changes_nothing(world):  # noqa: F811
    _published(world)
    later(minutes=3)
    row = v7_db.fetch_one("SELECT * FROM videos")
    assert act(world, "unpublish").status_code == 200
    asyncio.run(desk._note_state(row, {"status": {"privacyStatus": "public", "uploadStatus": "processed"}}, datetime.now(timezone.utc)))
    assert world.video()["privacy"] == "private" and world.video()["hidden"]
    asyncio.run(desk._note_state(row, {"status": {"privacyStatus": "private", "uploadStatus": "processed"}}, datetime.now(timezone.utc)))
    assert not world.page()["youtube"]["locked"]


def test_made_public_on_youtube_itself_is_noticed(world):  # noqa: F811
    video = _published(world)
    act(world, "unpublish")
    world.google.videos[video]["status"]["privacyStatus"] = "public"
    later(minutes=5)
    assert world.video()["privacy"] == "public" and not world.video()["hidden"]


def test_the_old_connection_still_uploads_but_says_what_is_missing(world):  # noqa: F811
    world.google.rights = OLD
    _published(world)
    assert not world.page()["youtube"]["can_manage"]
    answer = act(world, "unpublish")
    assert answer.status_code == 409 and "Connect again" in answer.json()["detail"] and world.video()["privacy"] == "public"
    put("two"), take()
    assert approve(world, 0).status_code == 200 and world.tick(), "uploads go on"


def test_a_right_that_was_withdrawn_stops_only_this(world):  # noqa: F811
    _published(world)
    world.google.rights = OLD
    answer = act(world, "unpublish")
    page = world.page()["youtube"]
    assert answer.status_code == 409 and not page["can_manage"] and page["connected"] and not page["trouble"]


def test_connecting_again_keeps_what_is_planned(world):  # noqa: F811
    world.google.rights = OLD
    connect(world), put(), take()
    day = (datetime.now(timezone.utc) + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M")
    assert approve(world, at=day).status_code == 200
    before = world.video()
    world.google.rights = youtube.MANAGE_RIGHT + " " + OLD
    state, code = world.google.sign_in(world.boss.post(f"{ALL}/youtube/connect").json()["url"])
    assert come_back(world.boss, state=state, code=code) == "connected" and world.page()["youtube"]["can_manage"]
    assert world.video() == before and before["status"] == "scheduled"


@pytest.mark.parametrize("what", ["unpublish", "republish"])
def test_only_what_is_on_youtube_and_only_for_the_owner(world, what):  # noqa: F811
    connect(world), put(), take()
    assert act(world, what).status_code == 409
    video = world.video()["id"]
    assert world.ada.post(f"{ALL}/{video}/{what}").status_code == 403
    assert world.boss.post(f"{ALL}/nothing/{what}").status_code == 404


def test_a_video_deleted_on_youtube_cannot_be_taken_back(world):  # noqa: F811
    world.google.videos.pop(_published(world))
    assert act(world, "unpublish").status_code == 409 and world.video()["privacy"] == "gone"


def test_trouble_at_youtube_changes_nothing_here(world):  # noqa: F811
    _published(world)
    world.google.fail = [("/youtube/v3/videos", 503, "backendError")]
    assert act(world, "unpublish").status_code == 502 and world.video()["privacy"] == "public" and not world.video()["hidden"]


def test_followers_are_shown_and_stay_empty_when_hidden(world):  # noqa: F811
    connect(world)
    later()
    assert world.page()["youtube"]["subscribers"] == 12
    world.google.followers = {"subscriberCount": "13", "hiddenSubscriberCount": False}
    later(minutes=1)
    assert world.page()["youtube"]["subscribers"] == 12, "not asked again so soon"
    later(minutes=4)
    assert world.page()["youtube"]["subscribers"] == 13
    world.google.followers = {"hiddenSubscriberCount": True, "subscriberCount": "0"}
    later(minutes=9)
    assert world.page()["youtube"]["subscribers"] is None


def test_the_reason_for_rejecting_is_kept(world):  # noqa: F811
    put(), take()
    assert act(world, "reject", json={"reason": "  The start is boring\x00 "}).status_code == 200
    assert world.video()["status"] == "rejected" and world.video()["reject_reason"] == "The start is boring"
    act(world, "back")
    assert act(world, "reject").status_code == 200 and world.video()["reject_reason"] == "", "a reason is not required"


# ---- who was here today --------------------------------------------------------------------------


def test_today_counts_everybody_who_used_the_site_and_never_goes_down(env):  # noqa: F811
    _add_user("boss", role="owner"), _add_user("ada"), _add_user("old")
    boss, today = _login(env, "boss"), lambda: boss.get("/api/v7/admin/overview").json()["v7_users"]["active_today"]
    assert today() == 1
    ada = _login(env, "ada")
    assert today() == 2
    yesterday = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    # Signed in days ago and here again today: counts, although there was no new sign-in.
    v7_db.execute("UPDATE users SET last_login_at = ?, last_seen_at = ? WHERE username = 'ada'", (yesterday, yesterday))
    v7_db.execute("UPDATE sessions SET last_seen_at = ? WHERE user_id = (SELECT id FROM users WHERE username = 'ada')", (yesterday,))
    assert today() == 1
    assert ada.get("/api/v7/auth/me").status_code == 200
    for _ in range(50):
        if today() == 2:
            break
        time.sleep(0.05)
    assert today() == 2
    v7_db.execute("DELETE FROM sessions WHERE user_id = (SELECT id FROM users WHERE username = 'ada')")
    assert today() == 2, "signing out does not take somebody out of today"


@pytest.mark.parametrize("zone, hour", [("Europe/Istanbul", 21), ("UTC", 0), ("nonsense/../x", 0), (None, 0)])
def test_today_begins_at_midnight_where_the_owner_lives(zone, hour):
    start = datetime.fromisoformat(admin_routes._midnight(zone))
    assert (start.hour, start.minute) == (hour, 0) and timedelta(0) <= datetime.now(timezone.utc) - start < timedelta(days=1)


# ---- limits --------------------------------------------------------------------------------------


@pytest.mark.parametrize("own, general, limit", [
    (None, 10, 10), (None, 0, None), (0, 10, None), (3, 0, 3), (None, None, 5), (None, "", 5), (None, 250, 250), (None, -1, 5), (None, "7", 7),
])
def test_zero_is_no_limit(own, general, limit):
    assert limit_of(own, general, 5) == limit


def test_every_limit_accepts_zero_and_large_numbers(env):  # noqa: F811
    _add_user("boss", role="owner"), _add_user("ada")
    boss, ada = _login(env, "boss"), _login(env, "ada")
    keys = ("max_users_cap", "max_profiles_per_user", "max_push_devices_per_user", "max_nodes_per_user")
    save = lambda **v: boss.patch("/api/v7/admin/settings", json=v).status_code  # noqa: E731
    assert save(**dict.fromkeys(keys, 5000)) == 200 and save(**dict.fromkeys(keys, 0), default_min_rarity_score=0) == 200
    assert save(max_profiles_per_user=-1) == 422 and save(default_min_rarity_score=101) == 422
    assert all(v7_db.get_setting(key) == 0 for key in keys)
    add = lambda n: ada.post("/api/v7/me/profiles", json={"name": f"P{n}", "center_lat": 0.0, "center_lon": 0.0, "radius_km": 10}).status_code  # noqa: E731
    assert [add(n) for n in range(12)] == [201] * 12, "0 was quietly turned into 10 before"
    save(max_profiles_per_user=12)
    assert add(13) == 403
    v7_db.execute("UPDATE users SET max_profiles_override = 0 WHERE username = 'ada'")
    assert add(14) == 201, "0 for one person is no limit for this person"


def test_the_first_rarity_score_can_be_zero(env):  # noqa: F811
    from app.v7.auth_routes import _seed_user_defaults
    _add_user("ada")
    v7_db.set_settings({"default_min_rarity_score": 0})
    user = v7_db.fetch_one("SELECT id FROM users")["id"]
    v7_db.execute("DELETE FROM user_rarity_settings")
    asyncio.run(v7_db.awrite(lambda books: _seed_user_defaults(books, user, "UTC", utc_now_iso())))
    assert v7_db.fetch_one("SELECT min_rarity_score FROM user_rarity_settings")["min_rarity_score"] == 0
