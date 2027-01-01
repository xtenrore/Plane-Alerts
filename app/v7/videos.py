"""Videos for the owner's YouTube channel: from a folder on this server, past the owner's eyes, to YouTube.

A video is taken over from the folder as a draft and only leaves this server after an administrator approved exactly that
file with exactly that text (`rev`). One loop publishes, one video at a time. It never uploads twice: the address of a
running upload is saved before the first byte goes out, "the last piece is on its way" is saved before the last one, and
after any interruption YouTube is asked what it has before anything is sent.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import errno
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import time
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from app.config import settings
from app.recovery import caretaker
from app.v7 import youtube
from app.v7.db import OneConnection, utc_now_iso, v7_db
from app.v7.frontend_routes import configured_address
from app.v7.requests_desk import tell_owners
from app.v7.security import AuthContext, get_optional_auth, require_admin, require_admin_csrf, secret_vault, sha256_hex
from app.v7.youtube import Trouble, YouTube

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/admin/videos", tags=["v7-admin-videos"])

PART = "v7-videos"
MOST_BYTES = 2 * 1024**3
KEEP_DAYS = 30
MOST_TITLE, MOST_TEXT, MOST_TAGS = 100, 5000, 500  # what YouTube takes
_MOST_ABOUT, _MOST_COVER, _MOST_LOOKED_AT = 64 * 1024, 2 * 1024 * 1024, 200
_ROUND_S = 20.0
_SETTLED_S = 10.0  # a file that changed later than this is still being copied
_SIGN_IN_LASTS = timedelta(minutes=10)
_MOST_TRIES = 30  # with the growing pauses about a day
_LATE = timedelta(hours=6)
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,99}")
_PATH = "/admin-v7?tab=videos"
_CLIENT, _TOKEN = "youtube:client", "youtube:token"
_NOT_SURE = "The connection broke at the very end, and YouTube does not say if the video arrived. Look at your channel first. If it is not there, press Try again."
_LOCKED = "YouTube made the last video private instead of public. The others wait. Open YouTube Studio, set the video to Public, and look for a message there."


class _NoSignInCodes(logging.Filter):
    """The web server writes down every address it was asked for. This one holds the code of a sign-in."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(part.split("?")[0] if isinstance(part, str) and "/youtube/callback?" in part else part for part in record.args)
        return True


logging.getLogger("uvicorn.access").addFilter(_NoSignInCodes())


class ClientFile(BaseModel):
    text: str = Field(..., min_length=2, max_length=64 * 1024)


class Words(BaseModel):
    rev: int
    title: str = Field(..., max_length=300)
    description: str = Field(default="", max_length=10_000)
    tags: list[str] = Field(default_factory=list, max_length=100)


class Approval(BaseModel):
    rev: int
    at: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$")  # in the owner's time zone


class Rejection(BaseModel):
    reason: str = Field(default="", max_length=1000)


class Seen(BaseModel):
    id: str = Field(..., max_length=64)
    rev: int


class ApproveAll(BaseModel):
    videos: list[Seen] = Field(..., min_length=1, max_length=300)
    day: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")
    time: str = Field(..., pattern=r"^([01]\d|2[0-3]):[0-5]\d$")


# ---- where things are ----------------------------------------------------------------------------


async def enabled() -> bool:
    """On for the server that is open to the internet. Everybody else has to switch it on."""
    wish = settings.v7_videos.strip().lower()
    if wish in {"on", "off"}:
        return wish == "on"
    return "hosted" in (settings.v7_exposure_mode.strip().lower(), str(await v7_db.aget_setting("exposure_mode", "")).lower())


async def _switched_on() -> None:
    if not await enabled():
        raise HTTPException(status_code=404, detail="Videos are switched off on this server.")


def _library() -> Path:
    return v7_db.path.parent / "videos" / "library"


def inbox() -> Path:
    own = settings.v7_videos_inbox.strip()
    return Path(own).expanduser() if own else v7_db.path.parent / "videos" / "inbox"


def _kept(file: str) -> Path:
    """Names in the library are made here and never come from outside."""
    if not re.fullmatch(r"[0-9a-f]{32}\.(mp4|jpg)", file):
        raise HTTPException(status_code=404, detail="This file is not here any more.")
    return _library() / file


def redirect_address() -> tuple[str, str]:
    """Where Google sends the owner back to, and what is wrong with it. This is the address of the website. Where the
    server has an address of its own, the website passes everything under /api on to it."""
    home = configured_address()
    parts = urlsplit(home)
    host = parts.hostname or ""
    if not home:
        return "", "This server does not know its own address. Set V7_PUBLIC_BASE_URL, for example https://planes.example.com, and restart it."
    address = f"{home}/api/v7{router.prefix}/youtube/callback"
    if host in {"localhost", "127.0.0.1"}:
        return address, ""
    if parts.scheme != "https" or "." not in host or re.fullmatch(r"[\d.]+", host):
        return address, "Google only accepts an address that starts with https:// and has a name, not a number. Change V7_PUBLIC_BASE_URL."
    return address, ""


# ---- from the folder to a draft ------------------------------------------------------------------


@dataclass(slots=True)
class _Found:
    name: str
    size: int
    mtime_ns: int
    title: str
    description: str
    tags: list[str]
    place: float
    cover: bytes

    @property
    def file(self) -> str:
        return hashlib.sha256(f"{self.name}|{self.size}|{self.mtime_ns}".encode()).hexdigest()[:32] + ".mp4"


_waiting: list[dict[str, str]] = []  # what lies in the folder and cannot be taken over, and why


def _read_small(path: Path, most: int) -> bytes | None:
    """A normal file of this size at most. Links are not followed."""
    try:
        handle = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    except OSError:
        return None
    with os.fdopen(handle, "rb") as file:
        about = os.fstat(file.fileno())
        return file.read(most + 1) if stat.S_ISREG(about.st_mode) and about.st_size <= most else None


def _words_in(raw: bytes, name: str) -> tuple[str, str, list[str], float]:
    data = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError
    tags = data.get("tags") or []
    tags = tags.split(",") if isinstance(tags, str) else tags if isinstance(tags, list) else []
    place = data.get("order")
    title, description = (_clean(data.get(key)) for key in ("title", "description"))
    return title.replace("\n", " ") or name, description, _tidy_tags(tags), float(place) if isinstance(place, (int, float)) and abs(place) < 1e9 else 1e9


def _clean(value: Any) -> str:
    text = str(value or "").encode("utf-8", "ignore").decode("utf-8")
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", text.replace("\r\n", "\n")).strip()[:10_000]


def _tidy_tags(tags: list[Any]) -> list[str]:
    return list(dict.fromkeys(t for t in (_clean(tag).replace("\n", " ").lstrip("#")[:200] for tag in tags[:100]) if t))


