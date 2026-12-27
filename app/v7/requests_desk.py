"""What people ask the owner for: features they miss, and higher limits for the public API.

The owner answers on the admin page. Every message about it goes out from `tell_everybody`, once a minute, and what was
sent is written down first, so neither a restart nor a second click sends anything twice.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.v7.api_access import MOST_DAY, MOST_KEYS, MOST_MINUTE, USUAL_DAY, USUAL_MINUTE, api_access, new_key
from app.v7.channels.base import FlightAlertPayload
from app.v7.channels.dispatcher import notification_dispatcher
from app.v7.db import OneConnection, V7Database, utc_now_iso, v7_db
from app.v7.email import layout
from app.v7.email.manager import EmailManager, email_manager
from app.v7.email.providers import DEFAULT_SUMMARY_FROM, EmailMessagePayload
from app.v7.frontend_routes import configured_address
from app.v7.security import AuthContext, require_admin, require_admin_csrf, require_auth, require_auth_csrf

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/me", tags=["v7-requests"])
admin_router = APIRouter(prefix="/admin/requests", tags=["v7-admin-requests"])

MOST_OPEN = 5
REMIND_AFTER_DAYS = (3, 7, 30)
ARCHIVE_DAYS = 14
_SINGLE_AN_HOUR = 5  # more new requests than this within an hour come as one message
_TELL_TRIES = 5


class FeatureRequest(BaseModel):
    title: str = Field(..., min_length=3, max_length=120)
    description: str = Field(default="", max_length=2000)


class LimitRequest(BaseModel):
    per_minute: int = Field(..., ge=1, le=MOST_MINUTE)
    per_day: int = Field(..., ge=1, le=MOST_DAY)
    reason: str = Field(..., min_length=10, max_length=2000)


class KeyRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=60)


class Decision(BaseModel):
    approve: bool
    answer: str = Field(default="", max_length=500)
    per_minute: int | None = Field(default=None, ge=1, le=MOST_MINUTE)
    per_day: int | None = Field(default=None, ge=1, le=MOST_DAY)


# ---- people --------------------------------------------------------------------------------------


async def add_request(user_id: str, kind: str, title: str, description: str, want: tuple[int, int] | None = None) -> str:
    now, request_id = utc_now_iso(), str(uuid4())

    def write(books: OneConnection) -> str:
        waiting = books.fetch_all("SELECT id, kind FROM requests WHERE user_id = ? AND status = 'open'", (user_id,))
        if kind == "api_limit" and any(row["kind"] == kind for row in waiting):
            raise HTTPException(status_code=409, detail="You have already asked for more. You get a message when it is answered.")
        if len(waiting) >= MOST_OPEN:
            raise HTTPException(status_code=409, detail=f"You have {MOST_OPEN} open requests. Wait for an answer, or take one back.")
        books.execute(
            "INSERT INTO requests (id, user_id, kind, title, description, want_minute, want_day, created_at, waiting_since) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (request_id, user_id, kind, title, description, *(want or (None, None)), now, now),
        )
        return request_id

    return await v7_db.awrite(write)


@router.get("/requests")
async def my_requests(ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
    rows = await v7_db.afetch_all(
        "SELECT id, kind, title, description, want_minute, want_day, status, answer, granted_minute, granted_day, created_at, decided_at "
        "FROM requests WHERE user_id = ? ORDER BY created_at DESC LIMIT 50",
        (ctx.user_id,),
    )
    return {"requests": rows, "most_open": MOST_OPEN}


@router.post("/requests")
async def ask_for_a_feature(payload: FeatureRequest, ctx: AuthContext = Depends(require_auth_csrf)) -> dict[str, Any]:
    title = payload.title.strip()
    if len(title) < 3:
        raise HTTPException(status_code=422, detail="Write a few words about what you miss.")
    return {"ok": True, "id": await add_request(ctx.user_id, "feature", title, payload.description.strip())}


@router.delete("/requests/{request_id}")
async def take_back(request_id: str, ctx: AuthContext = Depends(require_auth_csrf)) -> dict[str, Any]:
    if not await v7_db.aexecute("DELETE FROM requests WHERE id = ? AND user_id = ? AND status = 'open'", (request_id, ctx.user_id)):
        raise HTTPException(status_code=404, detail="There is no open request like this.")
    return {"ok": True}


@router.get("/api-access")
async def my_api_access(ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    keys, limits, used, asked = await v7_db.aread(lambda books: (
        books.fetch_all("SELECT id, name, shown, created_at, last_used_at FROM api_keys WHERE user_id = ? ORDER BY created_at", (ctx.user_id,)),
        books.fetch_one("SELECT per_minute, per_day FROM api_limits WHERE user_id = ?", (ctx.user_id,)),
        books.fetch_one("SELECT used FROM api_use WHERE user_id = ? AND day = ?", (ctx.user_id, today)),
        books.fetch_one("SELECT id, want_minute, want_day, created_at FROM requests WHERE user_id = ? AND kind = 'api_limit' AND status = 'open'", (ctx.user_id,)),
    ))
    counted = api_access.used_today(ctx.user_id)
    return {
        "keys": keys, "most_keys": MOST_KEYS,
        "per_minute": limits["per_minute"] if limits else USUAL_MINUTE, "per_day": limits["per_day"] if limits else USUAL_DAY,
        "most_per_minute": MOST_MINUTE, "most_per_day": MOST_DAY,
        "used_today": counted if counted is not None else int(used["used"]) if used else 0,
        "asked": asked,
    }


@router.post("/api-keys")
async def make_key(payload: KeyRequest, ctx: AuthContext = Depends(require_auth_csrf)) -> dict[str, Any]:
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Give the key a name.")
    key, hashed, shown = new_key()

    def write(books: OneConnection) -> None:
        if int(books.fetch_scalar("SELECT COUNT(*) FROM api_keys WHERE user_id = ?", (ctx.user_id,)) or 0) >= MOST_KEYS:
            raise HTTPException(status_code=409, detail=f"You can have {MOST_KEYS} keys. Delete one first.")
        books.execute("INSERT INTO api_keys (id, user_id, name, shown, key_hash, created_at) VALUES (?, ?, ?, ?, ?, ?)", (str(uuid4()), ctx.user_id, name, shown, hashed, utc_now_iso()))

    await v7_db.awrite(write)
    api_access.forget(ctx.user_id)
    return {"ok": True, "key": key}


@router.delete("/api-keys/{key_id}")
async def delete_key(key_id: str, ctx: AuthContext = Depends(require_auth_csrf)) -> dict[str, Any]:
    if not await v7_db.aexecute("DELETE FROM api_keys WHERE id = ? AND user_id = ?", (key_id, ctx.user_id)):
        raise HTTPException(status_code=404, detail="This key does not exist any more.")
    api_access.forget(ctx.user_id)
    return {"ok": True}


@router.post("/api-access/ask")
async def ask_for_more(payload: LimitRequest, ctx: AuthContext = Depends(require_auth_csrf)) -> dict[str, Any]:
    reason = payload.reason.strip()
    if len(reason) < 10:
        raise HTTPException(status_code=422, detail="Say in a sentence what you need it for.")
    now = await v7_db.afetch_one("SELECT per_minute, per_day FROM api_limits WHERE user_id = ?", (ctx.user_id,)) or {"per_minute": USUAL_MINUTE, "per_day": USUAL_DAY}
    if payload.per_minute <= now["per_minute"] and payload.per_day <= now["per_day"]:
        raise HTTPException(status_code=422, detail="That is not more than you have now.")
    title = f"{payload.per_minute} a minute, {payload.per_day:,} a day"
    return {"ok": True, "id": await add_request(ctx.user_id, "api_limit", title, reason, (payload.per_minute, payload.per_day))}


# ---- the owner -----------------------------------------------------------------------------------


@admin_router.get("")
async def all_requests(_: AuthContext = Depends(require_admin)) -> dict[str, Any]:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    rows = await v7_db.afetch_all(
        """
        SELECT r.id, r.kind, r.title, r.description, r.want_minute, r.want_day, r.status, r.answer, r.granted_minute, r.granted_day,
               r.created_at, r.decided_at, u.username, u.email, u.is_suspended,
               COALESCE(l.per_minute, ?) AS now_minute, COALESCE(l.per_day, ?) AS now_day,
               COALESCE((SELECT used FROM api_use WHERE user_id = r.user_id AND day = ?), 0) AS used_today
        FROM requests r JOIN users u ON u.id = r.user_id LEFT JOIN api_limits l ON l.user_id = r.user_id
        ORDER BY COALESCE(r.decided_at, r.created_at) DESC LIMIT 500
        """,
        (USUAL_MINUTE, USUAL_DAY, today),
    )
    return {
        "open": sorted((r for r in rows if r["status"] == "open"), key=lambda r: r["created_at"]),
        "archive": [r for r in rows if r["status"] != "open"],
        "archive_days": ARCHIVE_DAYS, "most_per_minute": MOST_MINUTE, "most_per_day": MOST_DAY,
    }


@admin_router.post("/{request_id}/decide")
async def decide(request_id: str, payload: Decision, ctx: AuthContext = Depends(require_admin_csrf)) -> dict[str, Any]:
    now = utc_now_iso()

    def write(books: OneConnection) -> str:
        row = books.fetch_one("SELECT * FROM requests WHERE id = ?", (request_id,))
        if row is None:
            raise HTTPException(status_code=404, detail="This request is gone. The person may have taken it back.")
        if row["status"] != "open":
            raise HTTPException(status_code=409, detail="This request is answered already.")
        grant = (payload.per_minute or row["want_minute"], payload.per_day or row["want_day"]) if payload.approve and row["kind"] == "api_limit" else (None, None)
        books.execute(
            "UPDATE requests SET status = ?, answer = ?, granted_minute = ?, granted_day = ?, decided_at = ?, tell_tries = 0 WHERE id = ?",
            ("approved" if payload.approve else "declined", payload.answer.strip(), *grant, now, request_id),
        )
        if grant[0]:
            books.execute(
                "INSERT INTO api_limits (user_id, per_minute, per_day, request_id, updated_at) VALUES (?, ?, ?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET "
                "per_minute = excluded.per_minute, per_day = excluded.per_day, request_id = excluded.request_id, updated_at = excluded.updated_at",
                (row["user_id"], *grant, request_id, now),
            )
        books.write_audit(actor_user_id=ctx.user_id, actor_label=ctx.actor_label, action="request_approved" if payload.approve else "request_declined", target_type="request", target_id=request_id)
        return str(row["user_id"])

    api_access.forget(await v7_db.awrite(write))
    return {"ok": True}


@admin_router.post("/{request_id}/revert")
async def revert(request_id: str, ctx: AuthContext = Depends(require_admin_csrf)) -> dict[str, Any]:
    """Open again. A higher limit that came from it is taken back. The person hears nothing unless the new answer is another one."""
    now = utc_now_iso()

    def write(books: OneConnection) -> str:
        row = books.fetch_one("SELECT * FROM requests WHERE id = ?", (request_id,))
        if row is None:
            raise HTTPException(status_code=404, detail="This request is no longer in the archive.")
        if row["status"] == "open":
            raise HTTPException(status_code=409, detail="This request is open already.")
        books.execute(
            "UPDATE requests SET status = 'open', answer = '', granted_minute = NULL, granted_day = NULL, decided_at = NULL, waiting_since = ?, reminders = 0, owner_told_at = ? WHERE id = ?",
            (now, row["owner_told_at"] or now, request_id),
        )
        books.execute("DELETE FROM api_limits WHERE user_id = ? AND request_id = ?", (row["user_id"], request_id))
        books.write_audit(actor_user_id=ctx.user_id, actor_label=ctx.actor_label, action="request_reverted", target_type="request", target_id=request_id)
        return str(row["user_id"])

    api_access.forget(await v7_db.awrite(write))
    return {"ok": True}


# ---- messages ------------------------------------------------------------------------------------


def _decision_of(row: dict[str, Any]) -> str:
    return f"{row['status']}:{row['granted_minute'] or ''}:{row['granted_day'] or ''}"


def _answer_for(row: dict[str, Any]) -> tuple[str, str] | None:
    """Title and text for the person, or nothing when they only see it in their account."""
    if row["kind"] == "api_limit":
        if row["status"] == "approved":
            return "Your API limit is higher now.", f"The owner approved your request: {row['granted_minute']:,} requests a minute and {row['granted_day']:,} a day."
        return "Your API limit stays as it is.", "The owner declined your request for a higher limit."
    if row["status"] == "approved":
        return "Your request is approved.", f"The owner approved your request: {row['title']}. It will come in the next release."
    if str(row["told"]).startswith("approved"):
        return "Your request was declined after all.", f"The owner changed the answer to your request: {row['title']}."
    return None


async def _send(user_id: str, address: str, title: str, words: str, *, label: str, path: str, tag: str, mailer: EmailManager, why: str = "", extra: str = "", rows: layout.Part = layout.Part("")) -> bool:
    """One email and one push. True when at least one of them arrived, or when there is nowhere to send to."""
    home = configured_address()
    why = why or "You get this because you sent a request to Plane Alerts." if path != "/admin-v7?tab=requests" else "You get this because you own this server."
    html = layout.letter(title, layout.text(words), *([layout.text(extra)] if extra else []), rows, *([layout.button(label, home + path)] if home else []), preview=words[:140], why=why)
    text = "\n\n".join(x for x in (title, words, extra, home + path if home else "") if x)
    push, mail = await asyncio.gather(
        notification_dispatcher.dispatch_to_user(user_id, FlightAlertPayload(title=title, body=words[:260], kind="request", url=path, tag=tag, urgency="normal", ttl_seconds=86400), only_channels={"webpush"}),
        mailer.send_email(EmailMessagePayload(to=address, subject=title.rstrip("."), text=text, html=html, from_email=DEFAULT_SUMMARY_FROM, from_name="Plane Alerts", purpose="request", user_id=user_id)),
        return_exceptions=True,
    )
    for part, result in (("push", push), ("email", mail)):
        if isinstance(result, BaseException):
            logger.warning("request_message_failed part=%s error=%s", part, result)
    return (not isinstance(push, BaseException) and push["total_delivered"] > 0) or (not isinstance(mail, BaseException) and mail.ok)


async def _tell_people(db: V7Database, mailer: EmailManager) -> int:
    rows = await db.afetch_all(
        "SELECT r.*, u.email FROM requests r JOIN users u ON u.id = r.user_id WHERE r.status != 'open' AND r.tell_tries < ? AND u.is_suspended = 0 "
        "AND r.told != r.status || ':' || COALESCE(r.granted_minute, '') || ':' || COALESCE(r.granted_day, '') LIMIT 50",
        (_TELL_TRIES,),
    )
    sent = 0
    for row in rows:
        words, decision = _answer_for(row), _decision_of(row)
        # Written down first: another round, or a restart in the middle, must not send it again.
        if not await db.aexecute("UPDATE requests SET told = ?, tell_tries = tell_tries + 1 WHERE id = ? AND told = ? AND status = ?", (decision, row["id"], row["told"], row["status"])) or words is None:
            continue
        path = "/app?tab=email" if row["kind"] == "api_limit" else "/app?tab=account"
        if await _send(row["user_id"], row["email"], *words, label="Open Plane Alerts", path=path, tag=f"pa-request-{row['id'][:8]}", mailer=mailer, extra=str(row["answer"])):
            sent += 1
        else:
            await db.aexecute("UPDATE requests SET told = ? WHERE id = ? AND told = ?", (row["told"], row["id"], decision))
    return sent


async def _tell_owner(db: V7Database, mailer: EmailManager, now: datetime) -> int:
    owners = await db.afetch_all("SELECT id, email FROM users WHERE role = 'owner' AND is_suspended = 0")
    rows = await db.afetch_all("SELECT r.*, u.username FROM requests r JOIN users u ON u.id = r.user_id WHERE r.status = 'open' ORDER BY r.created_at")
    if not owners or not rows:
        return 0
    stamp, hour_ago = now.isoformat(), (now - timedelta(hours=1)).isoformat()
    new = [row for row in rows if row["owner_told_at"] is None]
    lately = len({row["owner_told_at"] for row in rows if row["owner_told_at"] and row["owner_told_at"] > hour_ago})
    if new and lately >= _SINGLE_AN_HOUR and new[0]["created_at"] > hour_ago:
        new = []  # the rest of this hour comes together

    def due(row: dict[str, Any]) -> int:
        """How many reminders should have gone out by now. After a long time away that is one message, not three."""
        days = (now - datetime.fromisoformat(row["waiting_since"])).total_seconds() / 86400.0
        return sum(days >= after for after in REMIND_AFTER_DAYS)

    old = [row for row in rows if row["owner_told_at"] is not None and due(row) > row["reminders"]]
    sent = 0
    for batch, reminder in ((new, False), (old, True)):
        if not batch:
            continue

        def write(books: OneConnection, value: bool = True) -> None:
            for row in batch:
                told, count = (stamp, due(row)) if value else (row["owner_told_at"], row["reminders"])
                books.execute("UPDATE requests SET owner_told_at = ?, reminders = ? WHERE id = ?", (told if not reminder else row["owner_told_at"], count, row["id"]))

        await db.awrite(write)
        one = batch[0]
        if len(batch) == 1:
            title = "A request is still waiting." if reminder else "A new request."
            words = f"{one['username']} asks for: {one['title']}"
        else:
            title = f"{len(batch)} requests are still waiting." if reminder else f"{len(batch)} new requests."
            words = "Open the page to answer them."
        lines = layout.rows((row["title"], (row["username"], str(row["description"])[:200]), str(row["created_at"])[:10], ("API limit" if row["kind"] == "api_limit" else "Feature",)) for row in batch[:20])
        answers = [await _send(owner["id"], owner["email"], title, words, label="Answer", path="/admin-v7?tab=requests", tag="pa-requests", mailer=mailer, rows=lines) for owner in owners]
        if any(answers):
            sent += 1
        else:
            await db.awrite(lambda books: write(books, False))
    return sent


async def tell_owners(title: str, words: str, path: str, *, db: V7Database = v7_db, mailer: EmailManager = email_manager) -> bool:
    """Something the owner should know at once, by email and push."""
    owners = await db.afetch_all("SELECT id, email FROM users WHERE role = 'owner' AND is_suspended = 0")
    answers = [await _send(owner["id"], owner["email"], title, words, label="Have a look", path=path, tag="pa-owner", mailer=mailer, why="You get this because you own this server.") for owner in owners]
    return any(answers)


async def tell_everybody(*, db: V7Database = v7_db, mailer: EmailManager = email_manager, now: datetime | None = None) -> int:
    return await _tell_people(db, mailer) + await _tell_owner(db, mailer, now or datetime.now(timezone.utc))


async def requests_loop() -> None:
    while True:
        await asyncio.sleep(60.0)
        for step in (api_access.save, tell_everybody):
            try:
                await step()
            except Exception:
                logger.exception("requests_step_failed")
