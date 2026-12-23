"""Plane Alerts v7.0 Authentication, 6-Digit Email Verification & Session Routes."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hmac
import logging
import os
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from app.config import settings
from app.v7.db import utc_now_iso, v7_db
from app.v7.security import (
    AuthContext,
    auth_rate_limiter,
    clear_auth_cookies,
    client_ip,
    create_user_session,
    dummy_password_verify,
    email_domain,
    generate_verification_code,
    get_optional_auth,
    hash_password,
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
from app.v7.verification_dispatcher import dispatch_auth_code_email
from app.version import VERSION

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/auth", tags=["v7-auth"])

_RESEND_COOLDOWN_SECONDS = 60
_MAX_CODE_ATTEMPTS = 5


class BootstrapOwnerRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254)
    username: str = Field(..., min_length=3, max_length=32)
    password: str = Field(..., min_length=8, max_length=128)
    display_name: str = Field(default="", max_length=64)
    timezone: str = Field(default="UTC", max_length=64)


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


def _seed_user_defaults(conn, user_id: str, tz: str, now_iso: str) -> None:
    default_time = str(v7_db.get_setting("default_summary_local_time", "08:00") or "08:00")
    default_min_rarity = int(v7_db.get_setting("default_min_rarity_score", 60) or 60)
    conn.execute(
        """
        INSERT OR IGNORE INTO user_rarity_settings (
            user_id, preset, min_rarity_score, updated_at
        ) VALUES (?, 'rare_and_first_time', ?, ?)
        """,
        (user_id, max(0, min(100, default_min_rarity)), now_iso),
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO daily_summary_settings (
            user_id, enabled, send_local_time, timezone,
            deliver_push, deliver_email, max_planes, include_ai_narrative, updated_at
        ) VALUES (?, 0, ?, ?, 1, 1, 8, 1, ?)
        """,
        (user_id, default_time, tz, now_iso),
    )


async def _issue_verification_code(
    *,
    user_id: str,
    email: str,
    username: str,
    purpose: str,
) -> tuple[str, dict[str, Any]]:
    now = datetime.now(timezone.utc)
    ttl_min = max(5, min(60, int(settings.v7_verification_code_ttl_minutes)))
    expires = now + timedelta(minutes=ttl_min)
    code = generate_verification_code()
    code_hash = secret_vault.hmac_code(purpose, user_id, code)

    def _store() -> None:
        with v7_db.connection(write=True) as conn:
            conn.execute(
                """
                UPDATE email_verifications
                SET consumed_at = ?
                WHERE user_id = ? AND purpose = ? AND consumed_at IS NULL
                """,
                (now.isoformat(), user_id, purpose),
            )
            conn.execute(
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
                    code_hash,
                    _MAX_CODE_ATTEMPTS,
                    expires.isoformat(),
                    now.isoformat(),
                ),
            )

    import asyncio

    await asyncio.to_thread(_store)
    delivery = await dispatch_auth_code_email(
        user_id=user_id,
        recipient_email=email,
        username=username,
        purpose=purpose,
        code=code,
        ttl_minutes=ttl_min,
        db=v7_db,
    )
    return code, delivery


@router.get("/config")
async def auth_public_config(request: Request) -> dict[str, Any]:
    """Non-sensitive auth & signup capabilities consumed by the login/register GUI."""
    sys_cfg = v7_db.get_all_settings()
    user_count = int(await v7_db.afetch_scalar("SELECT COUNT(*) FROM users", (), 0) or 0)
    current = await get_optional_auth(request)
    return {
        "version": VERSION,
        "needs_initial_owner_setup": user_count == 0,
        "public_signups_enabled": bool(sys_cfg.get("public_signups_enabled", True)),
        "require_email_verification": bool(sys_cfg.get("require_email_verification", True)),
        "invite_only_mode": bool(sys_cfg.get("invite_only_mode", False)),
        "maintenance_mode": bool(sys_cfg.get("maintenance_mode", False)),
        "maintenance_message": str(sys_cfg.get("maintenance_message") or ""),
        "read_only_lockdown": bool(sys_cfg.get("read_only_lockdown", False)),
        "exposure_mode": str(sys_cfg.get("exposure_mode") or settings.v7_exposure_mode or "lan_only"),
        "authenticated": current is not None,
    }


