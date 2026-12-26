"""Email transport providers for Plane Alerts v7.0 (Resend API, SMTP 587/465/2525/25, Brevo, CF Worker)."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
import logging
import os
from pathlib import Path
import smtplib
import socket
import ssl
import threading
from typing import Any

import httpx

from app.v7 import outside

logger = logging.getLogger(__name__)

DEFAULT_FROM_DOMAIN = "mail.xtenrore.com"
DEFAULT_SUMMARY_FROM = f"planealerts-summary@{DEFAULT_FROM_DOMAIN}"
DEFAULT_AUTH_FROM = f"noreply@{DEFAULT_FROM_DOMAIN}"
# Fixed on purpose: a saved sender must never decide where an API key is sent.
RESEND_ENDPOINT = "https://api.resend.com/emails"
BREVO_ENDPOINT = "https://api.brevo.com/v3/smtp/email"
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
    # Why it was not sent: "busy" (worth another try soon), "used_up" (no more today), "refused", "not_set_up".
    reason: str = ""
    retry_after_s: float = 0.0
    retry_at: str | None = None


def _why_not(status: int, text: str) -> str:
    if status == 402 or (status == 429 and "quota" in text):
        return "used_up"
    return "busy" if status in {408, 409, 425, 429} or status >= 500 else "refused"


class _WebProvider:
    """A mail service that takes messages over HTTPS. One client is kept: making one costs up to 20 ms of standstill."""

    provider_type = ""
    label = ""

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None, timeout_seconds: float = 15.0) -> None:
        self._transport = transport
        self._timeout = timeout_seconds
        self._client: httpx.AsyncClient | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def set_transport(self, transport: httpx.AsyncBaseTransport | None) -> None:
        self._transport, self._client = transport, None

    def _request(
        self, msg: EmailMessagePayload, config: dict[str, Any], secrets: dict[str, Any], key: str
    ) -> tuple[str, dict[str, Any], dict[str, str]]:
        """Address, body and headers. Raises ValueError when something is not set up."""
        raise NotImplementedError

    async def _post(self, url: str, body: dict[str, Any], headers: dict[str, str]) -> httpx.Response:
        loop = asyncio.get_running_loop()
        if self._client is None or self._loop is not loop:
            self._loop, self._client = loop, httpx.AsyncClient(transport=self._transport, timeout=self._timeout)
        async with asyncio.timeout(self._timeout):
            return await self._client.post(url, json=body, headers=headers)

    async def send(
        self,
        msg: EmailMessagePayload,
        *,
        config: dict[str, Any],
        secrets: dict[str, Any],
        provider_id: str | None = None,
        provider_name: str = "",
        key: str = "",
    ) -> EmailSendResult:
        """Send once. The same `key` tells the service that this is another try of the same message."""
        result = EmailSendResult(
            ok=False, provider_id=provider_id, provider_type=self.provider_type, provider_name=provider_name or self.label
        )
        try:
            url, body, headers = self._request(msg, config, secrets, key)
        except ValueError as exc:
            result.error, result.reason = str(exc), "not_set_up"
            return result
        try:
            answer = await self._post(url, body, headers)
        except Exception as exc:
            result.error, result.reason = f"network:{type(exc).__name__}:{exc}"[:300], "busy"
            return result

        result.http_status = answer.status_code
        try:
            data = answer.json()
        except ValueError:
            data = {}
        if 200 <= answer.status_code < 300:
            result.ok = True
            result.message_id = str((data.get("id") or data.get("messageId") or "") if isinstance(data, dict) else "")
            return result
        text = (answer.text or "")[:240]
        result.error, result.reason = f"HTTP {answer.status_code}: {text}", _why_not(answer.status_code, text)
        wait = answer.headers.get("retry-after", "")
        result.retry_after_s = float(wait) if wait.isdigit() else 1.0
        return result


def _api_key(secrets: dict[str, Any], label: str) -> str:
    api_key = str(secrets.get("api_key") or "").strip()
    if not api_key:
        raise ValueError(f"{label} API key is not configured.")
    return api_key


class ResendAPIProvider(_WebProvider):
    """Resend HTTPS API provider (port 443 — works through residential port-25 blocks)."""

    provider_type = "resend"
    label = "Resend"

    def _request(
        self, msg: EmailMessagePayload, config: dict[str, Any], secrets: dict[str, Any], key: str
    ) -> tuple[str, dict[str, Any], dict[str, str]]:
        headers = {"Authorization": f"Bearer {_api_key(secrets, self.label)}", "User-Agent": "Plane-Alerts/7.0"}
        if key:
            headers["Idempotency-Key"] = key
        body: dict[str, Any] = {
            "from": f"{msg.from_name} <{msg.from_email}>" if msg.from_name else msg.from_email,
            "to": [msg.to],
            "subject": msg.subject,
            "text": msg.text,
        }
        if msg.html:
            body["html"] = msg.html
        if msg.reply_to:
            body["reply_to"] = msg.reply_to
        return RESEND_ENDPOINT, body, headers


class BrevoAPIProvider(_WebProvider):
    """Brevo transactional HTTPS API provider (300/day free relay option)."""

    provider_type = "brevo"
    label = "Brevo"

    def _request(
        self, msg: EmailMessagePayload, config: dict[str, Any], secrets: dict[str, Any], key: str
    ) -> tuple[str, dict[str, Any], dict[str, str]]:
        body: dict[str, Any] = {
            "sender": {"name": msg.from_name or "Plane Alerts", "email": msg.from_email},
            "to": [{"email": msg.to}],
            "subject": msg.subject,
            "textContent": msg.text,
        }
        if msg.html:
            body["htmlContent"] = msg.html
        return BREVO_ENDPOINT, body, {"api-key": _api_key(secrets, self.label), "Accept": "application/json"}


class CloudflareWorkerProvider(_WebProvider):
    """Owner Cloudflare Email Worker bridge provider (for verified destination addresses). Only for the server's own senders."""

    provider_type = "cloudflare_worker"
    label = "Cloudflare Email Worker"

    def _request(
        self, msg: EmailMessagePayload, config: dict[str, Any], secrets: dict[str, Any], key: str
    ) -> tuple[str, dict[str, Any], dict[str, str]]:
        url, secret = str(config.get("worker_url") or "").strip(), str(secrets.get("bridge_secret") or "").strip()
        if not url or not secret:
            raise ValueError("Cloudflare worker_url or bridge_secret not configured.")
        body = {"from_email": msg.from_email, "display_name": msg.from_name, "subject": msg.subject, "body": msg.text, "html": msg.html}
        return url, body, {"X-Mail-Bridge-Secret": secret}


