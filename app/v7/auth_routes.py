"""Plane Alerts v7.0 Authentication, 6-Digit Email Verification & Session Routes."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hmac
import logging
import math
import os
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from app.config import settings
from app.v7.db import OneConnection, utc_now_iso, v7_db
from app.v7.first_owner import check_may_create_owner, owner_exists, setup_finished
from app.v7.password_desk import password_desk
from app.site_origins import is_our_site
from app.v7.captcha import captcha, second_site_key, site_key
from app.v7.security import (
    CSRF_COOKIE_NAME,
    AuthContext,
    NewSession,
    auth_rate_limiter,
    clear_auth_cookies,
    client_ip,
    client_network,
    dummy_password_verify,
    email_domain,
    from_home_network,
    generate_verification_code,
    get_optional_auth,
    hash_password,
    limit_network,
    network_of,
    normalize_email,
    normalize_username,
    require_auth,
    require_auth_csrf,
    sanitize_user,
    secret_vault,
    sha256_hex,
    validate_password_strength,
    validate_timezone,
    verify_password,
)
from app.v7.verification_dispatcher import dispatch_auth_code_email, next_code_at
from app.version import VERSION

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/auth", tags=["v7-auth"])

_RESEND_COOLDOWN_SECONDS = 60
_MAX_CODE_ATTEMPTS = 5
_CODES_A_DAY = 10
_ANSWER_WITHIN_S = 8.0
_UNCONFIRMED_NAME_HELD = timedelta(hours=24)


class BootstrapOwnerRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254)
    username: str = Field(..., min_length=3, max_length=32)
    password: str = Field(..., min_length=8, max_length=128)
    display_name: str = Field(default="", max_length=64)
    timezone: str = Field(default="UTC", max_length=64)
    setup_code: str = Field(default="", max_length=64)


class RegisterRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254)
    username: str = Field(..., min_length=3, max_length=32)
    password: str = Field(..., min_length=8, max_length=128)
    display_name: str = Field(default="", max_length=64)
    timezone: str = Field(default="UTC", max_length=64)
    invite_code: str = Field(default="", max_length=64)


class VerifyEmailRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254)
    code: str = Field(..., min_length=6, max_length=6, pattern=r"^\d{6}$")
    password: str = Field(default="", max_length=128, description="What was typed at sign-up, if it is still known")


class ResendCodeRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254)


class LoginRequest(BaseModel):
    identifier: str = Field(..., min_length=3, max_length=254, description="Email or username")
    password: str = Field(..., min_length=1, max_length=128)


class ForgotPasswordRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254)


class ResetPasswordRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254)
    code: str = Field(..., min_length=6, max_length=6, pattern=r"^\d{6}$")
    new_password: str = Field(..., min_length=8, max_length=128)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=128)
    new_password: str = Field(..., min_length=8, max_length=128)


class UpdateMeRequest(BaseModel):
    display_name: str | None = Field(default=None, max_length=64)
    timezone: str | None = Field(default=None, max_length=64)


def _dev_return_codes_enabled() -> bool:
    raw = os.getenv("V7_DEV_RETURN_VERIFICATION_CODE", "").strip().lower()
    if raw in {"1", "true", "yes"}:
        return True
    return bool(settings.v7_dev_return_verification_code)


def _seed_user_defaults(books: OneConnection, user_id: str, tz: str, now_iso: str) -> None:
    default_time = str(books.get_setting("default_summary_local_time", "08:00") or "08:00")
    default_min_rarity = int(books.get_setting("default_min_rarity_score", 60))
    books.execute(
        """
        INSERT OR IGNORE INTO user_rarity_settings (
            user_id, preset, min_rarity_score, updated_at
        ) VALUES (?, 'rare_and_first_time', ?, ?)
        """,
        (user_id, max(0, min(100, default_min_rarity)), now_iso),
    )
    books.execute(
        """
        INSERT INTO daily_summary_settings (
            user_id, enabled, send_local_time, timezone,
            deliver_push, deliver_email, max_planes, include_ai_narrative, updated_at
        ) VALUES (?, 0, ?, ?, 1, 1, 8, 1, ?)
        ON CONFLICT(user_id) DO UPDATE SET timezone = excluded.timezone
        """,
        (user_id, default_time, tz, now_iso),
    )


def _checked_email(raw: str) -> str:
    try:
        return normalize_email(raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _checked_account(payload: RegisterRequest | BootstrapOwnerRequest) -> tuple[str, str, str, str]:
    try:
        return (
            normalize_email(payload.email),
            normalize_username(payload.username),
            validate_password_strength(payload.password),
            validate_timezone(payload.timezone),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ── Codes ────────────────────────────────────────────────────────────────────


_on_their_way: dict[tuple[str, str, str], tuple[str, asyncio.Task[dict[str, Any]]]] = {}


async def _issue_verification_code(*, user_id: str, email: str, username: str, purpose: str) -> tuple[str, dict[str, Any]]:
    """Send a new code and say how that went, after a few seconds at the latest; sending goes on without us.

    Whoever asks again while a code is on its way gets the same one.
    """
    key = (user_id, purpose, email)
    waiting = _on_their_way.get(key)
    if waiting is None or waiting[1].done() or waiting[1].get_loop() is not asyncio.get_running_loop():
        code = generate_verification_code()
        waiting = (code, asyncio.create_task(_deliver_code(user_id, email, username, purpose, code)))
        waiting[1].add_done_callback(lambda _task: _on_their_way.pop(key, None))
        _on_their_way[key] = waiting
    code, task = waiting
    await asyncio.wait({task}, timeout=_ANSWER_WITHIN_S)
    return code, (task.result() if task.done() else {"status": "queued"})


async def _deliver_code(user_id: str, email: str, username: str, purpose: str, code: str) -> dict[str, Any]:
    ttl_min = max(5, min(60, int(settings.v7_verification_code_ttl_minutes)))

    def store(books: OneConnection) -> None:
        if books.fetch_one("SELECT 1 FROM users WHERE id = ? AND email = ?", (user_id, email)) is None:
            return  # the sign-up was corrected or removed meanwhile
        now = datetime.now(timezone.utc)
        _void_codes(books, user_id, purpose)
        books.execute(
            """
            INSERT INTO email_verifications (
                id, user_id, email, purpose, code_hash,
                attempts, max_attempts, expires_at, consumed_at, created_at
            ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, NULL, ?)
            """,
            (
                uuid4().hex,
                user_id,
                email,
                purpose,
                secret_vault.hmac_code(purpose, user_id, code),
                _MAX_CODE_ATTEMPTS,
                (now + timedelta(minutes=ttl_min)).isoformat(),
                now.isoformat(),
            ),
        )

    # A code counts from the moment the mail service has taken it. When that fails, the one before stays valid.
    shown_at_once = _dev_return_codes_enabled()
    if shown_at_once:
        await v7_db.awrite(store)
    delivery = await dispatch_auth_code_email(
        user_id=user_id,
        recipient_email=email,
        username=username,
        purpose=purpose,
        code=code,
        ttl_minutes=ttl_min,
        db=v7_db,
    )
    if not shown_at_once and delivery["status"] != "failed":
        await v7_db.awrite(store)
    return delivery


def _void_codes(books: OneConnection, user_id: str, purpose: str) -> None:
    books.execute(
        "UPDATE email_verifications SET consumed_at = ? WHERE user_id = ? AND purpose = ? AND consumed_at IS NULL",
        (utc_now_iso(), user_id, purpose),
    )


async def _seconds_until_next_code(user_id: str, purpose: str) -> int:
    """0 when another code may be sent to this person now."""
    now = datetime.now(timezone.utc)
    row = await v7_db.afetch_one(
        """
        SELECT COUNT(*) AS sent, MIN(created_at) AS first, MAX(created_at) AS latest FROM email_verifications
        WHERE user_id = ? AND purpose = ? AND created_at > ?
        """,
        (user_id, purpose, (now - timedelta(days=1)).isoformat()),
    )
    if not row or not row["sent"]:
        return 0
    if row["sent"] >= _CODES_A_DAY:
        free_at = datetime.fromisoformat(row["first"]) + timedelta(days=1)
    else:
        free_at = datetime.fromisoformat(row["latest"]) + timedelta(seconds=_RESEND_COOLDOWN_SECONDS)
    return max(0, math.ceil((free_at - now).total_seconds()))


def _limit_codes(request: Request) -> None:
    """The mail service allows a fixed number of emails a day. No single network may use up most of them."""
    limit_network(
        request, "codes", limit=40, window_seconds=86400,
        detail="Too many codes have been sent to your network today. Try again tomorrow or from another network.",
    )


def _spend_guess(books: OneConnection, user_id: str, purpose: str, code: str, now: datetime) -> HTTPException | None:
    """Compare with the newest code and count the guess. In one transaction, so that guesses sent together all count.

    It returns the refusal instead of raising it: raising would take the count back.
    """
    is_reset = purpose == "password_reset"
    name = "reset" if is_reset else "verification"
    record = books.fetch_one(
        """
        SELECT * FROM email_verifications
        WHERE user_id = ? AND purpose = ? AND consumed_at IS NULL
        ORDER BY created_at DESC LIMIT 1
        """,
        (user_id, purpose),
    )
    if record is None:
        nothing = "Invalid or expired reset code." if is_reset else "No active verification code found. Request a new code."
        return HTTPException(status_code=400, detail=nothing)
    if str(record["expires_at"]) <= now.isoformat():
        return HTTPException(status_code=400, detail=f"{name.capitalize()} code has expired. Request a new code.")
    remaining = int(record["max_attempts"]) - int(record["attempts"])
    if remaining <= 0:
        return HTTPException(status_code=429, detail=f"Too many incorrect attempts. Request a new {name} code.")
    if hmac.compare_digest(secret_vault.hmac_code(purpose, user_id, code), str(record["code_hash"])):
        books.execute("UPDATE email_verifications SET consumed_at = ? WHERE id = ?", (now.isoformat(), record["id"]))
        return None
    books.execute("UPDATE email_verifications SET attempts = attempts + 1 WHERE id = ?", (record["id"],))
    left = "" if is_reset else f" {remaining - 1} attempt(s) remaining."
    return HTTPException(status_code=400, detail=f"Incorrect {name} code.{left}")


def _told(delivery: dict[str, Any]) -> dict[str, Any]:
    """What somebody may know about their code: whether it left, and if not, when to try again. Not what the service said."""
    if delivery["status"] != "failed":
        return {"status": delivery["status"]}
    return {"status": "failed", "reason": str(delivery.get("reason") or ""), "retry_at": delivery.get("retry_at") or None}


def _no_code_message(reason: str, retry_at: str | None) -> str:
    if retry_at:
        return f"No more codes can be sent today. New ones go out from {datetime.fromisoformat(retry_at):%H:%M} UTC on."
    if reason == "not_set_up":
        return "This server cannot send emails yet. Its owner has to set up a sender first."
    if reason == "refused":
        return "The email service did not take the message. Check the address, or try again later."
    return "The email service is not answering, so no code could be sent. Try again in a few minutes."


def _no_code(reason: str, retry_at: str | None) -> HTTPException:
    wait_s = 120.0
    if retry_at:
        wait_s = max(1.0, (datetime.fromisoformat(retry_at) - datetime.now(timezone.utc)).total_seconds())
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={"code": "no_code", "message": _no_code_message(reason, retry_at), "retry_at": retry_at},
        headers={"Retry-After": str(math.ceil(wait_s))},
    )


# ── Accounts ─────────────────────────────────────────────────────────────────


@router.get("/config")
async def auth_public_config(request: Request, response: Response) -> dict[str, Any]:
    """Non-sensitive auth & signup capabilities consumed by the login/register GUI."""
    response.headers["Cache-Control"] = "no-store"
    sys_cfg, has_owner, code_at, current = await asyncio.gather(
        v7_db.aget_all_settings(), owner_exists(), next_code_at(), get_optional_auth(request)
    )
    return {
        "version": VERSION,
        "needs_initial_owner_setup": not has_owner,
        "setup_code_needed": not has_owner and not from_home_network(request),
        "public_signups_enabled": bool(sys_cfg.get("public_signups_enabled", True)),
        "require_email_verification": bool(sys_cfg.get("require_email_verification", True)),
        "invite_only_mode": bool(sys_cfg.get("invite_only_mode", False)),
        "maintenance_mode": bool(sys_cfg.get("maintenance_mode", False)),
        "maintenance_message": str(sys_cfg.get("maintenance_message") or ""),
        "read_only_lockdown": bool(sys_cfg.get("read_only_lockdown", False)),
        "exposure_mode": str(sys_cfg.get("exposure_mode") or settings.v7_exposure_mode or "lan_only"),
        "email_codes": {"available": code_at is None, "retry_at": code_at or None},
        "captcha_site_key": site_key(),
        "captcha_second_site_key": second_site_key(),
        "authenticated": current is not None,
        # A site at another address cannot read our cookie. Pages that are not ours never get to see this answer with a sign-in in it.
        "csrf_token": request.cookies.get(CSRF_COOKIE_NAME) or None if current is not None and is_our_site(request.scope) else None,
    }


_HOLDERS_SQL = "SELECT * FROM users WHERE email = ? OR username = ?"


def _never_confirmed(row: dict[str, Any]) -> bool:
    """A sign-up whose email was never confirmed and that nobody has used."""
    return not row["is_verified"] and not row["is_suspended"] and row["role"] == "user" and row["last_login_at"] is None


def _check_free(holders: list[dict[str, Any]], email: str, now: datetime, same_person: frozenset[str] = frozenset()) -> None:
    """An unconfirmed sign-up gives way to the same email, to the same person (it knows the password) and after a day."""
    held_since = (now - _UNCONFIRMED_NAME_HELD).isoformat()
    for row in holders:
        same_email = str(row["email"]).lower() == email
        if _never_confirmed(row) and (same_email or row["password_hash"] in same_person or str(row["updated_at"]) < held_since):
            continue
        if same_email:
            raise HTTPException(status_code=409, detail="An account with that email already exists.")
        raise HTTPException(status_code=409, detail="That username is already taken.")


def _save_account(
    books: OneConnection, holders: list[dict[str, Any]], *, email: str, username: str, display_name: str,
    password_hash: str, role: str, verified: bool, tz: str, now: str,
) -> tuple[str, bool]:
    """Save a new account, or the same sign-up again with what was typed now. Returns its id and whether it is new."""
    mine = next((row for row in holders if str(row["email"]).lower() == email), None)
    for row in holders:
        if row is not mine:
            books.execute("DELETE FROM users WHERE id = ?", (row["id"],))
    user_id = str(mine["id"]) if mine else uuid4().hex
    books.execute(
        """
        INSERT INTO users (
            id, email, username, display_name, password_hash, role,
            is_verified, is_suspended, timezone, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            username = excluded.username, display_name = excluded.display_name, password_hash = excluded.password_hash,
            role = excluded.role, is_verified = excluded.is_verified, timezone = excluded.timezone, updated_at = excluded.updated_at
        """,
        (user_id, email, username, display_name, password_hash, role, 1 if verified else 0, tz, now, now),
    )
    _seed_user_defaults(books, user_id, tz, now)
    return user_id, mine is None


@router.post("/bootstrap-owner", status_code=status.HTTP_201_CREATED)
async def bootstrap_owner(
    payload: BootstrapOwnerRequest,
    request: Request,
    response: Response,
) -> dict[str, Any]:
    """One-time first-run Owner creation, from the home network or with the setup code."""
    limit_network(request, "bootstrap", limit=10, window_seconds=300)
    already_done = HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Initial owner setup has already been completed.")
    if await owner_exists():
        raise already_done
    await check_may_create_owner(request, payload.setup_code)
    email, username, password, tz = _checked_account(payload)
    pw_hash = await password_desk.run(hash_password, password)
    now, session = datetime.now(timezone.utc), NewSession.of(request)

    def save(books: OneConnection) -> dict[str, Any] | None:
        if books.fetch_scalar("SELECT EXISTS (SELECT 1 FROM users WHERE role = 'owner')"):
            raise already_done
        holders = books.fetch_all(_HOLDERS_SQL, (email, username))
        _check_free(holders, email, now)
        user_id, _ = _save_account(
            books, holders, email=email, username=username, display_name=payload.display_name.strip() or username,
            password_hash=pw_hash, role="owner", verified=True, tz=tz, now=now.isoformat(),
        )
        session.save(books, user_id)
        books.write_audit(
            action="bootstrap_owner",
            actor_user_id=user_id,
            actor_label=f"{username} (owner)",
            target_type="user",
            target_id=user_id,
            ip_address=client_ip(request),
            details={"email": email},
        )
        return books.fetch_one("SELECT * FROM users WHERE id = ?", (user_id,))

    user_row = await v7_db.awrite(save)
    assert user_row is not None
    await setup_finished()
    return {"user": sanitize_user(user_row), **session.hand_over(request, response)}


def _check_open(sys_cfg: dict[str, Any], invite_code: str, email: str) -> None:
    """Whether this server takes this sign-up at all."""
    if bool(sys_cfg.get("read_only_lockdown", False)):
        raise HTTPException(status_code=503, detail="Platform is temporarily in read-only maintenance mode.")
    if bool(sys_cfg.get("maintenance_mode", False)):
        msg = str(sys_cfg.get("maintenance_message") or "Registration is paused for maintenance.")
        raise HTTPException(status_code=503, detail=msg)
    invite_only = bool(sys_cfg.get("invite_only_mode", False))
    if not bool(sys_cfg.get("public_signups_enabled", True)) and not invite_only:
        raise HTTPException(status_code=403, detail="Public registrations are currently disabled by the administrator.")
    if invite_only and not invite_code:
        raise HTTPException(status_code=403, detail="An invite code is required to register.")

    domain = email_domain(email)
    allowed_domains = [str(d).strip().lower() for d in (sys_cfg.get("allowed_email_domains") or []) if str(d).strip()]
    blocked_domains = [str(d).strip().lower() for d in (sys_cfg.get("blocked_email_domains") or []) if str(d).strip()]
    if allowed_domains and domain not in allowed_domains:
        raise HTTPException(status_code=403, detail="Email domain is not permitted on this server.")
    if domain in blocked_domains:
        raise HTTPException(status_code=403, detail="Disposable or blocked email domains are not permitted.")


def _use_invite(books: OneConnection, code: str, now: datetime, *, is_new: bool) -> str:
    """Somebody who signs up again before confirming has already used the invite: it does not count twice."""
    row = books.fetch_one("SELECT * FROM invite_codes WHERE code_hash = ?", (sha256_hex(code),))
    if row is None or row["revoked_at"] is not None:
        raise HTTPException(status_code=403, detail="Invalid or revoked invite code.")
    if row["expires_at"] and str(row["expires_at"]) <= now.isoformat():
        raise HTTPException(status_code=403, detail="Invite code has expired.")
    if is_new:
        if int(row["used_count"]) >= int(row["max_uses"]):
            raise HTTPException(status_code=403, detail="Invite code has already been used.")
        books.execute("UPDATE invite_codes SET used_count = used_count + 1 WHERE id = ?", (row["id"],))
    return str(row["id"])


@router.post("/register", status_code=status.HTTP_201_CREATED)
async def register_user(
    payload: RegisterRequest,
    request: Request,
    response: Response,
    _: None = Depends(captcha),
) -> dict[str, Any]:
    """Open user registration with admin-configurable toggles, invite codes & 6-digit verification.

    Until the email is confirmed, the same sign-up can be sent again: it takes the newest values and gets a new code.
    """
    limit_network(request, "register:try", limit=150, window_seconds=300)
    email, username, password, tz = _checked_account(payload)
    invite_code = payload.invite_code.strip().upper()
    sys_cfg, holders = await v7_db.aread(
        lambda books: (books.get_all_settings(), books.fetch_all(_HOLDERS_SQL, (email, username)))
    )
    _check_open(sys_cfg, invite_code, email)
    now = datetime.now(timezone.utc)

    # Somebody who mistyped the address signs up again with the same name and password. That must work at once.
    same_person = set()
    for row in holders:
        if _never_confirmed(row) and str(row["email"]).lower() != email:
            if await password_desk.run(verify_password, password, str(row["password_hash"])):
                same_person.add(row["password_hash"])
    _check_free(holders, email, now, frozenset(same_person))

    pw_hash = await password_desk.run(hash_password, password)
    require_verification = bool(sys_cfg.get("require_email_verification", True))
    too_many = "Many people on your network have just signed up. Try again in a few minutes."
    limit_network(request, "register", limit=30, window_seconds=300, detail=too_many)
    auth_rate_limiter.enforce(f"register:email:{email}", limit=6, window_seconds=600)
    if require_verification:
        _limit_codes(request)
    max_users_cap = int(sys_cfg.get("max_users_cap") or 0)
    session = None if require_verification else NewSession.of(request)

    def save(books: OneConnection) -> dict[str, Any] | None:
        current = books.fetch_all(_HOLDERS_SQL, (email, username))
        _check_free(current, email, now, frozenset(same_person))
        if max_users_cap > 0 and int(books.fetch_scalar("SELECT COUNT(*) FROM users")) - len(current) >= max_users_cap:
            raise HTTPException(status_code=403, detail="Maximum user capacity reached on this server.")
        invite_id = None
        if bool(sys_cfg.get("invite_only_mode", False)):
            invite_id = _use_invite(books, invite_code, now, is_new=not current)
        user_id, _ = _save_account(
            books, current, email=email, username=username, display_name=payload.display_name.strip() or username,
            password_hash=pw_hash, role="user", verified=not require_verification, tz=tz, now=now.isoformat(),
        )
        if session is not None:
            session.save(books, user_id)
        books.write_audit(
            action="user_registered",
            actor_user_id=user_id,
            actor_label=f"{username} (user)",
            target_type="user",
            target_id=user_id,
            ip_address=client_ip(request),
            details={"email": email, "require_verification": require_verification, "invite_id": invite_id},
        )
        return books.fetch_one("SELECT * FROM users WHERE id = ?", (user_id,))

    user_row = await v7_db.awrite(save)
    assert user_row is not None
    if session is not None:
        return {"status": "authenticated", "user": sanitize_user(user_row), **session.hand_over(request, response)}

    show_code = _dev_return_codes_enabled()
    code, delivery = "", {"status": "sent"}
    wait_s = await _seconds_until_next_code(str(user_row["id"]), "signup")
    message = "Account created. We sent a code to your email a moment ago. Enter it here."
    if wait_s > _RESEND_COOLDOWN_SECONDS:
        message = "Account created. We have sent you many codes today. Use the newest one, or ask for another tomorrow."
    if show_code or not wait_s:
        code, delivery = await _issue_verification_code(
            user_id=str(user_row["id"]), email=email, username=username, purpose="signup"
        )
        message = "Account created. Enter the 6-digit verification code sent to your email."
    told = _told(delivery)
    if told["status"] == "queued":
        message = "Account created. Your code is on its way; right now that can take a few minutes."
    elif told["status"] == "failed":
        message = f"Your account is saved, but it still needs a code. {_no_code_message(told['reason'], told['retry_at'])}"
    result: dict[str, Any] = {
        "status": "verification_required",
        "message": message,
        "user": sanitize_user(user_row),
        "email_delivery": told,
    }
    if show_code:
        result["dev_verification_code"] = code
    return result


@router.post("/verify-email")
async def verify_email_code(
    payload: VerifyEmailRequest,
    request: Request,
    response: Response,
) -> dict[str, Any]:
    """Verify a user's 6-digit signup code and immediately sign them in."""
    limit_network(request, "verify", limit=100, window_seconds=300)
    email, now, session = _checked_email(payload.email), datetime.now(timezone.utc), NewSession.of(request)

    # Anybody can sign up again with an unconfirmed email and another password. Only the owner of the mailbox gets the
    # code, so the password typed together with it is the one that counts.
    seen = await v7_db.afetch_one("SELECT * FROM users WHERE email = ?", (email,))
    new_hash = ""
    if payload.password and seen and _never_confirmed(seen) and seen["updated_at"] != seen["created_at"]:
        if not await password_desk.run(verify_password, payload.password, str(seen["password_hash"]), urgent=True):
            new_hash = await password_desk.run(hash_password, payload.password, urgent=True)

    def confirm(books: OneConnection) -> dict[str, Any] | HTTPException:
        user = books.fetch_one("SELECT * FROM users WHERE email = ?", (email,))
        if user is None:
            return HTTPException(status_code=400, detail="Invalid or expired verification code.")
        if bool(user["is_suspended"]):
            return HTTPException(status_code=403, detail="Account is suspended.")
        if bool(user["is_verified"]):
            return HTTPException(status_code=409, detail="Email is already verified. Please sign in.")
        user_id = str(user["id"])
        refusal = _spend_guess(books, user_id, "signup", payload.code, now)
        if refusal is not None:
            return refusal
        books.execute(
            "UPDATE users SET is_verified = 1, password_hash = ?, updated_at = ? WHERE id = ?",
            (new_hash or user["password_hash"], now.isoformat(), user_id),
        )
        session.save(books, user_id)
        books.write_audit(
            action="email_verified",
            actor_user_id=user_id,
            actor_label=f"{user['username']} ({user['role']})",
            target_type="user",
            target_id=user_id,
            ip_address=client_ip(request),
        )
        return books.fetch_one("SELECT * FROM users WHERE id = ?", (user_id,)) or user

    confirmed = await v7_db.awrite(confirm)
    if isinstance(confirmed, HTTPException):
        raise confirmed
    return {"status": "verified", "user": sanitize_user(confirmed), **session.hand_over(request, response)}


@router.post("/resend-code")
async def resend_verification_code(
    payload: ResendCodeRequest,
    request: Request,
) -> dict[str, Any]:
    limit_network(request, "resend", limit=30, window_seconds=300)
    email = _checked_email(payload.email)
    user = await v7_db.afetch_one("SELECT * FROM users WHERE email = ?", (email,))
    if not user or bool(user["is_verified"]) or bool(user["is_suspended"]):
        # Non-enumerating response
        return {"status": "ok", "message": "If an unverified account exists for that email, a new 6-digit code has been sent."}

    wait_s = await _seconds_until_next_code(str(user["id"]), "signup")
    if wait_s:
        raise HTTPException(
            status_code=429,
            detail=f"Please wait {wait_s}s before requesting another code." if wait_s <= _RESEND_COOLDOWN_SECONDS
            else "We have sent you many codes today. Use the newest one, or try again tomorrow.",
            headers={"Retry-After": str(wait_s)},
        )
    _limit_codes(request)
    code, delivery = await _issue_verification_code(
        user_id=str(user["id"]),
        email=str(user["email"]),
        username=str(user["username"]),
        purpose="signup",
    )
    told = _told(delivery)
    if told["status"] == "failed" and not _dev_return_codes_enabled():
        raise _no_code(told["reason"], told["retry_at"])
    resp: dict[str, Any] = {
        "status": "ok",
        "message": "A new 6-digit verification code has been sent." if told["status"] == "sent"
        else "Your code is on its way; right now that can take a few minutes.",
        "email_delivery": told,
    }
    if _dev_return_codes_enabled():
        resp["dev_verification_code"] = code
    return resp


async def _signed_in_from(user_id: str, network: str) -> bool:
    rows = await v7_db.afetch_all("SELECT DISTINCT ip_address FROM sessions WHERE user_id = ? LIMIT 200", (user_id,))
    return any(network_of(str(row["ip_address"])) == network for row in rows)


@router.post("/login")
async def login_user(
    payload: LoginRequest,
    request: Request,
    response: Response,
    _: None = Depends(captcha),
) -> dict[str, Any]:
    ident = payload.identifier.strip()
    user = await v7_db.afetch_one(
        "SELECT * FROM users WHERE email = ? OR username = ? LIMIT 1",
        (ident.lower(), ident),
    )

    # Only wrong passwords count. They lock out the network they come from, not the person the account belongs to. When
    # guesses arrive from everywhere, places from which this person has signed in before still get through.
    who, network = str(user["id"]) if user else ident.lower(), client_network(request)
    slow_down = "Too many wrong passwords. Wait a few minutes, or reset your password."
    here, account_here, account = f"login:{network}", f"login:{network}:{who}", f"login:all:{who}"
    auth_rate_limiter.enforce(here, limit=60, window_seconds=300, detail=slow_down)
    auth_rate_limiter.enforce(account_here, limit=10, window_seconds=300, detail=slow_down)
    if not auth_rate_limiter.check(account, limit=100, window_seconds=3600)[0]:
        if user is None or not await _signed_in_from(who, network):
            raise HTTPException(status_code=429, detail=slow_down, headers={"Retry-After": "900"})

    wrong = False
    try:
        if user is None:
            await password_desk.run(dummy_password_verify, payload.password, urgent=True)
            wrong = True
        else:
            wrong = not await password_desk.run(verify_password, payload.password, str(user["password_hash"]), urgent=True)
    finally:
        if not wrong:
            for key in (here, account_here, account):
                auth_rate_limiter.give_back(key)
    if user is None or wrong:
        if user is not None:
            entry = {
                "action": "login_failed", "actor_user_id": who, "actor_label": f"{user['username']} ({user['role']})",
                "target_type": "user", "target_id": who, "ip_address": client_ip(request), "details": {"reason": "bad_password"},
            }
            v7_db.write_soon(lambda books: books.write_audit(**entry))
        raise HTTPException(status_code=401, detail="Invalid email/username or password.")

    if bool(user["is_suspended"]):
        reason = str(user.get("suspended_reason") or "Account suspended by administrator.")
        raise HTTPException(
            status_code=403,
            detail={"code": "account_suspended", "message": reason},
        )

    if not bool(user["is_verified"]) and bool(await v7_db.aget_setting("require_email_verification", True)):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "email_not_verified",
                "message": "Please verify your email address with the 6-digit code before signing in.",
                "email": str(user["email"]),
            },
        )

    session = NewSession.of(request)

    def save(books: OneConnection) -> dict[str, Any] | None:
        session.save(books, who)
        books.write_audit(
            action="login_success",
            actor_user_id=who,
            actor_label=f"{user['username']} ({user['role']})",
            target_type="session",
            target_id=session.id,
            ip_address=client_ip(request),
        )
        return books.fetch_one("SELECT * FROM users WHERE id = ?", (who,))

    refreshed = await v7_db.awrite(save)
    assert refreshed is not None
    return {"user": sanitize_user(refreshed), **session.hand_over(request, response)}