@router.post("/bootstrap-owner", status_code=status.HTTP_201_CREATED)
async def bootstrap_owner(
    payload: BootstrapOwnerRequest,
    request: Request,
    response: Response,
) -> dict[str, Any]:
    """One-time first-run Owner creation when the database has zero users."""
    ip = client_ip(request)
    auth_rate_limiter.enforce(f"bootstrap:{ip}", limit=10, window_seconds=300)

    try:
        email = normalize_email(payload.email)
        username = normalize_username(payload.username)
        password = validate_password_strength(payload.password)
        tz = validate_timezone(payload.timezone)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    pw_hash = await asyncio.to_thread(hash_password, password)
    user_id = uuid4().hex
    now = utc_now_iso()
    display_name = payload.display_name.strip() or username

    with v7_db.connection(write=True) as conn:
        existing_count = int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])
        if existing_count > 0:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Initial owner setup has already been completed.",
            )
        conn.execute(
            """
            INSERT INTO users (
                id, email, username, display_name, password_hash, role,
                is_verified, is_suspended, timezone, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'owner', 1, 0, ?, ?, ?)
            """,
            (user_id, email, username, display_name, pw_hash, tz, now, now),
        )
        _seed_user_defaults(conn, user_id, tz, now)

    session_meta = create_user_session(user_id=user_id, request=request, response=response)
    v7_db.write_audit(
        action="bootstrap_owner",
        actor_user_id=user_id,
        actor_label=f"{username} (owner)",
        target_type="user",
        target_id=user_id,
        ip_address=ip,
        details={"email": email},
    )
    user_row = v7_db.fetch_one("SELECT * FROM users WHERE id = ?", (user_id,))
    assert user_row is not None
    return {
        "user": sanitize_user(user_row),
        "session_id": session_meta["session_id"],
        "csrf_token": session_meta["csrf_token"],
        "expires_at": session_meta["expires_at"],
    }


