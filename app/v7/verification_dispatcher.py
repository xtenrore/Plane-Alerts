"""Pluggable outbound verification/auth email dispatcher for Plane Alerts v7.0.

Phase 1 logs all verification & password-reset emails safely into ``email_delivery_logs``
(never storing plaintext 6-digit codes in logs or SQL) and invokes any registered Phase 3
email provider (self-hosted ``mail.xtenrore.com`` Postfix+OpenDKIM / Resend / Custom SMTP).
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
import logging
from typing import Any
from uuid import uuid4

from app.v7.db import V7Database, utc_now_iso, v7_db

logger = logging.getLogger(__name__)

EmailSenderFn = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
OutlookFn = Callable[[], Awaitable[str | None]]
_active_sender: EmailSenderFn | None = None
_outlook: OutlookFn | None = None


def register_email_sender(sender: EmailSenderFn | None, outlook: OutlookFn | None = None) -> None:
    """Register the active outbound email transport, and who knows when it can send the next code."""
    global _active_sender, _outlook
    _active_sender, _outlook = sender, outlook


async def next_code_at() -> str | None:
    """None when a code can be sent now, else from when on (ISO time), or "" when nobody can tell."""
    return await _outlook() if _outlook is not None else None


def get_registered_email_sender() -> EmailSenderFn | None:
    return _active_sender


async def dispatch_auth_code_email(
    *,
    user_id: str,
    recipient_email: str,
    username: str,
    purpose: str,
    code: str,
    ttl_minutes: int,
    db: V7Database = v7_db,
) -> dict[str, Any]:
    """Queue and (when transport is registered) send a 6-digit verification/reset code."""
    log_id = uuid4().hex
    now = utc_now_iso()
    if purpose == "password_reset":
        subject = "Plane Alerts — Password Reset Verification Code"
        action_label = "reset your Plane Alerts password"
    elif purpose == "email_change":
        subject = "Plane Alerts — Confirm Your New Email Address"
        action_label = "confirm your new Plane Alerts email address"
    else:
        subject = "Plane Alerts — Verify Your Email Address"
        action_label = "verify your Plane Alerts account"

    text_body = (
        f"Hi {username},\n\n"
        f"Use this 6-digit verification code to {action_label}:\n\n"
        f"    {code}\n\n"
        f"This code expires in {ttl_minutes} minutes. If you did not request this, you can safely ignore this email.\n\n"
        f"— Plane Alerts"
    )
    html_body = (
        f"<div style=\"font-family:Inter,system-ui,-apple-system,sans-serif;max-width:480px;margin:0 auto;padding:24px;color:#0f172a\">"
        f"<h2 style=\"margin:0 0 12px;font-size:20px\">Plane Alerts Verification</h2>"
        f"<p style=\"margin:0 0 16px;color:#334155\">Hi {username}, enter this 6-digit code to {action_label}:</p>"
        f"<div style=\"font-size:32px;font-weight:700;letter-spacing:8px;padding:16px 20px;background:#f1f5f9;border-radius:10px;text-align:center;color:#0f172a\">{code}</div>"
        f"<p style=\"margin:16px 0 0;font-size:13px;color:#64748b\">Expires in {ttl_minutes} minutes. If you did not request this, ignore this message.</p>"
        f"</div>"
    )

    active_mode = str(await db.aget_setting("active_email_mode", "local_smtp"))
    await db.aexecute(
        """
        INSERT INTO email_delivery_logs (
            id, user_id, recipient_email, purpose, subject,
            provider_id, provider_type, status, error_message, attempts, created_at, sent_at
        ) VALUES (?, ?, ?, ?, ?, NULL, ?, 'queued', '', 1, ?, NULL)
        """,
        (log_id, user_id, recipient_email, purpose, subject, active_mode, now),
    )

    sender = _active_sender
    if sender is None:
        logger.info("Auth code email queued (log_id=%s purpose=%s); awaiting SMTP/Resend transport.", log_id, purpose)
        return {"log_id": log_id, "status": "queued", "provider_type": active_mode}

    try:
        result = await sender(
            {
                "log_id": log_id,
                "user_id": user_id,
                "to": recipient_email,
                "purpose": purpose,
                "subject": subject,
                "text": text_body,
                "html": html_body,
                "code": code,
            }
        )
        ok = bool(result.get("ok", True))
        provider_type = str(result.get("provider_type") or active_mode)
        provider_id = result.get("provider_id")
        if ok:
            sent_at = utc_now_iso()
            await db.aexecute(
                """
                UPDATE email_delivery_logs
                SET status = 'sent', provider_id = ?, provider_type = ?, sent_at = ?, error_message = ''
                WHERE id = ?
                """,
                (provider_id, provider_type, sent_at, log_id),
            )
            return {"log_id": log_id, "status": "sent", "provider_type": provider_type}
        err = str(result.get("error") or "delivery_failed")[:500]
        await db.aexecute(
            """
            UPDATE email_delivery_logs
            SET status = 'failed', provider_id = ?, provider_type = ?, error_message = ?
            WHERE id = ?
            """,
            (provider_id, provider_type, err, log_id),
        )
        return {
            "log_id": log_id, "status": "failed", "error": err, "provider_type": provider_type,
            "reason": str(result.get("reason") or ""), "retry_at": result.get("retry_at"),
        }
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"[:500]
        logger.warning("Auth code email delivery failed (log_id=%s): %s", log_id, err)
        await db.aexecute(
            "UPDATE email_delivery_logs SET status = 'failed', error_message = ? WHERE id = ?",
            (err, log_id),
        )
        return {"log_id": log_id, "status": "failed", "error": err, "provider_type": active_mode}