def _problem(title: str, description: str, tags: list[str]) -> str:
    """Why YouTube would refuse the text."""
    if not title.strip():
        return "The title is missing."
    if len(title) > MOST_TITLE:
        return f"The title has {len(title)} characters. YouTube takes {MOST_TITLE}."
    if len(description.encode("utf-8")) > MOST_TEXT:
        return f"The description is too long. YouTube takes {MOST_TEXT:,} characters."
    if re.search(r"[<>]", title + description + "".join(tags)):
        return "YouTube does not allow the signs < and >."
    if sum(len(tag) + (3 if " " in tag else 1) for tag in tags) > MOST_TAGS:
        return f"The tags are too long. All together may have {MOST_TAGS} characters."
    return ""


def _scan() -> tuple[list[_Found], list[dict[str, str]]]:
    folder, found, waiting = inbox(), [], []
    try:
        folder.mkdir(parents=True, exist_ok=True)
        _library().mkdir(parents=True, exist_ok=True)
        with os.scandir(folder) as entries:
            files = sorted((entry for entry in entries if entry.name.lower().endswith(".mp4")), key=lambda entry: entry.name)[:_MOST_LOOKED_AT]
    except OSError as exc:
        logger.warning("videos_folder_unreadable error=%s", type(exc).__name__)
        return [], [{"name": "The folder", "why": "The server cannot read it. Check that the folder exists and belongs to the server."}]
    for entry in files:
        name, shown = entry.name[:-4], entry.name.encode("utf-8", "replace").decode()[:110]

        def wait(why: str) -> None:
            waiting.append({"name": shown, "why": why})

        try:
            about = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if not stat.S_ISREG(about.st_mode):
            wait("This is a link or a folder, not a video.")
        elif not _NAME.fullmatch(name) or not entry.name.endswith(".mp4"):
            wait("Use only letters, numbers, spaces, dots and dashes in the name, and .mp4 at the end.")
        elif time.time() - about.st_ctime < _SETTLED_S:
            wait("Still being copied.")
        elif (raw := _read_small(folder / f"{name}.json", _MOST_ABOUT)) is None:
            wait(f"{name}.json with the title is missing.")
        elif b"ftyp" not in (_head(folder / entry.name)):
            wait("This is not an MP4 video.")
        else:
            try:
                words = _words_in(raw, name)
            except (ValueError, RecursionError):
                wait(f"{name}.json cannot be read. A comma or a quote may be missing.")
                continue
            cover = _read_small(folder / f"{name}.jpg", _MOST_COVER) or b""
            found.append(_Found(name, about.st_size, about.st_mtime_ns, *words, cover if cover.startswith(b"\xff\xd8\xff") else b""))
    return found, waiting


def _head(path: Path) -> bytes:
    try:
        with open(path, "rb") as file:
            return file.read(12)[4:8]
    except OSError:
        return b""


def _take_over(found: _Found) -> bool:
    """Into the library, without changing the folder yet. A crash in between leaves the folder as it was."""
    source, target = inbox() / f"{found.name}.mp4", _library() / found.file
    target.unlink(missing_ok=True)
    try:
        os.link(source, target, follow_symlinks=False)
    except (OSError, NotImplementedError):  # another disk, or a system without this
        shutil.copy2(source, target, follow_symlinks=False)
    about = target.lstat()
    if not stat.S_ISREG(about.st_mode) or about.st_size != found.size or about.st_mtime_ns // 1000 != found.mtime_ns // 1000:
        target.unlink(missing_ok=True)
        return False
    if found.cover:
        target.with_suffix(".jpg").write_bytes(found.cover)
    return True


def _drop(*paths: Path) -> None:
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("video_file_not_deleted error=%s", type(exc).__name__)