@router.post("/register", status_code=status.HTTP_201_CREATED)
async def register_user(
    payload: RegisterRequest,
    request: Request,
    response: Response,
) -> dict[str, Any]:
    """Open user registration with admin-configurable toggles, invite codes & 6-digit verification."""
    ip = client_ip(request)
    auth_rate_limiter.enforce(f"register:ip:{ip}", limit=12, window_seconds=300)

    sys_cfg = v7_db.get_all_settings()
    if bool(sys_cfg.get("read_only_lockdown", False)):
        raise HTTPException(status_code=503, detail="Platform is temporarily in read-only maintenance mode.")
    if bool(sys_cfg.get("maintenance_mode", False)):
        msg = str(sys_cfg.get("maintenance_message") or "Registration is paused for maintenance.")
        raise HTTPException(status_code=503, detail=msg)

    public_open = bool(sys_cfg.get("public_signups_enabled", True))
    invite_only = bool(sys_cfg.get("invite_only_mode", False))
    raw_invite = payload.invite_code.strip().upper()

    if not public_open and not invite_only:
        raise HTTPException(status_code=403, detail="Public registrations are currently disabled by the administrator.")
    if invite_only and not raw_invite:
        raise HTTPException(status_code=403, detail="An invite code is required to register.")

    try:
        email = normalize_email(payload.email)
        username = normalize_username(payload.username)
        password = validate_password_strength(payload.password)
        tz = validate_timezone(payload.timezone)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    auth_rate_limiter.enforce(f"register:email:{email}", limit=6, window_seconds=600)

    domain = email_domain(email)
    allowed_domains = [str(d).strip().lower() for d in (sys_cfg.get("allowed_email_domains") or []) if str(d).strip()]
    blocked_domains = [str(d).strip().lower() for d in (sys_cfg.get("blocked_email_domains") or []) if str(d).strip()]
    if allowed_domains and domain not in allowed_domains:
        raise HTTPException(status_code=403, detail="Email domain is not permitted on this server.")
    if domain in blocked_domains:
        raise HTTPException(status_code=403, detail="Disposable or blocked email domains are not permitted.")

    pw_hash = await asyncio.to_thread(hash_password, password)
    require_verification = bool(sys_cfg.get("require_email_verification", True))
    max_users_cap = int(sys_cfg.get("max_users_cap") or 0)
    user_id = uuid4().hex
    now = utc_now_iso()
    now_dt = datetime.now(timezone.utc)
    display_name = payload.display_name.strip() or username

    invite_id_used: str | None = None
    with v7_db.connection(write=True) as conn:
        if max_users_cap > 0:
            total_users = int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])
            if total_users >= max_users_cap:
                raise HTTPException(status_code=403, detail="Maximum user capacity reached on this server.")

        if invite_only or (not public_open and raw_invite):
            invite_row = conn.execute(
                "SELECT * FROM invite_codes WHERE code_hash = ?",
                (sha256_hex(raw_invite),),
            ).fetchone()
            if invite_row is None or invite_row["revoked_at"] is not None:
                raise HTTPException(status_code=403, detail="Invalid or revoked invite code.")
            if invite_row["expires_at"]:
                exp = datetime.fromisoformat(str(invite_row["expires_at"]).replace("Z", "+00:00"))
                if exp <= now_dt:
                    raise HTTPException(status_code=403, detail="Invite code has expired.")
            if int(invite_row["used_count"]) >= int(invite_row["max_uses"]):
                raise HTTPException(status_code=403, detail="Invite code has already been used.")
            invite_id_used = str(invite_row["id"])

        conflict = conn.execute(
            "SELECT email, username FROM users WHERE email = ? OR username = ?",
            (email, username),
        ).fetchone()
        if conflict is not None:
            if str(conflict["email"]).lower() == email:
                raise HTTPException(status_code=409, detail="An account with that email already exists.")
            raise HTTPException(status_code=409, detail="That username is already taken.")

        conn.execute(
            """
            INSERT INTO users (
                id, email, username, display_name, password_hash, role,
                is_verified, is_suspended, timezone, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'user', ?, 0, ?, ?, ?)
            """,
            (user_id, email, username, display_name, pw_hash, 0 if require_verification else 1, tz, now, now),
        )
        _seed_user_defaults(conn, user_id, tz, now)
        if invite_id_used is not None:
            conn.execute(
                "UPDATE invite_codes SET used_count = used_count + 1 WHERE id = ?",
                (invite_id_used,),
            )

    v7_db.write_audit(
        action="user_registered",
        actor_user_id=user_id,
        actor_label=f"{username} (user)",
        target_type="user",
        target_id=user_id,
        ip_address=ip,
        details={"email": email, "require_verification": require_verification, "invite_id": invite_id_used},
    )

    user_row = v7_db.fetch_one("SELECT * FROM users WHERE id = ?", (user_id,))
    assert user_row is not None

    if require_verification:
        code, delivery = await _issue_verification_code(
            user_id=user_id,
            email=email,
            username=username,
            purpose="signup",
        )
        result: dict[str, Any] = {
            "status": "verification_required",
            "message": "Account created. Enter the 6-digit verification code sent to your email.",
            "user": sanitize_user(user_row),
            "email_delivery": delivery,
        }
        if _dev_return_codes_enabled():
            result["dev_verification_code"] = code
        return result

    session_meta = create_user_session(user_id=user_id, request=request, response=response)
    return {
        "status": "authenticated",
        "user": sanitize_user(user_row),
        "session_id": session_meta["session_id"],
        "csrf_token": session_meta["csrf_token"],
        "expires_at": session_meta["expires_at"],
    }


