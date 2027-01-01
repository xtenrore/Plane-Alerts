"""9.4.0: videos for the owner's YouTube channel. Nothing without an approval, nothing twice, no secret anywhere."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app.config import settings
from app.v7 import videos as desk, youtube
from app.v7.db import v7_db
from tests.pretend_google import SECRET, PretendGoogle, client_file
from tests.test_v88_accounts import _add_user, _login, env  # noqa: F401

HOME = "https://planes.example.org"
BACK = f"{HOME}/api/v7/admin/videos/youtube/callback"
ALL = "/api/v7/admin/videos"
MB = 1024 * 1024


@pytest.fixture()
def world(env, monkeypatch, caplog):  # noqa: F811
    google = PretendGoogle()
    http = httpx.AsyncClient(transport=google.transport())

    async def client():
        return http

    told = []

    async def tell(title, words, path):
        told.append((title, words))

    monkeypatch.setattr(youtube, "get_http_client", client)
    monkeypatch.setattr(youtube, "PIECE", 256 * 1024)
    monkeypatch.setattr(desk, "tell_owners", tell)
    monkeypatch.setattr(desk, "_SETTLED_S", 0.0)
    monkeypatch.setattr(desk, "_open", None)
    monkeypatch.setattr(settings, "v7_public_base_url", HOME)
    monkeypatch.setattr(settings, "v7_videos", "on")
    desk._waiting.clear()
    caplog.set_level(logging.DEBUG)
    _add_user("boss", role="owner"), _add_user("ada")
    v7_db.execute("UPDATE users SET timezone = 'Europe/Istanbul' WHERE username = 'boss'")
    boss = _login(env, "boss")
    out = SimpleNamespace(google=google, boss=boss, ada=_login(env, "ada"), env=env, told=told)
    out.page = lambda: boss.get(ALL).json()
    out.video = lambda n=0: out.page()["videos"][n]
    out.tick = lambda **later: asyncio.run(desk.publish_next(datetime.now(timezone.utc) + timedelta(**later)))
    yield out
    # Whatever happened: no secret in a log or on the page.
    seen = caplog.text + json.dumps(out.page())
    for word in (SECRET, "-secret", "upload_id="):
        assert word not in "\n".join(line for line in seen.splitlines() if "testserver" not in line), word


def put(name="one", size=600 * 1024, cover=False, **words):
    folder = desk.inbox()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.json").write_text(json.dumps({"title": f"Title {name}", "description": "What flew over me?", "tags": ["planes"], "order": 1, **words}))
    if cover:
        (folder / f"{name}.jpg").write_bytes(b"\xff\xd8\xff\xe0picture")
    (folder / f"{name}.mp4").write_bytes(b"\0\0\0\x18ftypisom" + os.urandom(size - 12))


def take():
    return asyncio.run(desk.take_in())


def connect(world, client=None):
    client = client or world.boss
    assert client.post(f"{ALL}/youtube/file", json={"text": client_file(BACK)}).status_code == 200
    state, code = world.google.sign_in(client.post(f"{ALL}/youtube/connect").json()["url"])
    return come_back(client, state=state, code=code)


def come_back(client, **query):
    answer = client.get(f"{ALL}/youtube/callback", params=query, follow_redirects=False)
    assert answer.status_code == 303 and answer.headers["location"].startswith(f"{HOME}/admin-v7?tab=videos&youtube=")
    return parse_qs(urlsplit(answer.headers["location"]).query)["youtube"][0]


def approve(world, n=0, at=None):
    video = world.video(n)
    return world.boss.post(f"{ALL}/{video['id']}/approve", json={"rev": video["rev"], "at": at})


# ---- the connection ------------------------------------------------------------------------------


def test_connecting_shows_the_channel_and_keeps_every_secret_encrypted(world):
    page = world.page()["youtube"]
    assert page["redirect_address"] == BACK and not page["connected"] and not page["has_file"]
    assert connect(world) == "connected"
    page = world.page()["youtube"]
    assert page["connected"] and page["channel"] == "Plane Alerts" and not page["address_missing"]
    saved = json.dumps(v7_db.fetch_all("SELECT * FROM youtube_account"))
    assert SECRET not in saved and "refresh-" not in saved and "v7enc:1:" in saved
    assert not v7_db.fetch_all("SELECT * FROM youtube_signins")


@pytest.mark.parametrize("text, words", [
    ("not json", "not the file"), ('{"installed": {}}', "Desktop app"), ('{"type": "service_account"}', "service account"), ("[]", "not the file"), ('{"web": {"client_id": "x", "client_secret": "y"}}', "not the file"),
    (json.dumps({"web": {"client_id": "12345-a.apps.googleusercontent.com"}}), "only once"),
])
def test_a_wrong_file_is_explained(world, text, words):
    answer = world.boss.post(f"{ALL}/youtube/file", json={"text": text})
    assert answer.status_code == 422 and words in answer.json()["detail"]


def test_a_file_without_our_address_is_noticed(world):
    world.boss.post(f"{ALL}/youtube/file", json={"text": client_file("https://other.example/back")})
    assert world.page()["youtube"]["address_missing"]


def test_the_state_is_checked_belongs_to_the_session_and_works_once(world):
    world.boss.post(f"{ALL}/youtube/file", json={"text": client_file(BACK)})
    start = lambda: world.google.sign_in(world.boss.post(f"{ALL}/youtube/connect").json()["url"])  # noqa: E731
    _, code = start()
    assert come_back(world.boss, state="x" * 43, code=code) == "expired" and come_back(world.boss, code=code) == "expired"
    state, code = start()
    other = _login(world.env, "boss")  # the same person in another browser
    assert come_back(other, state=state, code=code) == "expired"
    assert come_back(world.boss, state=state, code=code) == "expired", "a state that was shown to somebody else is burnt"
    state, code = start()
    assert world.ada.get(f"{ALL}/youtube/callback", params={"state": state, "code": code}, follow_redirects=False).status_code == 403
    state, code = start()
    v7_db.execute("UPDATE youtube_signins SET expires_at = ?", ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),))
    assert come_back(world.boss, state=state, code=code) == "expired"
    state, code = start()
    assert come_back(world.boss, state=state, error="access_denied") == "cancelled" and come_back(world.boss, state=state, code=code) == "expired"
    assert not world.page()["youtube"]["connected"]
    state, code = start()
    assert come_back(world.boss, state=state, code=code) == "connected" and come_back(world.boss, state=state, code=code) == "expired"


def test_missing_rights_a_missing_channel_and_a_part_that_is_off_are_told_apart(world):
    world.google.rights = youtube.READ_RIGHT
    assert connect(world) == "rights" and world.google.revoked and not world.google.refresh
    world.google.rights = f"{youtube.READ_RIGHT} {youtube.UPLOAD_RIGHT}"
    world.google.channel, keep = None, world.google.channel
    assert connect(world) == "nochannel"
    world.google.channel = keep
    world.google.fail = [("/youtube/v3/channels", 403, "accessNotConfigured")]
    assert connect(world) == "setup" and not world.google.refresh
    assert connect(world) == "connected" and "permission" in world.page()["youtube"]["figures_note"]


def test_disconnect_forgets_the_token_here_and_at_google(world):
    connect(world)
    assert world.boss.delete(f"{ALL}/youtube/file").status_code == 409
    assert world.boss.post(f"{ALL}/youtube/file", json={"text": client_file(BACK)}).status_code == 409
    assert world.boss.post(f"{ALL}/youtube/disconnect").status_code == 200
    assert not world.google.refresh and not world.page()["youtube"]["connected"]
    assert v7_db.fetch_one("SELECT token_encrypted FROM youtube_account")["token_encrypted"] == ""
    assert world.boss.delete(f"{ALL}/youtube/file").status_code == 200 and not world.page()["youtube"]["has_file"]


@pytest.mark.parametrize("home, fine", [("", False), ("http://192.168.1.5:8000", False), ("https://1.2.3.4", False), ("http://planes.example.org", False), ("http://localhost:8000", True), ("https://planes.example.org", True)])
def test_addresses_that_google_would_refuse_are_named_before(world, monkeypatch, home, fine):
    monkeypatch.setattr(settings, "v7_public_base_url", home)
    world.boss.post(f"{ALL}/youtube/file", json={"text": client_file(BACK)})
    assert (world.page()["youtube"]["address_problem"] == "") is fine
    assert world.boss.post(f"{ALL}/youtube/connect").status_code == (200 if fine else 409)


def test_only_administrators_and_only_with_the_csrf_header(world):
    put(), take()
    video = world.video()["id"]
    asks = [("GET", ""), ("POST", "/youtube/file"), ("DELETE", "/youtube/file"), ("POST", "/youtube/connect"), ("POST", "/youtube/disconnect"), ("POST", "/youtube/go-on"), ("POST", "/approve-all"), ("PATCH", f"/{video}"), ("DELETE", f"/{video}"),
            ("GET", f"/{video}/file"), ("GET", f"/{video}/cover"), *(("POST", f"/{video}/{what}") for what in ("approve", "reject", "back", "retry", "unpublish", "republish"))]
    from tests.test_v88_accounts import _client

    stranger = _client(world.env, "203.0.113.99")
    csrf = world.boss.headers.pop("x-csrf-token")
    for method, path in asks:
        assert stranger.request(method, ALL + path, json={}).status_code == 401, path
        assert world.ada.request(method, ALL + path, json={}).status_code == 403, path
        if method != "GET":
            assert world.boss.request(method, ALL + path, json={}).status_code == 403, path
    world.boss.headers["x-csrf-token"] = csrf
    # Every address of this page is in the list above.
    known = {(method, path.replace(video, "{video_id}")) for method, path in asks} | {("GET", "/youtube/callback")}
    assert {(next(iter(route.methods)), route.path.removeprefix("/admin/videos")) for route in desk.router.routes} == known


def test_it_is_off_at_home_and_on_for_a_hosted_server(world, monkeypatch):
    monkeypatch.setattr(settings, "v7_videos", "auto")
    monkeypatch.setattr(settings, "v7_exposure_mode", "lan_only")
    assert world.page() == {"enabled": False}
    assert world.boss.post(f"{ALL}/youtube/connect").status_code == 404
    v7_db.set_settings({"exposure_mode": "hosted"})
    assert world.page()["enabled"]
    monkeypatch.setattr(settings, "v7_videos", "off")
    assert world.page() == {"enabled": False}


# ---- the folder ----------------------------------------------------------------------------------


def test_a_new_video_becomes_a_draft_and_can_be_watched_in_parts(world):
    put(cover=True)
    whole = (desk.inbox() / "one.mp4").read_bytes()
    assert take() == 1 and list(desk.inbox().iterdir()) == []
    video = world.video()
    assert (video["status"], video["title"], video["tags"], video["problem"]) == ("draft", "Title one", ["planes"], "")
    part = world.boss.get(f"{ALL}/{video['id']}/file", headers={"Range": "bytes=100-199"})
    assert part.status_code == 206 and part.content == whole[100:200] and part.headers["content-range"] == f"bytes 100-199/{len(whole)}" and part.headers["content-type"] == "video/mp4"
    assert world.boss.get(f"{ALL}/{video['id']}/file").content == whole
    assert world.boss.get(f"{ALL}/{video['id']}/cover").content.startswith(b"\xff\xd8\xff")
    assert take() == 0 and len(world.page()["videos"]) == 1


def test_tricks_with_names_and_links_get_nothing_out(world, tmp_path):
    secret = tmp_path / "private.mp4"
    secret.write_bytes(b"\0\0\0\x18ftypisom private")
    put()
    folder = desk.inbox()
    (folder / "link.mp4").symlink_to(secret)
    (folder / "link.json").write_text("{}")
    put("words"), (folder / "words.json").unlink(), (folder / "words.json").symlink_to(secret)
    for name in ("..evil.mp4", ".hidden.mp4", "a\nb.mp4", "ümlaut.mp4", "two;rm.mp4"):
        (folder / name).write_bytes(b"\0\0\0\x18ftypisom")
    (folder / "dir.mp4").mkdir()
    put("text"), (folder / "text.mp4").write_bytes(b"<html>not a video")
    put("broken"), (folder / "broken.json").write_text('{"title": ')
    put("list"), (folder / "list.json").write_text("[1]")
    assert take() == 1 and len(world.page()["waiting"]) == 11
    assert secret.exists()
    for wrong in ("..%2F..%2Fv7.db", "%2Fetc%2Fpasswd", "....//"):
        assert world.boss.get(f"{ALL}/{wrong}/file").status_code == 404
    v7_db.execute("UPDATE videos SET file = '../../v7.db'")
    assert world.boss.get(f"{ALL}/{world.video()['id']}/file").status_code == 404


def test_a_file_that_is_still_being_copied_waits(world, monkeypatch):
    monkeypatch.setattr(desk, "_SETTLED_S", 60.0)
    put()
    assert take() == 0 and "copied" in world.page()["waiting"][0]["why"]


def test_two_gigabytes_are_the_most(world, monkeypatch):
    monkeypatch.setattr(desk, "MOST_BYTES", 1 * MB)
    put(), take(), put("two"), take()
    page = world.page()
    assert len(page["videos"]) == 1 and "No room" in page["waiting"][0]["why"]
    assert world.boss.post(f"{ALL}/{world.video()['id']}/reject").status_code == 200
    assert world.boss.delete(f"{ALL}/{world.video()['id']}").status_code == 200
    assert take() == 1 and world.video()["title"] == "Title two" and len(list(desk._library().iterdir())) == 1


def test_a_new_version_needs_a_new_approval(world):
    connect(world), put(), take(), approve(world)
    old = world.video()
    put(title="Other title"), take()
    new = world.video()
    assert (new["id"], new["status"], new["title"]) == (old["id"], "draft", "Other title") and "Approve it again" in new["note"]
    assert not world.tick() and not world.google.videos
    assert world.boss.post(f"{ALL}/{old['id']}/approve", json={"rev": old["rev"]}).status_code == 409, "approved is only what was seen"
    assert len(list(desk._library().iterdir())) == 1


def test_a_stop_between_saving_and_tidying_makes_no_second_draft(world, monkeypatch):
    put()
    monkeypatch.setattr(desk, "_drop", lambda *_: None)
    take()
    monkeypatch.undo()
    monkeypatch.setattr(desk, "_SETTLED_S", 0.0), monkeypatch.setattr(settings, "v7_videos", "on")
    assert take() == 0 and len(v7_db.fetch_all("SELECT * FROM videos")) == 1 and list(desk.inbox().iterdir()) == []


# ---- approving -----------------------------------------------------------------------------------


def test_nothing_is_uploaded_without_an_approval(world):
    connect(world), put(), put("two"), take()
    world.boss.post(f"{ALL}/{world.video(1)['id']}/reject")
    assert not world.tick(days=400) and not world.google.sessions


def test_approving_twice_publishes_once(world):
    connect(world), put(), take()
    video = world.video()
    second = _login(world.env, "boss")
    answers = [client.post(f"{ALL}/{video['id']}/approve", json={"rev": video["rev"]}).status_code for client in (world.boss, second, world.boss)]
    assert answers == [200, 409, 409]
    assert world.tick() and not world.tick() and len(world.google.videos) == 1
    assert world.boss.post(f"{ALL}/{video['id']}/approve", json={"rev": video["rev"]}).status_code == 409
    assert world.boss.post(f"{ALL}/{video['id']}/retry").status_code == 409


async def test_two_loops_at_the_same_moment_publish_once(world):
    from app.v7.security import secret_vault

    world.google.refresh.add("refresh-x-secret")
    v7_db.execute("INSERT INTO youtube_account (id, client_encrypted, token_encrypted) VALUES (1, ?, ?)", (secret_vault.encrypt_dict({"id": "1234567890-abcdef.apps.googleusercontent.com", "secret": SECRET}, aad="youtube:client"), secret_vault.encrypt_text("refresh-x-secret", aad="youtube:token")))
    put()
    await desk.take_in()
    v7_db.execute("UPDATE videos SET status = 'approved'")
    await asyncio.gather(*(desk.publish_next() for _ in range(4)))
    await desk.publish_next()
    assert len(world.google.videos) == 1 and v7_db.fetch_one("SELECT status FROM videos")["status"] == "published"


def test_text_can_be_changed_and_is_checked(world):
    put(title="x" * 101), take()
    video = world.video()
    assert "101" in video["problem"] and approve(world).status_code == 422
    change = lambda **words: world.boss.patch(f"{ALL}/{video['id']}", json={"rev": world.video()["rev"], "title": "Good", "description": "", "tags": [], **words})  # noqa: E731
    assert change(title=" ").status_code == 422 and change(title="a <b>").status_code == 422 and change(description="ü" * 2501).status_code == 422 and change(tags=["long tag"] * 1 + [f"tag number {n}" for n in range(60)]).status_code == 422
    assert change(title="Good title", tags=["#jets", "jets", " a380 "]).status_code == 200
    assert (world.video()["title"], world.video()["tags"]) == ("Good title", ["jets", "a380"])
    assert world.boss.patch(f"{ALL}/{video['id']}", json={"rev": 1, "title": "From an old tab"}).status_code == 409
    connect(world), approve(world), world.tick()
    assert next(iter(world.google.videos.values()))["snippet"]["title"] == "Good title"


def test_approve_all_plans_one_a_day_in_the_owners_time(world):
    connect(world)
    for n, name in enumerate(("c", "a", "b")):
        put(name, order=n)
    put("bad", title="<", order=0), take()
    seen = [{"id": v["id"], "rev": v["rev"]} for v in world.page()["videos"]]
    put("late"), take()
    first = datetime.now(timezone.utc).date() + timedelta(days=2)
    world.boss.post(f"{ALL}/{next(v['id'] for v in world.page()['videos'] if v['name'] == 'late')}/approve", json={"rev": 1, "at": f"{first + timedelta(days=1)}T09:00"})
    answer = world.boss.post(f"{ALL}/approve-all", json={"videos": seen, "day": first.isoformat(), "time": "18:30"})
    assert answer.json() == {"ok": True, "approved": 3, "left_out": 1}
    plan = {v["name"]: v["publish_at"] for v in world.page()["videos"] if v["status"] == "scheduled"}
    assert [plan[name] for name in ("c", "late", "a", "b")] == [f"{first + timedelta(days=n)}T{time}:00+00:00" for n, time in ((0, "15:30"), (1, "06:00"), (2, "15:30"), (3, "15:30"))]
    assert world.boss.post(f"{ALL}/approve-all", json={"videos": seen, "day": first.isoformat(), "time": "18:30"}).json()["approved"] == 0
    assert world.page()["next_day"] == (first + timedelta(days=4)).isoformat()
    assert not world.tick(days=1) and world.tick(days=3) and next(iter(world.google.videos.values()))["snippet"]["title"] == "Title c"


@pytest.mark.parametrize("at", ["2020-01-01T10:00", "2999-01-01T10:00", "2027-02-30T10:00"])
def test_a_time_that_makes_no_sense_is_refused(world, at):
    put(), take()
    assert approve(world, at=at).status_code == 422 and world.video()["status"] == "draft"


def test_taken_back_before_its_time_it_stays_here(world):
    connect(world), put(), take()
    approve(world, at=(datetime.now(timezone.utc) + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M"))
    assert world.boss.post(f"{ALL}/{world.video()['id']}/back").status_code == 200 and world.video()["status"] == "draft"
    assert not world.tick(days=3)


def test_missed_days_are_not_made_up_all_at_once(world):
    connect(world)
    for name in "abc":
        put(name)
    take()
    now = datetime.now(timezone.utc)
    for days, row in enumerate(v7_db.fetch_all("SELECT id FROM videos ORDER BY name")):
        v7_db.execute("UPDATE videos SET status = 'scheduled', publish_at = ? WHERE id = ?", ((now - timedelta(days=5 - days)).isoformat(), row["id"]))
    assert world.tick() and not world.tick() and not world.tick(hours=10) and world.tick(hours=21)
    assert [v["snippet"]["title"] for v in world.google.videos.values()] == ["Title a", "Title b"]


# ---- uploading -----------------------------------------------------------------------------------


def test_the_file_arrives_whole_and_the_page_shows_the_embed(world):
    connect(world), put(size=1 * MB + 77), take()
    whole = next(desk._library().iterdir()).read_bytes()
    approve(world), world.tick()
    video = world.video()
    assert world.google.videos[video["youtube_id"]]["data"] == whole and (video["status"], video["privacy"], video["sent_pct"]) == ("published", "public", None)
    assert sum(path == "/token" for _, path in world.google.asked) == 2, "one pass is used for the whole upload"


def test_an_interrupted_upload_goes_on_where_it_stopped(world):
    connect(world), put(size=1 * MB + 5), take(), approve(world)
    world.google.break_after = 2
    world.tick()
    assert world.video()["status"] == "uploading" and "by itself" in world.video()["note"] and not world.tick()
    assert world.boss.post(f"{ALL}/{world.video()['id']}/reject").status_code == 409
    world.google.break_after, desk._open = None, None  # as after a restart
    assert world.tick(minutes=1) and len(world.google.sessions) == 1 and len(world.google.videos) == 1 and world.video()["status"] == "published"


def test_pieces_that_arrive_only_in_part_are_completed(world):
    connect(world), put(size=700 * 1024), take(), approve(world)
    world.google.take_at_most = 256 * 1024 - 100

    asked = youtube.PIECE
    assert asked == 256 * 1024
    world.tick()
    assert len(world.google.videos) == 1


def test_a_stop_after_the_last_piece_makes_no_second_video(world):
    connect(world), put(), take(), approve(world)
    world.google.lose_last_answer = True
    world.tick()
    assert world.video()["status"] == "uploading" and len(world.google.videos) == 1
    world.tick(minutes=1)
    assert world.video()["status"] == "published" and len(world.google.videos) == 1


def test_killed_in_the_middle_it_continues_after_the_restart(world, monkeypatch):
    connect(world), put(size=1 * MB), take(), approve(world)
    real, count = youtube.YouTube.send, [0]

    async def dies(self, *a):
        count[0] += 1
        if count[0] == 3:
            raise asyncio.CancelledError
        return await real(self, *a)

    monkeypatch.setattr(youtube.YouTube, "send", dies)
    with pytest.raises(asyncio.CancelledError):
        world.tick()
    monkeypatch.setattr(youtube.YouTube, "send", real)
    desk._open = None
    assert world.video()["status"] == "uploading"
    assert world.tick() and len(world.google.sessions) == 1 and len(world.google.videos) == 1


@pytest.mark.parametrize("arrived", [True, False])
def test_when_the_upload_address_ran_out_youtube_is_asked_first(world, arrived):
    connect(world), put(), take(), approve(world)
    if arrived:
        world.google.lose_last_answer = True
    else:
        world.google.break_after = 2  # the third and last piece never arrives
    world.tick()
    world.google.sessions.clear()
    world.google.break_after = None
    world.tick(minutes=1)
    if arrived:
        assert world.video()["status"] == "published" and len(world.google.videos) == 1
        return
    video = world.video()
    assert video["status"] == "failed" and "Look at your channel" in video["note"] and video["fixed"] and world.told
    assert world.boss.patch(f"{ALL}/{video['id']}", json={"rev": video["rev"], "title": "Other"}).status_code == 409
    assert world.boss.post(f"{ALL}/{video['id']}/retry").status_code == 200
    world.tick()
    assert world.video()["status"] == "published" and len(world.google.videos) == 1


def test_an_address_that_ran_out_early_simply_starts_again(world):
    connect(world), put(size=1 * MB), take(), approve(world)
    world.google.break_after = 1
    world.tick()
    world.google.sessions.clear()
    world.google.break_after = None
    world.tick(minutes=1)
    assert world.video()["status"] == "published" and len(world.google.videos) == 1


def test_a_file_that_changed_on_the_disk_is_not_published(world):
    connect(world), put(), take(), approve(world)
    file = next(desk._library().iterdir())
    os.utime(file, ns=(1, 1))
    world.tick()
    assert world.video()["status"] == "failed" and "changed" in world.video()["note"] and not world.google.sessions
    file.unlink()
    world.boss.post(f"{ALL}/{world.video()['id']}/retry"), world.tick()
    assert "missing" in world.video()["note"]


def test_a_withdrawn_permission_stops_everything_until_the_owner_connects_again(world):
    connect(world), put(), take(), approve(world)
    world.google.refresh.clear(), world.google.passes.clear()
    world.tick(), world.tick()
    page = world.page()
    assert page["videos"][0]["status"] == "approved" and "Connect YouTube again" in page["youtube"]["trouble"] and len(world.told) == 1
    state, code = world.google.sign_in(world.boss.post(f"{ALL}/youtube/connect").json()["url"])
    assert come_back(world.boss, state=state, code=code) == "connected" and world.tick() and world.video()["status"] == "published"


def test_a_pass_that_ends_early_is_replaced(world):
    connect(world), put(), take(), approve(world)
    world.google.passes.clear()
    world.tick()
    assert world.video()["status"] == "published" and not world.told


def test_a_used_up_allowance_waits_for_the_next_day(world):
    connect(world), put(), take(), approve(world)
    world.google.fail = [("/upload/", 403, "quotaExceeded")]
    world.tick()
    page = world.page()
    assert page["videos"][0]["status"] == "approved" and "today" in page["youtube"]["pause_why"] and page["youtube"]["paused_until"]
    assert not world.tick() and world.tick(hours=26) and world.video()["status"] == "published"


def test_a_channel_limit_waits_and_the_owner_can_go_on(world):
    connect(world), put(), take(), approve(world)
    world.google.fail = [("/upload/", 400, "uploadLimitExceeded")]
    world.tick()
    assert not world.tick() and world.boss.post(f"{ALL}/youtube/go-on").status_code == 200 and world.tick()


def test_a_refusal_says_why_and_can_be_tried_again(world):
    connect(world), put(), take(), approve(world)
    world.google.fail = [("/upload/", 400, "invalidTitle")]
    world.tick()
    video = world.video()
    assert video["status"] == "failed" and "title" in video["note"] and "Title one" in world.told[0][1]
    assert world.boss.patch(f"{ALL}/{video['id']}", json={"rev": video["rev"], "title": "Better"}).status_code == 200
    world.boss.post(f"{ALL}/{video['id']}/retry"), world.tick()
    assert world.video()["status"] == "published"


def test_a_problem_that_passes_is_tried_again_for_a_day_and_then_given_up(world):
    connect(world), put(), take(), approve(world)
    world.google.fail = [("/upload/", 503, "backendError")] * 40
    for n in range(40):
        world.tick(hours=2 * n)
    assert world.video()["status"] == "failed" and len(world.google.fail) == 40 - desk._MOST_TRIES and len(world.told) == 1


def test_a_private_lock_is_noticed_and_stops_the_others(world):
    connect(world), put(), put("two"), take(), approve(world), approve(world, 1)
    world.google.privacy = "private"
    world.tick()
    page = world.page()
    assert "private" in page["youtube"]["locked"] and "Studio" in page["youtube"]["locked"] and not world.tick() and len(world.told) == 1
    one = next(v for v in page["videos"] if v["status"] == "published")
    assert one["privacy"] == "private"
    world.google.videos[one["youtube_id"]]["status"]["privacyStatus"] = "public"
    world.google.privacy = "public"
    asyncio.run(desk.look_after())
    assert not world.page()["youtube"]["locked"] and world.tick()


def test_a_lock_that_comes_a_little_later_is_noticed_too(world):
    connect(world), put(), take(), approve(world), world.tick()
    world.google.videos[world.video()["youtube_id"]]["status"]["privacyStatus"] = "private"
    asyncio.run(desk.look_after())
    assert world.page()["youtube"]["locked"]


# ---- afterwards ----------------------------------------------------------------------------------


def _published(world, **more):
    connect(world), put(**more), take(), approve(world), world.tick()
    return world.video()["youtube_id"]


def test_figures_and_the_cover_follow(world):
    video = _published(world, cover=True)
    asyncio.run(desk.look_after())
    assert not world.google.covers, "YouTube takes a cover only when the video is ready"
    world.google.videos[video]["status"]["uploadStatus"] = "processed"
    asyncio.run(desk.look_after(datetime.now(timezone.utc) + timedelta(minutes=5)))
    assert world.google.covers[video].startswith(b"\xff\xd8\xff") and (world.video()["views"], world.video()["likes"]) == (1204, 88)
    asyncio.run(desk.look_after(datetime.now(timezone.utc) + timedelta(days=2)))
    assert world.video()["watched_pct"] == 61.4


def test_a_missing_figure_never_stops_uploads(world):
    _published(world)
    world.google.fail = [("youtubeanalytics", 403, "accessNotConfigured")]
    asyncio.run(desk.look_after(datetime.now(timezone.utc) + timedelta(days=2)))
    page = world.page()["youtube"]
    assert "Analytics" in page["figures_note"] and not page["paused_until"] and not world.told


@pytest.mark.parametrize("state, words", [({"uploadStatus": "rejected", "rejectionReason": "copyright"}, "copyright"), ({"uploadStatus": "failed", "failureReason": "codec"}, "normal MP4")])
def test_a_refusal_after_the_upload_is_shown(world, state, words):
    video = _published(world)
    world.google.videos[video]["status"].update(state)
    asyncio.run(desk.look_after())
    assert world.video()["status"] == "failed" and words in world.video()["note"]


def test_our_copy_goes_after_30_days_and_only_when_it_is_public(world):
    video = _published(world, cover=True)
    state, later = world.google.videos[video]["status"], lambda days: asyncio.run(desk.tidy_files(datetime.now(timezone.utc) + timedelta(days=days)))
    state["uploadStatus"] = "processed"
    assert later(29) == 0
    state["privacyStatus"] = "private"
    assert later(31) == 0 and world.video()["has_file"]
    state["privacyStatus"], state["uploadStatus"] = "public", "uploaded"
    assert later(31) == 0
    gone = world.google.videos.pop(video)
    assert later(31) == 0
    world.google.videos[video] = gone
    world.google.fail = [("/youtube/v3/videos", 500, "backendError")]
    with pytest.raises(youtube.Trouble):
        later(31)
    assert world.video()["has_file"]
    state["uploadStatus"] = "processed"
    assert later(31) == 1 and list(desk._library().iterdir()) == [] and not world.video()["has_file"] and world.page()["used_bytes"] == 0
    assert world.boss.get(f"{ALL}/{world.video()['id']}/file").status_code == 404


def test_a_video_deleted_on_youtube_is_marked_and_not_uploaded_again(world):
    video = _published(world)
    del world.google.videos[video]
    asyncio.run(desk.look_after())
    assert world.video()["privacy"] == "public", "a new one can be missing for a moment"
    asyncio.run(desk.look_after(datetime.now(timezone.utc) + timedelta(hours=1)))
    assert world.video()["privacy"] == "gone" and not world.tick() and not world.google.videos


async def test_one_round_survives_every_step_that_fails(world, monkeypatch):
    done = []

    async def breaks():
        raise ValueError("https://www.googleapis.com/upload?upload_id=secret")

    async def works():
        done.append(1)

    monkeypatch.setattr(desk, "take_in", breaks), monkeypatch.setattr(desk, "publish_next", breaks), monkeypatch.setattr(desk, "look_after", works)
    await desk.videos_round()
    assert done == [1]


def test_the_web_servers_log_does_not_keep_the_code_of_a_sign_in(world, caplog):
    logging.getLogger("uvicorn.access").warning('%s - "%s %s HTTP/%s" %d', "1.2.3.4", "GET", "/api/v7/admin/videos/youtube/callback?state=abc&code=4%2Fxyz", "1.1", 303)
    assert "callback" in caplog.text and "xyz" not in caplog.text