async def take_in() -> int:
    """New videos in the folder become drafts. One that comes again under the same name replaces the one that is not published yet."""
    found, waiting = await asyncio.to_thread(_scan)
    taken = 0
    for one in found:
        here = [inbox() / f"{one.name}{end}" for end in (".mp4", ".json", ".jpg")]
        rows = await v7_db.afetch_all("SELECT id, status, size, mtime_ns, file, all_sent FROM videos WHERE name = ?", (one.name,))
        same = next((row for row in rows if row["size"] == one.size and row["mtime_ns"] == one.mtime_ns), None)
        if same is not None:
            if same["status"] == "draft":  # stopped after it was saved and before the folder was tidied
                await asyncio.to_thread(_drop, *here)
            else:
                waiting.append({"name": f"{one.name}.mp4", "why": "This video is in the list already. Delete it from the folder."})
            continue
        old = next((row for row in rows if row["status"] in ("draft", "approved", "scheduled") and not row["all_sent"]), None)
        used = int(await v7_db.afetch_scalar("SELECT COALESCE(SUM(size), 0) FROM videos WHERE file != ''") or 0) - (old["size"] if old else 0)
        if used + one.size > MOST_BYTES:
            waiting.append({"name": f"{one.name}.mp4", "why": f"No room: all videos together may have 2 GB, and {used / 1024**3:.1f} GB are in use. Delete one that you do not need."})
            continue
        try:
            if not await asyncio.to_thread(_take_over, one):
                continue
        except OSError as exc:
            logger.warning("video_not_taken_over error=%s", type(exc).__name__)
            waiting.append({"name": f"{one.name}.mp4", "why": "The disk is full." if exc.errno == errno.ENOSPC else "The server cannot read this file."})
            continue
        cover = one.file[:-4] + ".jpg" if one.cover else ""

        def write(books: OneConnection) -> dict[str, Any] | None:
            values = (one.file, cover, one.size, one.mtime_ns, one.title, one.description, json.dumps(one.tags, ensure_ascii=False), one.place)
            before = books.fetch_one("SELECT file, cover, status FROM videos WHERE id = ? AND status IN ('draft', 'approved', 'scheduled') AND all_sent = 0", (old["id"],)) if old else None
            if before is not None:
                note = "" if before["status"] == "draft" else "A new version of this video arrived. Approve it again."
                books.execute("UPDATE videos SET file = ?, cover = ?, size = ?, mtime_ns = ?, title = ?, description = ?, tags = ?, place = ?, rev = rev + 1, status = 'draft', "
                              "publish_at = NULL, session_encrypted = '', tries = 0, next_try_at = NULL, note = ? WHERE id = ?", (*values, note, old["id"]))
                return before
            books.execute("INSERT INTO videos (file, cover, size, mtime_ns, title, description, tags, place, id, name, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (*values, uuid4().hex, one.name, utc_now_iso()))
            return None

        before = await v7_db.awrite(write)
        gone = [_library() / before[key] for key in ("file", "cover") if before and before[key] and before[key] not in (one.file, cover)]
        await asyncio.to_thread(_drop, *here, *gone)
        taken += 1
    _waiting[:] = waiting
    return taken


# ---- the connection ------------------------------------------------------------------------------


_open: tuple[str, YouTube] | None = None


async def _account() -> dict[str, Any]:
    return await v7_db.afetch_one("SELECT * FROM youtube_account WHERE id = 1") or {}


def _client_of(account: dict[str, Any]) -> youtube.Client:
    data = secret_vault.decrypt_dict(account["client_encrypted"], aad=_CLIENT)
    return youtube.Client(str(data["id"]), str(data["secret"]))


def _connection(account: dict[str, Any]) -> YouTube | None:
    """The connected channel. It is kept, so that the pass for an hour is used for an hour."""
    global _open
    sealed = account.get("token_encrypted") or ""
    if not sealed or not account["client_encrypted"]:
        _open = None
        return None
    if _open is None or _open[0] != sealed:
        _open = (sealed, YouTube(_client_of(account), secret_vault.decrypt_text(sealed, aad=_TOKEN)))
    return _open[1]


async def _note_trouble(account: dict[str, Any], trouble: Trouble) -> None:
    """What concerns the whole channel stops everything. The owner hears about it once."""
    sealed = account.get("token_encrypted") or ""
    if trouble.kind == "signin":
        if await v7_db.aexecute("UPDATE youtube_account SET trouble = ? WHERE id = 1 AND token_encrypted = ? AND trouble = ''", (trouble.words, sealed)):
            await _tell("YouTube is no longer connected.", f"{trouble.words} Approved videos wait until then.")
    elif trouble.kind in ("pause", "setup"):
        until = trouble.until or datetime.now(timezone.utc) + timedelta(minutes=30)
        await v7_db.aexecute("UPDATE youtube_account SET pause_until = ?, pause_why = ? WHERE id = 1 AND token_encrypted = ?", (until.isoformat(), trouble.words, sealed))
        if trouble.kind == "setup" and account.get("pause_why") != trouble.words:
            await _tell("YouTube needs your help.", trouble.words)


async def _tell(title: str, words: str) -> None:
    try:
        await tell_owners(title, words, _PATH)
    except Exception as exc:
        logger.warning("videos_message_failed error=%s", type(exc).__name__)


@router.post("/youtube/file", dependencies=[Depends(_switched_on)])
async def save_client_file(payload: ClientFile, ctx: AuthContext = Depends(require_admin_csrf)) -> dict[str, Any]:
    try:
        client = youtube.read_client_file(payload.text)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    sealed = secret_vault.encrypt_dict({"id": client.id, "secret": client.secret}, aad=_CLIENT)

    def write(books: OneConnection) -> None:
        if books.fetch_scalar("SELECT token_encrypted FROM youtube_account WHERE id = 1", default=""):
            raise HTTPException(status_code=409, detail="YouTube is connected with the old file. Disconnect first.")
        books.execute("INSERT INTO youtube_account (id, client_encrypted, client_shown, addresses) VALUES (1, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
                      "client_encrypted = excluded.client_encrypted, client_shown = excluded.client_shown, addresses = excluded.addresses, trouble = ''", (sealed, client.id.split("-")[0][:20], json.dumps(client.addresses)))
        books.execute("DELETE FROM youtube_signins")
        books.write_audit(actor_user_id=ctx.user_id, actor_label=ctx.actor_label, action="youtube_file_saved", target_type="youtube")

    await v7_db.awrite(write)
    return {"ok": True}


@router.delete("/youtube/file", dependencies=[Depends(_switched_on)])
async def delete_client_file(ctx: AuthContext = Depends(require_admin_csrf)) -> dict[str, Any]:
    if not await v7_db.aexecute("DELETE FROM youtube_account WHERE id = 1 AND token_encrypted = ''"):
        raise HTTPException(status_code=409, detail="Disconnect YouTube first.")
    await v7_db.awrite_audit(actor_user_id=ctx.user_id, actor_label=ctx.actor_label, action="youtube_file_deleted", target_type="youtube")
    return {"ok": True}


@router.post("/youtube/connect", dependencies=[Depends(_switched_on)])
async def connect(ctx: AuthContext = Depends(require_admin_csrf)) -> dict[str, str]:
    """The address of Google's sign-in, good for ten minutes, for this browser and for one use."""
    account, (redirect, wrong) = await _account(), redirect_address()
    if wrong:
        raise HTTPException(status_code=409, detail=wrong)
    if not account.get("client_encrypted"):
        raise HTTPException(status_code=409, detail="Upload the file from Google first.")
    state, verifier, now = secrets.token_urlsafe(32), secrets.token_urlsafe(64), datetime.now(timezone.utc)
    sealed = secret_vault.encrypt_text(verifier, aad=f"youtube:signin:{ctx.session['id']}")

    def write(books: OneConnection) -> None:
        books.execute("DELETE FROM youtube_signins WHERE session_id = ? OR expires_at < ?", (ctx.session["id"], now.isoformat()))
        books.execute("INSERT INTO youtube_signins (state_hash, session_id, verifier_encrypted, expires_at) VALUES (?, ?, ?, ?)", (sha256_hex(state), ctx.session["id"], sealed, (now + _SIGN_IN_LASTS).isoformat()))

    await v7_db.awrite(write)
    return {"url": youtube.sign_in_address(_client_of(account), redirect, state, verifier)}


@router.get("/youtube/callback", dependencies=[Depends(_switched_on)])
async def come_back(request: Request, state: str = "", code: str = "", error: str = "") -> Response:
    """Google sends the owner here after the sign-in. Whatever happens, they land on the Videos page."""
    ctx = await get_optional_auth(request)
    if ctx is not None and not ctx.is_admin:
        raise HTTPException(status_code=403, detail="Admin privileges required.")

    def back(result: str) -> Response:
        return RedirectResponse(f"{configured_address()}{_PATH}&youtube={result}", status_code=303, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    def use_up(books: OneConnection) -> dict[str, Any] | None:
        row = books.fetch_one("SELECT * FROM youtube_signins WHERE state_hash = ?", (sha256_hex(state),))
        books.execute("DELETE FROM youtube_signins WHERE state_hash = ?", (sha256_hex(state),))
        return row

    begun = await v7_db.awrite(use_up) if 20 <= len(state) <= 200 else None
    if ctx is None:
        return back("signin")
    if begun is None or not secrets.compare_digest(str(begun["session_id"]), str(ctx.session["id"])) or begun["expires_at"] < utc_now_iso():
        return back("expired")
    if error or not 0 < len(code) <= 2000:
        return back("cancelled" if error == "access_denied" else "failed")
    account = await _account()
    if not account.get("client_encrypted"):
        return back("failed")
    client, token = _client_of(account), ""
    try:
        answer = await youtube.trade_code(client, code, secret_vault.decrypt_text(begun["verifier_encrypted"], aad=f"youtube:signin:{ctx.session['id']}"), redirect_address()[0])
        token, rights = str(answer.get("refresh_token") or ""), set(str(answer.get("scope") or "").split())
        if not token or not {youtube.UPLOAD_RIGHT, youtube.READ_RIGHT} <= rights:
            await youtube.end_connection(token or str(answer["access_token"]))
            return back("rights")
        channel_id, channel = await YouTube(client, token, str(answer["access_token"])).channel()
    except Trouble as trouble:
        if token:
            await youtube.end_connection(token)
        words = {"youtubeSignupRequired": "nochannel", "invalid_client": "file", "redirect_uri_mismatch": "address"}.get(trouble.reason)
        return back(words or ("setup" if trouble.kind == "setup" else "nochannel" if token and trouble.kind == "signin" and not trouble.reason else "failed"))
    sealed = secret_vault.encrypt_text(token, aad=_TOKEN)

    def write(books: OneConnection) -> int:
        done = books.execute("UPDATE youtube_account SET token_encrypted = ?, channel_id = ?, channel_title = ?, connected_at = ?, trouble = '', pause_until = NULL, pause_why = '', locked = 0, "
                             "figures_note = ?, can_manage = ?, subscribers = NULL, subscribers_at = NULL WHERE id = 1 AND client_encrypted = ?",
                             (sealed, channel_id, channel, utc_now_iso(), "" if youtube.FIGURES_RIGHT in rights else "Google did not get your permission for this figure.", int(youtube.MANAGE_RIGHT in rights), account["client_encrypted"])).rowcount
        books.write_audit(actor_user_id=ctx.user_id, actor_label=ctx.actor_label, action="youtube_connected", target_type="youtube", target_id=channel_id)
        return done

    return back("connected" if await v7_db.awrite(write) else "failed")


@router.post("/youtube/disconnect", dependencies=[Depends(_switched_on)])
async def disconnect(ctx: AuthContext = Depends(require_admin_csrf)) -> dict[str, Any]:
    global _open

    def write(books: OneConnection) -> str:
        sealed = str(books.fetch_scalar("SELECT token_encrypted FROM youtube_account WHERE id = 1", default=""))
        books.execute("UPDATE youtube_account SET token_encrypted = '', channel_id = '', channel_title = '', connected_at = NULL, trouble = '', pause_until = NULL, pause_why = '', locked = 0, figures_note = '', can_manage = 0, subscribers = NULL, subscribers_at = NULL WHERE id = 1")
        books.write_audit(actor_user_id=ctx.user_id, actor_label=ctx.actor_label, action="youtube_disconnected", target_type="youtube")
        return sealed

    sealed, _open = await v7_db.awrite(write), None
    if sealed:
        try:
            await youtube.end_connection(secret_vault.decrypt_text(sealed, aad=_TOKEN))
        except ValueError:
            logger.warning("youtube_token_unreadable")
    return {"ok": True}


@router.post("/youtube/go-on", dependencies=[Depends(_switched_on)])
async def go_on(ctx: AuthContext = Depends(require_admin_csrf)) -> dict[str, Any]:
    """The owner looked after it: go on although the last video became private, or before a pause is over."""
    await v7_db.aexecute("UPDATE youtube_account SET locked = 0, pause_until = NULL, pause_why = '' WHERE id = 1")
    await v7_db.awrite_audit(actor_user_id=ctx.user_id, actor_label=ctx.actor_label, action="youtube_go_on", target_type="youtube")
    return {"ok": True}


# ---- the owner's page ----------------------------------------------------------------------------


def _zone(ctx: AuthContext) -> ZoneInfo:
    try:
        return ZoneInfo(str(ctx.user.get("timezone") or "UTC"))
    except Exception:
        return ZoneInfo("UTC")


def _next_day(rows: list[dict[str, Any]], zone: ZoneInfo) -> str:
    """The first day after everything that is planned."""
    days = [datetime.fromisoformat(row["publish_at"]).astimezone(zone).date() for row in rows if row["status"] == "scheduled"]
    return (max([*days, datetime.now(zone).date()]) + timedelta(days=1)).isoformat()


@router.get("")
async def all_videos(ctx: AuthContext = Depends(require_admin)) -> dict[str, Any]:
    if not await enabled():
        return {"enabled": False}
    account, rows, used = await v7_db.aread(lambda books: (
        books.fetch_one("SELECT * FROM youtube_account WHERE id = 1") or {},
        books.fetch_all("SELECT id, name, title, description, tags, size, rev, status, publish_at, note, tries, youtube_id, published_at, privacy, processed, views, likes, watched_pct, looked_at, created_at, "
                        "all_sent, hidden, reject_reason, file != '' AS has_file, cover != '' AS has_cover FROM videos ORDER BY CASE status WHEN 'published' THEN 1 ELSE 0 END, published_at DESC, publish_at, place, created_at LIMIT 300"),
        int(books.fetch_scalar("SELECT COALESCE(SUM(size), 0) FROM videos WHERE file != ''") or 0),
    ))
    zone, (redirect, wrong) = _zone(ctx), redirect_address()
    for row in rows:
        row["tags"] = json.loads(row["tags"])
        row["has_file"], row["has_cover"], row["processed"] = bool(row["has_file"]), bool(row["has_cover"]), bool(row["processed"])
        row["fixed"], row["hidden"] = bool(row.pop("all_sent")), bool(row["hidden"])
        row["problem"] = _problem(row["title"], row["description"], row["tags"]) if row["status"] == "draft" else ""
        row["sent_pct"] = _sent.get(row["id"]) if row["status"] == "uploading" else None
    listed, paused = json.loads(account.get("addresses") or "[]"), account.get("pause_until")
    return {
        "enabled": True, "timezone": zone.key, "next_day": _next_day(rows, zone), "videos": rows, "waiting": list(_waiting), "folder": str(inbox()),
        "used_bytes": used, "most_bytes": MOST_BYTES, "keep_days": KEEP_DAYS,
        "youtube": {
            "redirect_address": redirect, "address_problem": wrong, "has_file": bool(account.get("client_encrypted")), "file_shown": account.get("client_shown") or "",
            "address_missing": bool(account.get("client_encrypted")) and redirect not in listed,
            "connected": bool(account.get("token_encrypted")), "channel": account.get("channel_title") or "", "channel_id": account.get("channel_id") or "", "trouble": account.get("trouble") or "",
            "paused_until": paused if paused and paused > utc_now_iso() else None, "pause_why": account.get("pause_why") or "", "locked": _LOCKED if account.get("locked") else "", "figures_note": account.get("figures_note") or "",
            "can_manage": bool(account.get("can_manage")), "subscribers": account.get("subscribers"), "subscribers_at": account.get("subscribers_at"),
        },
    }


async def _change(ctx: AuthContext, video_id: str, action: str, change: Callable[[OneConnection, dict[str, Any]], Any]) -> Any:
    """Look at a video and change it in one step, so two tabs or the loop cannot get in between."""

    def write(books: OneConnection) -> Any:
        row = books.fetch_one("SELECT * FROM videos WHERE id = ?", (video_id,))
        if row is None:
            raise HTTPException(status_code=404, detail="This video is no longer here.")
        result = change(books, row)
        books.write_audit(actor_user_id=ctx.user_id, actor_label=ctx.actor_label, action=action, target_type="video", target_id=video_id)
        return result

    return await v7_db.awrite(write)


def _only(row: dict[str, Any], *states: str) -> None:
    words = {"approved": "This video is approved already.", "scheduled": "This video is approved already.", "uploading": "This video is being uploaded right now.", "published": "This video is on YouTube already.",
             "rejected": "This video was rejected.", "draft": "This video is still a draft.", "failed": "This video did not work. Press Try again."}
    if row["status"] not in states:
        raise HTTPException(status_code=409, detail=words[row["status"]])


def _same(row: dict[str, Any], rev: int) -> None:
    if row["rev"] != rev:
        raise HTTPException(status_code=409, detail="This video has changed in the meantime. Look at it again.")


def _moment(day: str, clock: str, zone: ZoneInfo) -> datetime:
    try:
        return datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=zone).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise HTTPException(status_code=422, detail="This day does not exist.") from None


def _in_reach(when: datetime) -> None:
    now = datetime.now(timezone.utc)
    if when <= now:
        raise HTTPException(status_code=422, detail="This time is over. Choose a later one.")
    if when > now + timedelta(days=366):
        raise HTTPException(status_code=422, detail="Choose a day within the next year.")


@router.patch("/{video_id}", dependencies=[Depends(_switched_on)])
async def change_words(video_id: str, payload: Words, ctx: AuthContext = Depends(require_admin_csrf)) -> dict[str, Any]:
    title, description, tags = _clean(payload.title).replace("\n", " "), _clean(payload.description), _tidy_tags(payload.tags)
    if problem := _problem(title, description, tags):
        raise HTTPException(status_code=422, detail=problem)

    def change(books: OneConnection, row: dict[str, Any]) -> int:
        _only(row, "draft", "approved", "scheduled", "failed")
        _same(row, payload.rev)
        if row["all_sent"]:
            raise HTTPException(status_code=409, detail="This video may be on YouTube already, so its text cannot change here.")
        books.execute("UPDATE videos SET title = ?, description = ?, tags = ?, rev = rev + 1, session_encrypted = '' WHERE id = ?", (title, description, json.dumps(tags, ensure_ascii=False), video_id))
        return int(row["rev"]) + 1

    return {"ok": True, "rev": await _change(ctx, video_id, "video_changed", change)}


@router.post("/{video_id}/approve", dependencies=[Depends(_switched_on)])
async def approve(video_id: str, payload: Approval, ctx: AuthContext = Depends(require_admin_csrf)) -> dict[str, Any]:
    when = _moment(*payload.at.split("T"), _zone(ctx)) if payload.at else None
    if when:
        _in_reach(when)

    def change(books: OneConnection, row: dict[str, Any]) -> None:
        _only(row, "draft")
        _same(row, payload.rev)
        if problem := _problem(row["title"], row["description"], json.loads(row["tags"])):
            raise HTTPException(status_code=422, detail=problem)
        _approve(books, video_id, when, ctx.user_id)

    await _change(ctx, video_id, "video_approved", change)
    return {"ok": True}


def _approve(books: OneConnection, video_id: str, when: datetime | None, user_id: str) -> None:
    books.execute("UPDATE videos SET status = ?, publish_at = ?, approved_by = ?, note = '', tries = 0, next_try_at = NULL WHERE id = ?", ("scheduled" if when else "approved", when.isoformat() if when else None, user_id, video_id))


@router.post("/approve-all", dependencies=[Depends(_switched_on)])
async def approve_all(payload: ApproveAll, ctx: AuthContext = Depends(require_admin_csrf)) -> dict[str, Any]:
    """One a day from this day on. Days that already have a video are left out, and so is what the page did not show."""
    zone, seen = _zone(ctx), {one.id: one.rev for one in payload.videos}
    _in_reach(_moment(payload.day, payload.time, zone))

    def write(books: OneConnection) -> int:
        taken = {datetime.fromisoformat(row["publish_at"]).astimezone(zone).date() for row in books.fetch_all("SELECT publish_at FROM videos WHERE status = 'scheduled'")}
        day, count = date.fromisoformat(payload.day), 0
        for row in books.fetch_all("SELECT id, rev, title, description, tags FROM videos WHERE status = 'draft' ORDER BY place, created_at, name"):
            if seen.get(row["id"]) != row["rev"] or _problem(row["title"], row["description"], json.loads(row["tags"])):
                continue
            while day in taken:
                day += timedelta(days=1)
            taken.add(day)
            _approve(books, row["id"], _moment(day.isoformat(), payload.time, zone), ctx.user_id)
            count += 1
        books.write_audit(actor_user_id=ctx.user_id, actor_label=ctx.actor_label, action="videos_approved", target_type="video", details={"count": count})
        return count

    count = await v7_db.awrite(write)
    return {"ok": True, "approved": count, "left_out": len(seen) - count}


@router.post("/{video_id}/reject", dependencies=[Depends(_switched_on)])
async def reject(video_id: str, payload: Rejection | None = None, ctx: AuthContext = Depends(require_admin_csrf)) -> dict[str, Any]:
    """The reason is kept with the video, so that the next ones can be made better."""
    reason = _clean(payload.reason) if payload else ""

    def change(books: OneConnection, row: dict[str, Any]) -> None:
        _only(row, "draft", "approved", "scheduled", "failed")
        books.execute("UPDATE videos SET status = 'rejected', publish_at = NULL, next_try_at = NULL, note = '', reject_reason = ? WHERE id = ?", (reason, video_id))

    await _change(ctx, video_id, "video_rejected", change)
    return {"ok": True}


_MAY_NOT = "Google has not given Plane Alerts the right to change videos yet. Press Connect again and tick all boxes."


async def _show(ctx: AuthContext, video_id: str, public: bool) -> dict[str, Any]:
    account, row = await _account(), await v7_db.afetch_one("SELECT * FROM videos WHERE id = ?", (video_id,))
    if row is None:
        raise HTTPException(status_code=404, detail="This video is no longer here.")
    if row["status"] != "published" or not row["youtube_id"] or row["privacy"] == "gone":
        raise HTTPException(status_code=409, detail="This video is not on YouTube.")
    channel = _connection(account) if not account.get("trouble") else None
    if channel is None:
        raise HTTPException(status_code=409, detail="Connect YouTube first.")
    if not account["can_manage"]:
        raise HTTPException(status_code=409, detail=_MAY_NOT)
    now = utc_now_iso()
    try:
        there = await channel.show(row["youtube_id"], public)
    except Trouble as trouble:
        if trouble.reason in ("insufficientPermissions", "ACCESS_TOKEN_SCOPE_INSUFFICIENT"):  # the uploads still work, so this stops nothing else
            await v7_db.aexecute("UPDATE youtube_account SET can_manage = 0 WHERE id = 1")
            raise HTTPException(status_code=409, detail=_MAY_NOT) from None
        if trouble.kind in ("signin", "pause", "setup"):
            await _note_trouble(account, trouble)
        raise HTTPException(status_code=502, detail=trouble.words) from None

    def write(books: OneConnection) -> None:
        # The new time tells a look at YouTube that began before this that its answer is out of date.
        books.execute("UPDATE videos SET privacy = ?, hidden = ?, looked_at = ? WHERE id = ? AND status = 'published'", ("gone" if not there else "public" if public else "private", int(there and not public), now, video_id))
        books.write_audit(actor_user_id=ctx.user_id, actor_label=ctx.actor_label, action="video_made_public" if public else "video_unpublished", target_type="video", target_id=video_id)

    await v7_db.awrite(write)
    if not there:
        raise HTTPException(status_code=409, detail="This video is no longer on YouTube.")
    return {"ok": True}


@router.post("/{video_id}/unpublish", dependencies=[Depends(_switched_on)])
async def unpublish(video_id: str, ctx: AuthContext = Depends(require_admin_csrf)) -> dict[str, Any]:
    """Private on YouTube: nobody else can see it, and its views and comments stay."""
    return await _show(ctx, video_id, False)


@router.post("/{video_id}/republish", dependencies=[Depends(_switched_on)])
async def republish(video_id: str, ctx: AuthContext = Depends(require_admin_csrf)) -> dict[str, Any]:
    return await _show(ctx, video_id, True)


@router.post("/{video_id}/back", dependencies=[Depends(_switched_on)])
async def back_to_draft(video_id: str, ctx: AuthContext = Depends(require_admin_csrf)) -> dict[str, Any]:
    def change(books: OneConnection, row: dict[str, Any]) -> None:
        _only(row, "approved", "scheduled", "rejected")
        books.execute("UPDATE videos SET status = 'draft', publish_at = NULL, next_try_at = NULL, note = '' WHERE id = ?", (video_id,))

    await _change(ctx, video_id, "video_taken_back", change)
    return {"ok": True}


@router.post("/{video_id}/retry", dependencies=[Depends(_switched_on)])
async def try_again(video_id: str, ctx: AuthContext = Depends(require_admin_csrf)) -> dict[str, Any]:
    """In line again. What an interrupted upload left behind is kept, so that YouTube is asked about it first."""

    def change(books: OneConnection, row: dict[str, Any]) -> None:
        _only(row, "failed")
        if not row["file"]:
            raise HTTPException(status_code=409, detail="The file is not on this server any more. Put the video in the folder again.")
        books.execute("UPDATE videos SET status = 'approved', publish_at = NULL, tries = 0, next_try_at = NULL, note = '', approved_by = ?, youtube_id = '', published_at = NULL, privacy = '', processed = 0, looked_at = NULL WHERE id = ?", (ctx.user_id, video_id))

    await _change(ctx, video_id, "video_try_again", change)
    return {"ok": True}


@router.delete("/{video_id}", dependencies=[Depends(_switched_on)])
async def delete_video(video_id: str, ctx: AuthContext = Depends(require_admin_csrf)) -> dict[str, Any]:
    def change(books: OneConnection, row: dict[str, Any]) -> list[str]:
        _only(row, "draft", "failed", "rejected")
        books.execute("DELETE FROM videos WHERE id = ?", (video_id,))
        return [row[key] for key in ("file", "cover") if row[key]]

    await asyncio.to_thread(_drop, *(_kept(file) for file in await _change(ctx, video_id, "video_deleted", change)))
    return {"ok": True}


async def _serve(video_id: str, column: str, kind: str) -> FileResponse:
    row = await v7_db.afetch_one("SELECT file, cover FROM videos WHERE id = ?", (video_id,))
    path = _kept(row[column]) if row and row[column] else None
    if path is None or not await asyncio.to_thread(path.is_file):
        raise HTTPException(status_code=404, detail="This file is not here any more.")
    return FileResponse(path, media_type=kind, headers={"Cache-Control": "private, no-cache", "X-Content-Type-Options": "nosniff", "Cross-Origin-Resource-Policy": "same-site"})


@router.get("/{video_id}/file", dependencies=[Depends(_switched_on)])
async def watch(video_id: str, _: AuthContext = Depends(require_admin)) -> FileResponse:
    return await _serve(video_id, "file", "video/mp4")


@router.get("/{video_id}/cover", dependencies=[Depends(_switched_on)])
async def cover(video_id: str, _: AuthContext = Depends(require_admin)) -> FileResponse:
    return await _serve(video_id, "cover", "image/jpeg")


# ---- to YouTube ----------------------------------------------------------------------------------


_sent: dict[str, int] = {}  # percent of a running upload, only for the page


def _claim(books: OneConnection, now: datetime) -> dict[str, Any] | None:
    """The next video, marked as being uploaded in the same step. An interrupted one comes first."""
    stamp = now.isoformat()
    row = books.fetch_one("SELECT * FROM videos WHERE status = 'uploading' AND (next_try_at IS NULL OR next_try_at <= ?) ORDER BY started_at LIMIT 1", (stamp,))
    if row is not None:
        return row
    # After a long time without a connection the missed ones must not come out all at once.
    lately = books.fetch_scalar("SELECT 1 FROM videos WHERE publish_at IS NOT NULL AND published_at > ? LIMIT 1", ((now - timedelta(hours=20)).isoformat(),))
    row = books.fetch_one("SELECT * FROM videos WHERE status = 'approved' OR (status = 'scheduled' AND publish_at <= ? AND (? OR publish_at > ?)) ORDER BY status, publish_at, place, created_at LIMIT 1",
                          (stamp, not lately, (now - _LATE).isoformat()))
    if row is None:
        return None
    started = row["started_at"] if row["started_at"] and (row["all_sent"] or row["session_encrypted"]) else stamp
    books.execute("UPDATE videos SET status = 'uploading', started_at = ?, next_try_at = NULL WHERE id = ?", (started, row["id"]))
    return {**row, "status": "uploading", "started_at": started}


async def _set(video_id: str, **values: Any) -> bool:
    """Only the loop changes a video that is being uploaded."""
    names = ", ".join(f"{name} = ?" for name in values)
    return bool(await v7_db.aexecute(f"UPDATE videos SET {names} WHERE id = ? AND status = 'uploading'", (*values.values(), video_id)))


_publishing = False


async def publish_next(now: datetime | None = None) -> bool:
    """Publish one video that is due. True when there was one.

    One at a time: an upload that is under way looks exactly like an interrupted one, so a second loop would go on with
    it and both would send the same pieces.
    """
    global _publishing
    if _publishing:
        return False
    _publishing = True
    try:
        return await _publish_next(now)
    finally:
        _publishing = False


async def _publish_next(now: datetime | None) -> bool:
    now, account = now or datetime.now(timezone.utc), await _account()
    if not account.get("token_encrypted") or account["trouble"] or account["locked"] or (account["pause_until"] or "") > now.isoformat():
        return False
    row = await v7_db.awrite(lambda books: _claim(books, now))
    if row is None:
        return False
    try:
        channel = _connection(account)
        assert channel is not None
        video = await _upload(channel, row)
    except Trouble as trouble:
        await _not_published(account, row, trouble, now)
        return True
    except ValueError:  # the server's own key has changed, so nothing that was saved can be read
        await _not_published(account, row, Trouble("signin", "The saved connection cannot be read any more. Disconnect, then connect again."), now)
        return True
    finally:
        _sent.pop(row["id"], None)
    if video is not None:
        await _published(row, video)
    return True


async def _upload(channel: YouTube, row: dict[str, Any]) -> dict[str, Any] | None:
    video_id, size, path = row["id"], int(row["size"]), _kept(row["file"]) if row["file"] else None
    try:
        file = await asyncio.to_thread(open, path, "rb") if path else None
    except OSError:
        file = None
    if file is None:
        raise Trouble("video", "The video file is missing on this server. Put it in the folder again.")
    try:
        about = os.fstat(file.fileno())
        if about.st_size != size or about.st_mtime_ns // 1000 != int(row["mtime_ns"]) // 1000:
            raise Trouble("video", "The video file has changed after you approved it. Put it in the folder again.")

        async def arrived_already() -> dict[str, Any] | None:
            known = {one["youtube_id"] for one in await v7_db.afetch_all("SELECT youtube_id FROM videos WHERE youtube_id != ''")}
            return await channel.find(row["title"], datetime.fromisoformat(row["started_at"]), known)

        aad, address, there = f"youtube:upload:{video_id}", "", 0
        if row["session_encrypted"]:
            address = secret_vault.decrypt_text(row["session_encrypted"], aad=aad)
            try:
                there, video = await channel.send(address, b"", 0, size)
                if video is not None:
                    return video
            except Trouble as trouble:
                if trouble.kind != "gone":
                    raise
                address, there = "", 0
                if row["all_sent"]:
                    video = await arrived_already()
                    if video is None:
                        raise Trouble("unsure", _NOT_SURE) from None
                    return video
                await _set(video_id, session_encrypted="")
        elif row["all_sent"]:  # the owner looked and wants to try again, but two are worse than one more question
            video = await arrived_already()
            if video is not None:
                return video
        if not address:
            address = await channel.begin(row["title"], row["description"], json.loads(row["tags"]), size)
            sealed = secret_vault.encrypt_text(address, aad=aad)
            if not await v7_db.aexecute("UPDATE videos SET session_encrypted = ?, all_sent = 0, started_at = ? WHERE id = ? AND status = 'uploading' AND session_encrypted = ''", (sealed, utc_now_iso(), video_id)):
                return None  # somebody else is uploading it. Nothing was sent, so nothing arrives twice.
        still = 0
        while True:
            caretaker.beat(PART)
            _sent[video_id] = int(100 * there / size)
            piece = await asyncio.to_thread(_piece, file, there)
            if there + len(piece) >= size:
                await _set(video_id, all_sent=1)
            now_there, video = await channel.send(address, piece, there, size)
            if video is not None:
                return video
            still = still + 1 if now_there <= there else 0
            if still >= 3 or not 0 <= now_there < size:
                raise Trouble("passing", "YouTube takes nothing at the moment.")
            there = now_there
    finally:
        file.close()


def _piece(file: Any, start: int) -> bytes:
    file.seek(start)
    return bytes(file.read(youtube.PIECE))


async def _not_published(account: dict[str, Any], row: dict[str, Any], trouble: Trouble, now: datetime) -> None:
    if trouble.kind in ("signin", "pause", "setup"):  # not the fault of this video: it goes back in line
        await _set(row["id"], note="", status="scheduled" if row["publish_at"] else "approved")
        await _note_trouble(account, trouble)
        return
    tries = int(row["tries"]) + 1
    if trouble.kind in ("passing", "gone") and tries < _MOST_TRIES:
        again = now + timedelta(seconds=min(3600.0, 30.0 * 2 ** min(tries - 1, 8)))
        await _set(row["id"], tries=tries, next_try_at=again.isoformat(), note=f"{trouble.words} It tries again by itself.")
        return
    # `all_sent` stays as it is: when the last piece was on its way, "Try again" asks YouTube about the video first.
    forget = {} if trouble.kind == "passing" else {"session_encrypted": ""}
    await _set(row["id"], note=trouble.words, next_try_at=None, **forget, status="failed")
    logger.warning("video_failed kind=%s reason=%s", trouble.kind, re.sub(r"\W", "", trouble.reason)[:40])
    await _tell("A video was not published.", f"{row['title']}: {trouble.words}")


async def _published(row: dict[str, Any], video: dict[str, Any]) -> None:
    privacy = str((video.get("status") or {}).get("privacyStatus") or "")[:20]
    if await _set(row["id"], status="published", youtube_id=str(video["id"]), published_at=utc_now_iso(), privacy=privacy, session_encrypted="", all_sent=0, tries=0, next_try_at=None, note="", looked_at=None):
        logger.info("video_published privacy=%s", privacy)
        if privacy and privacy != "public":
            await _lock()


async def _lock() -> None:
    if await v7_db.aexecute("UPDATE youtube_account SET locked = 1 WHERE id = 1 AND locked = 0"):
        await _tell("YouTube made your video private.", _LOCKED)


# ---- afterwards ----------------------------------------------------------------------------------

_REFUSED = {
    "copyright": "of a copyright claim", "claim": "of a copyright claim", "duplicate": "it is the same as another video", "inappropriate": "it breaks YouTube's rules", "legal": "of a legal complaint",
    "length": "it is too long for your channel", "termsOfUse": "it breaks YouTube's rules", "trademark": "of a trademark", "uploaderAccountClosed": "your YouTube account is closed", "uploaderAccountSuspended": "your YouTube account is suspended",
}


async def look_after(now: datetime | None = None) -> None:
    """State and figures of what is published: often in the first hours, then every half hour, later four times a day."""
    now, account = now or datetime.now(timezone.utc), await _account()
    if not account.get("token_encrypted") or account["trouble"] or (account["pause_until"] or "") > now.isoformat():
        return
    ago: Callable[..., str] = lambda **time_ago: (now - timedelta(**time_ago)).isoformat()
    rows = await v7_db.afetch_all(
        "SELECT * FROM videos WHERE status = 'published' AND privacy != 'gone' AND (looked_at IS NULL OR looked_at < CASE WHEN published_at > ? THEN ? WHEN published_at > ? THEN ? ELSE ? END) ORDER BY looked_at LIMIT 50",
        (ago(hours=2), ago(minutes=2), ago(days=30), ago(minutes=30), ago(hours=6)))
    channel = _connection(account)
    if channel is None:
        return
    if (account["subscribers_at"] or "") < ago(minutes=3):
        await v7_db.aexecute("UPDATE youtube_account SET subscribers = ?, subscribers_at = ? WHERE id = 1 AND token_encrypted = ?", (await channel.subscribers(), now.isoformat(), account["token_encrypted"]))
    if rows:
        seen = await channel.look([row["youtube_id"] for row in rows])
        for row in rows:
            await _note_state(row, seen.get(row["youtube_id"]), now)
        newest = await v7_db.afetch_one("SELECT privacy FROM videos WHERE status = 'published' ORDER BY published_at DESC LIMIT 1")
        if account["locked"] and newest and newest["privacy"] == "public":
            await v7_db.aexecute("UPDATE youtube_account SET locked = 0 WHERE id = 1")
    for row in await v7_db.afetch_all("SELECT id, youtube_id, cover FROM videos WHERE status = 'published' AND processed = 1 AND cover != '' AND cover_sent = 0 AND privacy != 'gone' LIMIT 3"):
        picture = await asyncio.to_thread(_read_small, _kept(row["cover"]), _MOST_COVER)
        done, note = 1, ""
        if picture:
            try:
                await channel.cover(row["youtube_id"], picture)
            except Trouble as trouble:
                if trouble.kind != "video":
                    raise
                done, note = 2, "YouTube did not take the cover picture. It uses one from the video."
        await v7_db.aexecute("UPDATE videos SET cover_sent = ?, note = ? WHERE id = ?", (done, note, row["id"]))
    if account["figures_note"].startswith("Google did not"):
        return
    for row in await v7_db.afetch_all("SELECT id, youtube_id, published_at FROM videos WHERE status = 'published' AND privacy = 'public' AND published_at < ? AND (figures_at IS NULL OR figures_at < ?) ORDER BY figures_at LIMIT 5", (ago(days=1), ago(hours=12))):
        note = ""
        await v7_db.aexecute("UPDATE videos SET figures_at = ? WHERE id = ?", (now.isoformat(), row["id"]))
        try:
            watched = await channel.watched(row["youtube_id"], row["published_at"])
            await v7_db.aexecute("UPDATE videos SET watched_pct = COALESCE(?, watched_pct) WHERE id = ?", (watched, row["id"]))
        except Trouble as trouble:  # this figure is an extra and must never stop the uploads
            note = "Switch on the YouTube Analytics API in your Google project (step 2)." if trouble.kind == "setup" else ""
        if note != account["figures_note"]:
            await v7_db.aexecute("UPDATE youtube_account SET figures_note = ? WHERE id = 1", (note,))
            account["figures_note"] = note


async def _note_state(row: dict[str, Any], item: dict[str, Any] | None, now: datetime) -> None:
    if item is None:
        if now - datetime.fromisoformat(row["published_at"]) > timedelta(minutes=30):  # a new one can be missing for a moment
            await v7_db.aexecute("UPDATE videos SET privacy = 'gone', looked_at = ? WHERE id = ?", (now.isoformat(), row["id"]))
        return
    state, figures = item.get("status") or {}, item.get("statistics") or {}
    uploaded, privacy = str(state.get("uploadStatus") or ""), str(state.get("privacyStatus") or "")[:20]
    if uploaded in ("failed", "rejected"):
        why = _REFUSED.get(str(state.get("rejectionReason") or ""))
        words = f"YouTube took the video down because {why}." if why else "YouTube refused the video." if uploaded == "rejected" else "YouTube could not read the video file. Make it again as a normal MP4."
        if await v7_db.aexecute("UPDATE videos SET status = 'failed', note = ?, privacy = ?, looked_at = ? WHERE id = ? AND status = 'published'", (words, privacy, now.isoformat(), row["id"])):
            await _tell("YouTube did not accept a video.", f"{row['title']}: {words}")
        return

    def count(name: str) -> int | None:
        value = str(figures.get(name) or "")
        return int(value) if value.isdigit() else None

    if not await v7_db.aexecute("UPDATE videos SET privacy = ?, processed = ?, views = ?, likes = ?, looked_at = ?, hidden = CASE WHEN ? = 'public' THEN 0 ELSE hidden END WHERE id = ? AND looked_at IS ?",
                                (privacy, int(uploaded == "processed"), count("viewCount"), count("likeCount"), now.isoformat(), privacy, row["id"], row["looked_at"])):
        return  # unpublished or made public here in the meantime
    if privacy == "private" and row["privacy"] in ("", "public") and now - datetime.fromisoformat(row["published_at"]) < timedelta(hours=2):
        await _lock()  # so soon after publishing that was YouTube, not the owner


async def tidy_files(now: datetime | None = None) -> int:
    """After a month our copy goes, but only when YouTube says at this moment that the video is there for everybody."""
    now, account = now or datetime.now(timezone.utc), await _account()
    rows = await v7_db.afetch_all("SELECT id, youtube_id, file, cover FROM videos WHERE status = 'published' AND file != '' AND privacy = 'public' AND published_at < ? ORDER BY published_at LIMIT 50", ((now - timedelta(days=KEEP_DAYS)).isoformat(),))
    channel = _connection(account) if rows and not account.get("trouble") else None
    if channel is None:
        return 0
    seen, deleted = await channel.look([row["youtube_id"] for row in rows]), 0
    for row in rows:
        state = (seen.get(row["youtube_id"]) or {}).get("status") or {}
        if state.get("privacyStatus") == "public" and state.get("uploadStatus") == "processed":
            await asyncio.to_thread(_drop, *(_kept(row[key]) for key in ("file", "cover") if row[key]))
            await v7_db.aexecute("UPDATE videos SET file = '', cover = '', file_deleted_at = ? WHERE id = ?", (now.isoformat(), row["id"]))
            deleted += 1
    return deleted


async def videos_round(*, tidy: bool = False) -> None:
    for step in (take_in, publish_next, look_after, *((tidy_files,) if tidy else ())):
        caretaker.beat(PART)
        try:
            await step()
        except Trouble as trouble:
            await _note_trouble(await _account(), trouble)
        except Exception as exc:  # without the text: it could hold an address with a secret in it
            logger.error("videos_step_failed step=%s error=%s", step.__name__, type(exc).__name__)


async def videos_loop() -> None:
    tidied = -1e9
    while True:
        caretaker.beat(PART)
        if await enabled():
            tidy = time.monotonic() - tidied > 3600.0
            tidied = time.monotonic() if tidy else tidied
            await videos_round(tidy=tidy)
        await asyncio.sleep(_ROUND_S)