@router.post("/verify-email")
async def verify_email_code(
    payload: VerifyEmailRequest,
    request: Request,
    response: Response,
) -> dict[str, Any]:
    """Verify a user's 6-digit signup code and immediately sign them in."""
    ip = client_ip(request)
    auth_rate_limiter.enforce(f"verify:ip:{ip}", limit=20, window_seconds=300)

    try:
        email = normalize_email(payload.email)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    user = await v7_db.afetch_one("SELECT * FROM users WHERE email = ?", (email,))
    if not user:
        raise HTTPException(status_code=400, detail="Invalid or expired verification code.")
    if bool(user["is_suspended"]):
        raise HTTPException(status_code=403, detail="Account is suspended.")
    if bool(user["is_verified"]):
        raise HTTPException(status_code=409, detail="Email is already verified. Please sign in.")

    record = await v7_db.afetch_one(
        """
        SELECT * FROM email_verifications
        WHERE user_id = ? AND purpose = 'signup' AND consumed_at IS NULL
        ORDER BY created_at DESC LIMIT 1
        """,
        (user["id"],),
    )
    if not record:
        raise HTTPException(status_code=400, detail="No active verification code found. Request a new code.")

    now = datetime.now(timezone.utc)
    expires = datetime.fromisoformat(str(record["expires_at"]).replace("Z", "+00:00"))
    if expires <= now:
        raise HTTPException(status_code=400, detail="Verification code has expired. Request a new code.")

    if int(record["attempts"]) >= int(record["max_attempts"]):
        raise HTTPException(status_code=429, detail="Too many incorrect attempts. Request a new verification code.")

    supplied_hash = secret_vault.hmac_code("signup", str(user["id"]), payload.code)
    if not hmac.compare_digest(supplied_hash, str(record["code_hash"])):
        await v7_db.aexecute(
            "UPDATE email_verifications SET attempts = attempts + 1 WHERE id = ?",
            (record["id"],),
        )
        remaining = max(0, int(record["max_attempts"]) - (int(record["attempts"]) + 1))
        raise HTTPException(
            status_code=400,
            detail=f"Incorrect verification code. {remaining} attempt(s) remaining.",
        )

    now_iso = now.isoformat()
    with v7_db.connection(write=True) as conn:
        conn.execute("UPDATE email_verifications SET consumed_at = ? WHERE id = ?", (now_iso, record["id"]))
        conn.execute("UPDATE users SET is_verified = 1, updated_at = ? WHERE id = ?", (now_iso, user["id"]))

    session_meta = create_user_session(user_id=str(user["id"]), request=request, response=response)
    v7_db.write_audit(
        action="email_verified",
        actor_user_id=str(user["id"]),
        actor_label=f"{user['username']} ({user['role']})",
        target_type="user",
        target_id=str(user["id"]),
        ip_address=ip,
    )
    updated_user = v7_db.fetch_one("SELECT * FROM users WHERE id = ?", (user["id"],))
    assert updated_user is not None
    return {
        "status": "verified",
        "user": sanitize_user(updated_user),
        "session_id": session_meta["session_id"],
        "csrf_token": session_meta["csrf_token"],
        "expires_at": session_meta["expires_at"],
    }


@router.post("/resend-code")
async def resend_verification_code(
    payload: ResendCodeRequest,
    request: Request,
) -> dict[str, Any]:
    ip = client_ip(request)
    auth_rate_limiter.enforce(f"resend:ip:{ip}", limit=10, window_seconds=300)

    try:
        email = normalize_email(payload.email)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    user = await v7_db.afetch_one("SELECT * FROM users WHERE email = ?", (email,))
    if not user or bool(user["is_verified"]) or bool(user["is_suspended"]):
        # Non-enumerating response
        return {"status": "ok", "message": "If an unverified account exists for that email, a new 6-digit code has been sent."}

    latest = await v7_db.afetch_one(
        """
        SELECT created_at FROM email_verifications
        WHERE user_id = ? AND purpose = 'signup'
        ORDER BY created_at DESC LIMIT 1
        """,
        (user["id"],),
    )
    if latest:
        created_dt = datetime.fromisoformat(str(latest["created_at"]).replace("Z", "+00:00"))
        elapsed = (datetime.now(timezone.utc) - created_dt).total_seconds()
        if elapsed < _RESEND_COOLDOWN_SECONDS:
            retry_after = max(1, int(_RESEND_COOLDOWN_SECONDS - elapsed))
            raise HTTPException(
                status_code=429,
                detail=f"Please wait {retry_after}s before requesting another code.",
                headers={"Retry-After": str(retry_after)},
            )

    code, delivery = await _issue_verification_code(
        user_id=str(user["id"]),
        email=str(user["email"]),
        username=str(user["username"]),
        purpose="signup",
    )
    resp: dict[str, Any] = {
        "status": "ok",
        "message": "A new 6-digit verification code has been sent.",
        "email_delivery": delivery,
    }
    if _dev_return_codes_enabled():
        resp["dev_verification_code"] = code
    return resp


