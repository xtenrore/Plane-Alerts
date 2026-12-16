"""Email transport providers for Plane Alerts v7.0 (Resend API, SMTP 587/465/2525/25, Brevo, CF Worker)."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
import logging
import os
from pathlib import Path
import smtplib
import ssl
from typing import Any

import httpx

logger = logging.getLogger(__name__)

DEFAULT_FROM_DOMAIN = "mail.xtenrore.com"
DEFAULT_SUMMARY_FROM = f"planealerts-summary@{DEFAULT_FROM_DOMAIN}"
DEFAULT_AUTH_FROM = f"noreply@{DEFAULT_FROM_DOMAIN}"
_DEFAULT_RESEND_SECRET_PATHS = (
    Path("/home/Plane Alerts/.secrets/resend_api_key"),
    Path.home() / ".secrets" / "resend_api_key",
)


def load_fallback_resend_api_key() -> str:
    """Resolve Resend API key from environment or local chmod-600 secrets file (never logged)."""
    env_key = os.getenv("RESEND_API_KEY", "").strip()
    if env_key:
        return env_key
    explicit_file = os.getenv("RESEND_API_KEY_FILE", "").strip()
    candidates = [Path(explicit_file).expanduser()] if explicit_file else list(_DEFAULT_RESEND_SECRET_PATHS)
    for path in candidates:
        try:
            if path.is_file():
                val = path.read_text(encoding="utf-8").strip()
                if val:
                    return val
        except OSError:
            continue
    return ""


@dataclass(slots=True)
class EmailMessagePayload:
    to: str
    subject: str
    text: str
    html: str = ""
    from_email: str = DEFAULT_SUMMARY_FROM
    from_name: str = "Plane Alerts"
    reply_to: str = ""
    purpose: str = "general"
    user_id: str | None = None


@dataclass(slots=True)
class EmailSendResult:
    ok: bool
    provider_id: str | None = None
    provider_type: str = ""
    provider_name: str = ""
    message_id: str = ""
    error: str = ""
    http_status: int | None = None


class ResendAPIProvider:
    """Resend HTTPS API provider (port 443 — works through residential port-25 blocks)."""

    provider_type = "resend"

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None, timeout_seconds: float = 15.0) -> None:
        self._transport = transport
        self._timeout = timeout_seconds

    def set_transport(self, transport: httpx.AsyncBaseTransport | None) -> None:
        self._transport = transport

    async def send(
        self,
        msg: EmailMessagePayload,
        *,
        config: dict[str, Any],
        secrets: dict[str, Any],
        provider_id: str | None = None,
        provider_name: str = "Resend",
    ) -> EmailSendResult:
        api_key = str(secrets.get("api_key") or "").strip() or load_fallback_resend_api_key()
        if not api_key:
            return EmailSendResult(
                ok=False,
                provider_id=provider_id,
                provider_type=self.provider_type,
                provider_name=provider_name,
                error="Resend API key is not configured.",
            )

        endpoint = str(config.get("endpoint") or "https://api.resend.com/emails").strip()
        from_header = f"{msg.from_name} <{msg.from_email}>" if msg.from_name else msg.from_email
        body: dict[str, Any] = {
            "from": from_header,
            "to": [msg.to],
            "subject": msg.subject,
            "text": msg.text,
        }
        if msg.html:
            body["html"] = msg.html
        if msg.reply_to:
            body["reply_to"] = msg.reply_to

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "Plane-Alerts/7.0",
        }
        kwargs: dict[str, Any] = {"timeout": self._timeout}
        if self._transport is not None:
            kwargs["transport"] = self._transport

        try:
            async with httpx.AsyncClient(**kwargs) as client:
                resp = await client.post(endpoint, json=body, headers=headers)
        except Exception as exc:
            return EmailSendResult(
                ok=False,
                provider_id=provider_id,
                provider_type=self.provider_type,
                provider_name=provider_name,
                error=f"network:{type(exc).__name__}:{exc}"[:300],
            )

        if 200 <= resp.status_code < 300:
            msg_id = ""
            try:
                data = resp.json()
                msg_id = str(data.get("id") or "")
            except Exception:
                pass
            return EmailSendResult(
                ok=True,
                provider_id=provider_id,
                provider_type=self.provider_type,
                provider_name=provider_name,
                message_id=msg_id,
                http_status=resp.status_code,
            )

        err_text = (resp.text or "")[:240]
        return EmailSendResult(
            ok=False,
            provider_id=provider_id,
            provider_type=self.provider_type,
            provider_name=provider_name,
            error=f"HTTP {resp.status_code}: {err_text}",
            http_status=resp.status_code,
        )


class BrevoAPIProvider:
    """Brevo transactional HTTPS API provider (300/day free relay option)."""

    provider_type = "brevo"

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None, timeout_seconds: float = 15.0) -> None:
        self._transport = transport
        self._timeout = timeout_seconds

    def set_transport(self, transport: httpx.AsyncBaseTransport | None) -> None:
        self._transport = transport

    async def send(
        self,
        msg: EmailMessagePayload,
        *,
        config: dict[str, Any],
        secrets: dict[str, Any],
        provider_id: str | None = None,
        provider_name: str = "Brevo",
    ) -> EmailSendResult:
        api_key = str(secrets.get("api_key") or "").strip()
        if not api_key:
            return EmailSendResult(
                ok=False,
                provider_id=provider_id,
                provider_type=self.provider_type,
                provider_name=provider_name,
                error="Brevo API key is not configured.",
            )

        endpoint = str(config.get("endpoint") or "https://api.brevo.com/v3/smtp/email").strip()
        body: dict[str, Any] = {
            "sender": {"name": msg.from_name or "Plane Alerts", "email": msg.from_email},
            "to": [{"email": msg.to}],
            "subject": msg.subject,
            "textContent": msg.text,
        }
        if msg.html:
            body["htmlContent"] = msg.html

        kwargs: dict[str, Any] = {"timeout": self._timeout}
        if self._transport is not None:
            kwargs["transport"] = self._transport

        try:
            async with httpx.AsyncClient(**kwargs) as client:
                resp = await client.post(
                    endpoint,
                    json=body,
                    headers={"api-key": api_key, "Content-Type": "application/json", "Accept": "application/json"},
                )
        except Exception as exc:
            return EmailSendResult(
                ok=False,
                provider_id=provider_id,
                provider_type=self.provider_type,
                provider_name=provider_name,
                error=f"network:{type(exc).__name__}:{exc}"[:300],
            )

        if 200 <= resp.status_code < 300:
            msg_id = ""
            try:
                msg_id = str(resp.json().get("messageId") or "")
            except Exception:
                pass
            return EmailSendResult(
                ok=True,
                provider_id=provider_id,
                provider_type=self.provider_type,
                provider_name=provider_name,
                message_id=msg_id,
                http_status=resp.status_code,
            )
        return EmailSendResult(
            ok=False,
            provider_id=provider_id,
            provider_type=self.provider_type,
            provider_name=provider_name,
            error=f"HTTP {resp.status_code}: {(resp.text or '')[:240]}",
            http_status=resp.status_code,
        )


class CloudflareWorkerProvider:
    """Owner Cloudflare Email Worker bridge provider (for verified destination addresses)."""

    provider_type = "cloudflare_worker"

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None, timeout_seconds: float = 15.0) -> None:
        self._transport = transport
        self._timeout = timeout_seconds

    def set_transport(self, transport: httpx.AsyncBaseTransport | None) -> None:
        self._transport = transport

    async def send(
        self,
        msg: EmailMessagePayload,
        *,
        config: dict[str, Any],
        secrets: dict[str, Any],
        provider_id: str | None = None,
        provider_name: str = "Cloudflare Email Worker",
    ) -> EmailSendResult:
        url = str(config.get("worker_url") or "").strip()
        secret = str(secrets.get("bridge_secret") or "").strip()
        if not url or not secret:
            return EmailSendResult(
                ok=False,
                provider_id=provider_id,
                provider_type=self.provider_type,
                provider_name=provider_name,
                error="Cloudflare worker_url or bridge_secret not configured.",
            )

        payload = {
            "from_email": msg.from_email,
            "display_name": msg.from_name,
            "subject": msg.subject,
            "body": msg.text,
            "html": msg.html,
        }
        kwargs: dict[str, Any] = {"timeout": self._timeout}
        if self._transport is not None:
            kwargs["transport"] = self._transport

        try:
            async with httpx.AsyncClient(**kwargs) as client:
                resp = await client.post(
                    url,
                    json=payload,
                    headers={"X-Mail-Bridge-Secret": secret, "Content-Type": "application/json"},
                )
        except Exception as exc:
            return EmailSendResult(
                ok=False,
                provider_id=provider_id,
                provider_type=self.provider_type,
                provider_name=provider_name,
                error=f"network:{type(exc).__name__}:{exc}"[:300],
            )
        if 200 <= resp.status_code < 300:
            return EmailSendResult(
                ok=True,
                provider_id=provider_id,
                provider_type=self.provider_type,
                provider_name=provider_name,
                http_status=resp.status_code,
            )
        return EmailSendResult(
            ok=False,
            provider_id=provider_id,
            provider_type=self.provider_type,
            provider_name=provider_name,
            error=f"HTTP {resp.status_code}: {(resp.text or '')[:240]}",
            http_status=resp.status_code,
        )


class SMTPProvider:
    """Standards-compliant SMTP sender supporting ports 587 (STARTTLS), 465 (SSL), 2525, and local 25."""

    def __init__(self, *, provider_type: str = "custom_smtp") -> None:
        self.provider_type = provider_type

    @staticmethod
    def build_mime(msg: EmailMessagePayload) -> tuple[EmailMessage, str]:
        mime = EmailMessage()
        from_domain = msg.from_email.rsplit("@", 1)[-1] if "@" in msg.from_email else DEFAULT_FROM_DOMAIN
        msg_id = make_msgid(domain=from_domain)
        mime["From"] = f"{msg.from_name} <{msg.from_email}>" if msg.from_name else msg.from_email
        mime["To"] = msg.to
        mime["Subject"] = msg.subject
        mime["Date"] = formatdate(localtime=False)
        mime["Message-ID"] = msg_id
        if msg.reply_to:
            mime["Reply-To"] = msg.reply_to
        mime.set_content(msg.text or "")
        if msg.html:
            mime.add_alternative(msg.html, subtype="html")
        return mime, msg_id

    def _send_sync(self, msg: EmailMessagePayload, config: dict[str, Any], secrets: dict[str, Any]) -> str:
        host = str(config.get("host") or ("127.0.0.1" if self.provider_type == "local_smtp" else "")).strip()
        if not host:
            raise ValueError("SMTP host is required.")
        port = int(config.get("port") or (25 if self.provider_type == "local_smtp" else 587))
        use_ssl = bool(config.get("use_ssl", port == 465))
        use_starttls = bool(config.get("starttls", port in {587, 2525}))
        timeout = max(3.0, min(30.0, float(config.get("timeout_seconds") or 12.0)))
        username = str(config.get("username") or secrets.get("username") or "").strip()
        password = str(secrets.get("password") or secrets.get("api_key") or "").strip()

        mime, msg_id = self.build_mime(msg)
        ssl_ctx = ssl.create_default_context()

        if use_ssl:
            with smtplib.SMTP_SSL(host, port, timeout=timeout, context=ssl_ctx) as srv:
                srv.ehlo()
                if username and password:
                    srv.login(username, password)
                srv.send_message(mime)
        else:
            with smtplib.SMTP(host, port, timeout=timeout) as srv:
                srv.ehlo()
                if use_starttls and srv.has_extn("starttls"):
                    srv.starttls(context=ssl_ctx)
                    srv.ehlo()
                if username and password:
                    srv.login(username, password)
                srv.send_message(mime)
        return msg_id

    async def send(
        self,
        msg: EmailMessagePayload,
        *,
        config: dict[str, Any],
        secrets: dict[str, Any],
        provider_id: str | None = None,
        provider_name: str = "SMTP",
    ) -> EmailSendResult:
        try:
            msg_id = await asyncio.to_thread(self._send_sync, msg, config, secrets)
            return EmailSendResult(
                ok=True,
                provider_id=provider_id,
                provider_type=self.provider_type,
                provider_name=provider_name,
                message_id=msg_id,
            )
        except Exception as exc:
            return EmailSendResult(
                ok=False,
                provider_id=provider_id,
                provider_type=self.provider_type,
                provider_name=provider_name,
                error=f"{type(exc).__name__}: {exc}"[:300],
            )