@router.post("/logout")
async def logout_user(
    request: Request,
    response: Response,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    def save(books: OneConnection) -> None:
        books.execute("UPDATE sessions SET revoked_at = ? WHERE id = ?", (utc_now_iso(), ctx.session["id"]))
        books.write_audit(
            action="logout",
            actor_user_id=ctx.user_id,
            actor_label=ctx.actor_label,
            target_type="session",
            target_id=str(ctx.session["id"]),
            ip_address=client_ip(request),
        )

    await v7_db.awrite(save)
    clear_auth_cookies(response, request)
    return {"ok": True}


@router.post("/logout-all")
async def logout_all_sessions(
    request: Request,
    response: Response,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    def save(books: OneConnection) -> int:
        revoked = _revoke_sessions(books, ctx.user_id)
        books.write_audit(
            action="logout_all_sessions",
            actor_user_id=ctx.user_id,
            actor_label=ctx.actor_label,
            target_type="user",
            target_id=ctx.user_id,
            ip_address=client_ip(request),
            details={"revoked_count": revoked},
        )
        return revoked

    revoked = await v7_db.awrite(save)
    clear_auth_cookies(response, request)
    return {"ok": True, "revoked_sessions": revoked}


def _revoke_sessions(books: OneConnection, user_id: str, *, but: str = "") -> int:
    return int(books.execute(
        "UPDATE sessions SET revoked_at = ? WHERE user_id = ? AND id != ? AND revoked_at IS NULL", (utc_now_iso(), user_id, but)
    ).rowcount)


def _set_password(books: OneConnection, user_id: str, password_hash: str, *, keep_session: str = "") -> None:
    """A new password ends everything that still worked with the old one: other sign-ins and codes under way."""
    books.execute("UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?", (password_hash, utc_now_iso(), user_id))
    _void_codes(books, user_id, "password_reset")
    _revoke_sessions(books, user_id, but=keep_session)


@router.post("/forgot-password")
async def forgot_password(
    payload: ForgotPasswordRequest,
    request: Request,
    background: BackgroundTasks,
    _: None = Depends(captcha),
) -> dict[str, Any]:
    limit_network(request, "forgot", limit=30, window_seconds=300)
    email = _checked_email(payload.email)
    code_at = await next_code_at()
    if code_at is not None:
        # The same for everybody, so it tells nothing about the account.
        raise _no_code("" if code_at else "not_set_up", code_at or None)
    _limit_codes(request)

    user = await v7_db.afetch_one("SELECT * FROM users WHERE email = ?", (email,))
    resp: dict[str, Any] = {
        "status": "ok",
        "message": "If an active account exists for that email, a 6-digit password reset code is on its way.",
    }
    # One network alone cannot use up all the codes a person may get in a day.
    may_ask = user is not None and auth_rate_limiter.check(
        f"forgot:{client_network(request)}:{user['id']}", limit=5, window_seconds=86400
    )[0]
    if user and may_ask and not bool(user["is_suspended"]) and not await _seconds_until_next_code(str(user["id"]), "password_reset"):
        issue = {
            "user_id": str(user["id"]),
            "email": str(user["email"]),
            "username": str(user["username"]),
            "purpose": "password_reset",
        }
        # Both happen after the response, so neither its content nor its timing reveals an account.
        background.add_task(
            v7_db.awrite_audit,
            action="password_reset_requested",
            actor_user_id=str(user["id"]),
            actor_label=f"{user['username']} ({user['role']})",
            target_type="user",
            target_id=str(user["id"]),
            ip_address=client_ip(request),
        )
        if _dev_return_codes_enabled():
            code, _ = await _issue_verification_code(**issue)
            resp["dev_reset_code"] = code
        else:
            background.add_task(_issue_verification_code, **issue)
    return resp


@router.post("/reset-password")
async def reset_password(
    payload: ResetPasswordRequest,
    request: Request,
) -> dict[str, Any]:
    limit_network(request, "reset", limit=60, window_seconds=300)
    email, now = _checked_email(payload.email), datetime.now(timezone.utc)
    try:
        new_pw = validate_password_strength(payload.new_password)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    open_code = await v7_db.afetch_scalar(
        """
        SELECT 1 FROM users u JOIN email_verifications v ON v.user_id = u.id
        WHERE u.email = ? AND v.purpose = 'password_reset' AND v.consumed_at IS NULL LIMIT 1
        """,
        (email,),
    )
    if not open_code:
        raise HTTPException(status_code=400, detail="Invalid or expired reset code.")
    new_hash = await password_desk.run(hash_password, new_pw, urgent=True)

    def save(books: OneConnection) -> HTTPException | None:
        user = books.fetch_one("SELECT * FROM users WHERE email = ?", (email,))
        if user is None or bool(user["is_suspended"]):
            return HTTPException(status_code=400, detail="Invalid or expired reset code.")
        user_id = str(user["id"])
        refusal = _spend_guess(books, user_id, "password_reset", payload.code, now)
        if refusal is not None:
            return refusal
        _set_password(books, user_id, new_hash)
        books.execute("UPDATE users SET is_verified = 1 WHERE id = ?", (user_id,))
        books.write_audit(
            action="password_reset_completed",
            actor_user_id=user_id,
            actor_label=f"{user['username']} ({user['role']})",
            target_type="user",
            target_id=user_id,
            ip_address=client_ip(request),
        )
        return None

    refusal = await v7_db.awrite(save)
    if refusal is not None:
        raise refusal
    return {"ok": True, "message": "Password updated and all prior sessions revoked. Please sign in."}


@router.post("/change-password")
async def change_password(
    payload: ChangePasswordRequest,
    request: Request,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    try:
        new_pw = validate_password_strength(payload.new_password)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    guesses = f"change-password:{ctx.user_id}"
    auth_rate_limiter.enforce(guesses, limit=10, window_seconds=300)
    row = await v7_db.afetch_one("SELECT password_hash FROM users WHERE id = ?", (ctx.user_id,))
    if not row or not await password_desk.run(verify_password, payload.current_password, str(row["password_hash"]), urgent=True):
        raise HTTPException(status_code=401, detail="Current password is incorrect.")
    auth_rate_limiter.give_back(guesses)
    new_hash = await password_desk.run(hash_password, new_pw, urgent=True)

    def save(books: OneConnection) -> None:
        _set_password(books, ctx.user_id, new_hash, keep_session=str(ctx.session["id"]))
        books.write_audit(
            action="password_changed",
            actor_user_id=ctx.user_id,
            actor_label=ctx.actor_label,
            target_type="user",
            target_id=ctx.user_id,
            ip_address=client_ip(request),
        )

    await v7_db.awrite(save)
    return {"ok": True}


@router.get("/me")
async def get_me(ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
    tg = await v7_db.afetch_one("SELECT telegram_user_id, telegram_username, enabled, linked_at FROM legacy_telegram_links WHERE user_id = ?", (ctx.user_id,))
    push_count = int(
        await v7_db.afetch_scalar(
            "SELECT COUNT(*) FROM push_subscriptions WHERE user_id = ? AND is_active = 1",
            (ctx.user_id,),
            0,
        )
        or 0
    )
    node_count = int(
        await v7_db.afetch_scalar(
            "SELECT COUNT(*) FROM linked_nodes WHERE user_id = ?",
            (ctx.user_id,),
            0,
        )
        or 0
    )
    return {
        "user": sanitize_user(ctx.user),
        "session": {
            "id": ctx.session["id"],
            "device_label": ctx.session["device_label"],
            "expires_at": ctx.session["expires_at"],
        },
        "connected_push_devices": push_count,
        "paired_nodes": node_count,
        "legacy_telegram": tg,
    }


@router.patch("/me")
async def update_me(
    payload: UpdateMeRequest,
    request: Request,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    updates: list[str] = []
    params: list[Any] = []
    if payload.display_name is not None:
        updates.append("display_name = ?")
        params.append(payload.display_name.strip()[:64])
    if payload.timezone is not None:
        try:
            tz = validate_timezone(payload.timezone)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        updates.append("timezone = ?")
        params.append(tz)
        # Keep daily summary timezone synced if not diverged
        await v7_db.aexecute(
            "UPDATE daily_summary_settings SET timezone = ?, updated_at = ? WHERE user_id = ?",
            (tz, utc_now_iso(), ctx.user_id),
        )

    if updates:
        updates.append("updated_at = ?")
        params.append(utc_now_iso())
        params.append(ctx.user_id)
        await v7_db.aexecute(f"UPDATE users SET {', '.join(updates)} WHERE id = ?", tuple(params))

    refreshed = await v7_db.afetch_one("SELECT * FROM users WHERE id = ?", (ctx.user_id,))
    assert refreshed is not None
    return {"user": sanitize_user(refreshed)}


@router.get("/sessions")
async def list_my_sessions(ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
    rows = await v7_db.afetch_all(
        """
        SELECT id, ip_address, device_label, created_at, last_seen_at, expires_at
        FROM sessions
        WHERE user_id = ? AND revoked_at IS NULL AND expires_at > ?
        ORDER BY last_seen_at DESC
        """,
        (ctx.user_id, utc_now_iso()),
    )
    current_id = ctx.session["id"]
    return {
        "sessions": [
            {**r, "is_current": r["id"] == current_id}
            for r in rows
        ]
    }


@router.delete("/sessions/{session_id}")
async def revoke_my_session(
    session_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    updated = await v7_db.aexecute(
        "UPDATE sessions SET revoked_at = ? WHERE id = ? AND user_id = ? AND revoked_at IS NULL",
        (utc_now_iso(), session_id, ctx.user_id),
    )
    if updated == 0:
        raise HTTPException(status_code=404, detail="Active session not found.")
    return {"ok": True, "session_id": session_id}