class _OutsideSMTP(smtplib.SMTP):
    def _get_socket(self, host: str, port: int, timeout: float) -> socket.socket:
        return outside.connect(host, port, timeout)


class _OutsideSMTPS(smtplib.SMTP_SSL):
    def _get_socket(self, host: str, port: int, timeout: float) -> socket.socket:
        return self.context.wrap_socket(outside.connect(host, port, timeout), server_hostname=self._host)


# A mail server that never finishes keeps a thread. The one a user entered must not take those of the server's own mail.
_smtp_threads = ThreadPoolExecutor(max_workers=4, thread_name_prefix="smtp")
_own_smtp_threads = ThreadPoolExecutor(max_workers=2, thread_name_prefix="smtp-own")
_SMTP_LIMIT_S = 40.0


def _hang_up(server: smtplib.SMTP) -> None:
    try:
        if server.sock is not None:
            server.sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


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

    def _send_sync(self, msg: EmailMessagePayload, config: dict[str, Any], secrets: dict[str, Any], inside_allowed: bool = True) -> str:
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
            server = (smtplib.SMTP_SSL if inside_allowed else _OutsideSMTPS)(timeout=timeout, context=ssl_ctx)
        else:
            server = (smtplib.SMTP if inside_allowed else _OutsideSMTP)(timeout=timeout)
        server._host = host  # the name its certificate has to carry; only the constructor sets it, which would connect at once
        watchdog = threading.Timer(_SMTP_LIMIT_S, _hang_up, (server,))
        watchdog.daemon = True
        watchdog.start()
        try:
            code, reply = server.connect(host, port)
            if code != 220:
                raise smtplib.SMTPConnectError(code, reply)
            server.ehlo()
            if not use_ssl and use_starttls and server.has_extn("starttls"):
                server.starttls(context=ssl_ctx)
                server.ehlo()
            if username and password:
                server.login(username, password)
            server.send_message(mime)
        finally:
            watchdog.cancel()
            _hang_up(server)
            server.close()
        return msg_id

    async def send(
        self,
        msg: EmailMessagePayload,
        *,
        config: dict[str, Any],
        secrets: dict[str, Any],
        provider_id: str | None = None,
        provider_name: str = "SMTP",
        key: str = "",
        inside_allowed: bool = True,
    ) -> EmailSendResult:
        """Send once. `inside_allowed` is only for senders of the people who run this server."""
        result = EmailSendResult(ok=False, provider_id=provider_id, provider_type=self.provider_type, provider_name=provider_name)
        threads = _smtp_threads if inside_allowed else _own_smtp_threads
        try:
            result.message_id = await asyncio.get_running_loop().run_in_executor(
                threads, self._send_sync, msg, config, secrets, inside_allowed
            )
            result.ok = True
        except Exception as exc:
            result.error, result.reason, result.retry_after_s = f"{type(exc).__name__}: {exc}"[:300], _smtp_why_not(exc), 2.0
        return result


def _smtp_why_not(exc: Exception) -> str:
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return "busy" if all(400 <= code < 500 for code, _ in exc.recipients.values()) else "refused"
    if isinstance(exc, smtplib.SMTPResponseException):
        return "busy" if 400 <= exc.smtp_code < 500 else "refused"
    return "busy" if isinstance(exc, OSError) and not isinstance(exc, smtplib.SMTPNotSupportedError) else "refused"