@router.post("/login")
async def login_user(
    payload: LoginRequest,
    request: Request,
    response: Response,
) -> dict[str, Any]:
    ip = client_ip(request)
    ident = payload.identifier.strip()
    auth_rate_limiter.enforce(f"login:ip:{ip}", limit=25, window_seconds=300)
    auth_rate_limiter.enforce(f"login:id:{ident.lower()}", limit=10, window_seconds=300)

    user = await v7_db.afetch_one(
        "SELECT * FROM users WHERE email = ? OR username = ? LIMIT 1",
        (ident.lower(), ident),
    )
    if not user:
        dummy_password_verify(payload.password)
        raise HTTPException(status_code=401, detail="Invalid email/username or password.")

    if not await asyncio.to_thread(verify_password, payload.password, str(user["password_hash"])):
        v7_db.write_audit(
            action="login_failed",
            actor_user_id=str(user["id"]),
            actor_label=f"{user['username']} ({user['role']})",
            target_type="user",
            target_id=str(user["id"]),
            ip_address=ip,
            details={"reason": "bad_password"},
        )
        raise HTTPException(status_code=401, detail="Invalid email/username or password.")

    if bool(user["is_suspended"]):
        reason = str(user.get("suspended_reason") or "Account suspended by administrator.")
        raise HTTPException(
            status_code=403,
            detail={"code": "account_suspended", "message": reason},
        )

    if not bool(user["is_verified"]) and bool(v7_db.get_setting("require_email_verification", True)):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "email_not_verified",
                "message": "Please verify your email address with the 6-digit code before signing in.",
                "email": str(user["email"]),
            },
        )

    session_meta = create_user_session(user_id=str(user["id"]), request=request, response=response)
    v7_db.write_audit(
        action="login_success",
        actor_user_id=str(user["id"]),
        actor_label=f"{user['username']} ({user['role']})",
        target_type="session",
        target_id=session_meta["session_id"],
        ip_address=ip,
    )
    refreshed = v7_db.fetch_one("SELECT * FROM users WHERE id = ?", (user["id"],))
    assert refreshed is not None
    return {
        "user": sanitize_user(refreshed),
        "session_id": session_meta["session_id"],
        "csrf_token": session_meta["csrf_token"],
        "expires_at": session_meta["expires_at"],
    }


