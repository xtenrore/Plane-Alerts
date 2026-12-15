"""Plane Alerts v7.0 pluggable multi-provider email engine (Resend, Custom/Local SMTP, Brevo, Failover)."""
from __future__ import annotations

from app.v7.email.manager import EmailManager, email_manager
from app.v7.email.providers import (
    BrevoAPIProvider,
    CloudflareWorkerProvider,
    EmailMessagePayload,
    EmailSendResult,
    ResendAPIProvider,
    SMTPProvider,
)

__all__ = [
    "BrevoAPIProvider",
    "CloudflareWorkerProvider",
    "EmailManager",
    "EmailMessagePayload",
    "EmailSendResult",
    "ResendAPIProvider",
    "SMTPProvider",
    "email_manager",
]