@router.post("/logout")
async def logout_user(
    request: Request,
    response: Response,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    await v7_db.aexecute(
        "UPDATE sessions SET revoked_at = ? WHERE id = ?",
        (utc_now_iso(), ctx.session["id"]),
    )
    clear_auth_cookies(response, request)
    v7_db.write_audit(
        action="logout",
        actor_user_id=ctx.user_id,
        actor_label=ctx.actor_label,
        target_type="session",
        target_id=str(ctx.session["id"]),
        ip_address=client_ip(request),
    )
    return {"ok": True}


@router.post("/logout-all")
async def logout_all_sessions(
    request: Request,
    response: Response,
    ctx: AuthContext = Depends(require_auth_csrf),
) -> dict[str, Any]:
    revoked = await v7_db.aexecute(
        "UPDATE sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
        (utc_now_iso(), ctx.user_id),
    )
    clear_auth_cookies(response, request)
    v7_db.write_audit(
        action="logout_all_sessions",
        actor_user_id=ctx.user_id,
        actor_label=ctx.actor_label,
        target_type="user",
        target_id=ctx.user_id,
        ip_address=client_ip(request),
        details={"revoked_count": revoked},
    )
    return {"ok": True, "revoked_sessions": revoked}


async def _reset_code_is_fresh(user_id: str) -> bool:
    latest = await v7_db.afetch_one(
        """
        SELECT created_at FROM email_verifications
        WHERE user_id = ? AND purpose = 'password_reset' AND consumed_at IS NULL
        ORDER BY created_at DESC LIMIT 1
        """,
        (user_id,),
    )
    if not latest:
        return False
    created = datetime.fromisoformat(str(latest["created_at"]).replace("Z", "+00:00"))
    return (datetime.now(timezone.utc) - created).total_seconds() < _RESEND_COOLDOWN_SECONDS


@router.post("/forgot-password")
async def forgot_password(
    payload: ForgotPasswordRequest,
    request: Request,
    background: BackgroundTasks,
) -> dict[str, Any]:
    ip = client_ip(request)
    auth_rate_limiter.enforce(f"forgot:ip:{ip}", limit=10, window_seconds=300)
    try:
        email = normalize_email(payload.email)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    user = await v7_db.afetch_one("SELECT * FROM users WHERE email = ?", (email,))
    resp: dict[str, Any] = {
        "status": "ok",
        "message": "If an active account exists for that email, a 6-digit password reset code has been sent.",
    }
    if user and not bool(user["is_suspended"]) and not await _reset_code_is_fresh(str(user["id"])):
        issue = {
            "user_id": str(user["id"]),
            "email": str(user["email"]),
            "username": str(user["username"]),
            "purpose": "password_reset",
        }
        if _dev_return_codes_enabled():
            code, _ = await _issue_verification_code(**issue)
            resp["dev_reset_code"] = code
        else:
            # Sent after the response, so neither its content nor its timing reveals an account.
            background.add_task(_issue_verification_code, **issue)
        v7_db.write_audit(
            action="password_reset_requested",
            actor_user_id=str(user["id"]),
            actor_label=f"{user['username']} ({user['role']})",
            target_type="user",
            target_id=str(user["id"]),
            ip_address=ip,
        )
    return resp


@router.post("/reset-password")
async def reset_password(
    payload: ResetPasswordRequest,
    request: Request,
) -> dict[str, Any]:
    ip = client_ip(request)
    auth_rate_limiter.enforce(f"reset:ip:{ip}", limit=15, window_seconds=300)

    try:
        email = normalize_email(payload.email)
        new_pw = validate_password_strength(payload.new_password)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    user = await v7_db.afetch_one("SELECT * FROM users WHERE email = ?", (email,))
    if not user or bool(user["is_suspended"]):
        raise HTTPException(status_code=400, detail="Invalid or expired reset code.")

    record = await v7_db.afetch_one(
        """
        SELECT * FROM email_verifications
        WHERE user_id = ? AND purpose = 'password_reset' AND consumed_at IS NULL
        ORDER BY created_at DESC LIMIT 1
        """,
        (user["id"],),
    )
    if not record:
        raise HTTPException(status_code=400, detail="Invalid or expired reset code.")

    now = datetime.now(timezone.utc)
    expires = datetime.fromisoformat(str(record["expires_at"]).replace("Z", "+00:00"))
    if expires <= now:
        raise HTTPException(status_code=400, detail="Reset code has expired. Request a new code.")
    if int(record["attempts"]) >= int(record["max_attempts"]):
        raise HTTPException(status_code=429, detail="Too many incorrect attempts. Request a new reset code.")

    supplied_hash = secret_vault.hmac_code("password_reset", str(user["id"]), payload.code)
    if not hmac.compare_digest(supplied_hash, str(record["code_hash"])):
        await v7_db.aexecute(
            "UPDATE email_verifications SET attempts = attempts + 1 WHERE id = ?",
            (record["id"],),
        )
        raise HTTPException(status_code=400, detail="Incorrect reset code.")

    new_hash = await asyncio.to_thread(hash_password, new_pw)
    now_iso = now.isoformat()
    with v7_db.connection(write=True) as conn:
        conn.execute("UPDATE email_verifications SET consumed_at = ? WHERE id = ?", (now_iso, record["id"]))
        conn.execute(
            "UPDATE users SET password_hash = ?, is_verified = 1, updated_at = ? WHERE id = ?",
            (new_hash, now_iso, user["id"]),
        )
        conn.execute(
            "UPDATE sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
            (now_iso, user["id"]),
        )

    v7_db.write_audit(
        action="password_reset_completed",
        actor_user_id=str(user["id"]),
        actor_label=f"{user['username']} ({user['role']})",
        target_type="user",
        target_id=str(user["id"]),
        ip_address=ip,
    )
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

    row = await v7_db.afetch_one("SELECT password_hash FROM users WHERE id = ?", (ctx.user_id,))
    if not row or not await asyncio.to_thread(verify_password, payload.current_password, str(row["password_hash"])):
        raise HTTPException(status_code=401, detail="Current password is incorrect.")

    new_hash = await asyncio.to_thread(hash_password, new_pw)
    now = utc_now_iso()
    with v7_db.connection(write=True) as conn:
        conn.execute("UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?", (new_hash, now, ctx.user_id))
        conn.execute(
            "UPDATE sessions SET revoked_at = ? WHERE user_id = ? AND id != ? AND revoked_at IS NULL",
            (now, ctx.user_id, ctx.session["id"]),
        )
    v7_db.write_audit(
        action="password_changed",
        actor_user_id=ctx.user_id,
        actor_label=ctx.actor_label,
        target_type="user",
        target_id=ctx.user_id,
        ip_address=client_ip(request),
    )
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
        WHERE user_id = ? AND revoked_at IS NULL
        ORDER BY last_seen_at DESC
        """,
        (ctx.user_id,),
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
