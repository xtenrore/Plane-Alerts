"""Multi-provider Email Manager with encrypted secrets, quota failover & live DNS/SMTP diagnostics."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import logging
import socket
import time
from typing import Any
from uuid import uuid4

from app.v7.db import OneConnection, V7Database, utc_now_iso, v7_db
from app.v7.email import layout
from app.v7.email.providers import (
    BrevoAPIProvider,
    CloudflareWorkerProvider,
    DEFAULT_AUTH_FROM,
    DEFAULT_FROM_DOMAIN,
    DEFAULT_SUMMARY_FROM,
    EmailMessagePayload,
    EmailSendResult,
    RESEND_ENDPOINT,
    ResendAPIProvider,
    SMTPProvider,
    load_fallback_resend_api_key,
)
from app.v7.security import SecretVault, secret_vault

logger = logging.getLogger(__name__)


CODE_PURPOSES = frozenset({"signup", "password_reset", "email_change"})
_SHARE_OF_EXTRAS = 0.3  # of a daily allowance; the rest is kept for codes, without which nobody gets in
_CODES_TRIED_FOR_S = 60.0
_EXTRAS_TRIED_FOR_S = 10.0
_GAP_S = {"resend": 0.125, "brevo": 0.125}  # Resend takes 10 requests a second
_NOT_USED_UP = "(daily_limit <= 0 OR sent_today_date != ? OR sent_today < daily_limit)"


def _next_day(now: datetime) -> datetime:
    """Allowances count by the calendar day in UTC, ours and Resend's alike."""
    return datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), timezone.utc)


def extras_a_day(row: dict[str, Any]) -> int:
    """How many emails that are not codes a sender may send a day; 0 is no limit."""
    limit = int(row["daily_limit"] or 0)
    return limit if row.get("owner_user_id") or not limit else max(1, int(limit * _SHARE_OF_EXTRAS))


def _book(books: OneConnection, row: dict[str, Any], is_code: bool, now: datetime) -> bool:
    """Take one message off today's allowance before it is sent, so that messages sent together are all counted."""
    today = now.strftime("%Y-%m-%d")
    rules, values = "id = ? AND paused_until <= ? AND " + _NOT_USED_UP, [row["id"], now.isoformat(), today]
    if not is_code and int(row["daily_limit"] or 0) > 0:
        rules += " AND (sent_today_date != ? OR extras_today < ?)"
        values += [today, extras_a_day(row)]
    extra = 0 if is_code else 1
    return bool(books.execute(
        f"""
        UPDATE email_providers SET
            sent_today = CASE WHEN sent_today_date = ? THEN sent_today + 1 ELSE 1 END,
            extras_today = CASE WHEN sent_today_date = ? THEN extras_today + ? ELSE ? END,
            sent_today_date = ?, updated_at = ?
        WHERE {rules}
        """,
        (today, today, extra, extra, today, now.isoformat(), *values),
    ).rowcount)


def _note_outcome(books: OneConnection, row_id: str, result: EmailSendResult, is_code: bool, booked: datetime, paused_until: str) -> None:
    now = utc_now_iso()
    if result.ok:
        books.execute(
            "UPDATE email_providers SET last_error = '', paused_until = '', last_success_at = ?, updated_at = ? WHERE id = ?",
            (now, now, row_id),
        )
        return
    books.execute(
        "UPDATE email_providers SET last_error = ?, paused_until = ?, updated_at = ? WHERE id = ?", (result.error[:300], paused_until, now, row_id)
    )
    books.execute(
        "UPDATE email_providers SET sent_today = MAX(0, sent_today - 1), extras_today = MAX(0, extras_today - ?) WHERE id = ? AND sent_today_date = ?",
        (0 if is_code else 1, row_id, booked.strftime("%Y-%m-%d")),
    )


class EmailManager:
    """Routes outbound emails across global/user providers with quota checks & automatic failover."""

    def __init__(self, *, db: V7Database = v7_db, vault: SecretVault = secret_vault) -> None:
        self._db = db
        self._vault = vault
        self.resend_provider = ResendAPIProvider()
        self.brevo_provider = BrevoAPIProvider()
        self.cf_worker_provider = CloudflareWorkerProvider()
        self.custom_smtp_provider = SMTPProvider(provider_type="custom_smtp")
        self.local_smtp_provider = SMTPProvider(provider_type="local_smtp")
        self._next_turn: dict[str, float] = {}

    def _provider_impl(self, provider_type: str):
        mapping = {
            "resend": self.resend_provider,
            "brevo": self.brevo_provider,
            "cloudflare_worker": self.cf_worker_provider,
            "custom_smtp": self.custom_smtp_provider,
            "local_smtp": self.local_smtp_provider,
        }
        return mapping.get(provider_type)

    def ensure_default_providers(self) -> None:
        """Auto-register Resend on verified mail.xtenrore.com when local secret key exists and DB has no resend provider. Blocks."""
        with self._db.connection() as conn:
            missing = self._default_sender_missing(OneConnection(conn))
        if missing:
            with self._db.connection(write=True) as conn:
                self._add_default_sender(OneConnection(conn))

    @staticmethod
    def _default_sender_missing(books: OneConnection) -> bool:
        return books.fetch_one(
            "SELECT id FROM email_providers WHERE owner_user_id IS NULL AND provider_type = 'resend' LIMIT 1"
        ) is None and bool(load_fallback_resend_api_key())

    def _add_default_sender(self, books: OneConnection) -> None:
        if not self._default_sender_missing(books):
            return
        now = utc_now_iso()
        books.execute(
            """
            INSERT INTO email_providers (
                id, owner_user_id, name, provider_type, priority, enabled,
                from_email, from_name, config_json, encrypted_secrets,
                daily_limit, sent_today, sent_today_date, last_error, last_success_at,
                created_at, updated_at
            ) VALUES (?, NULL, 'Resend (mail.xtenrore.com)', 'resend', 10, 1, ?, 'Plane Alerts', ?, '', 100, 0, '', '', NULL, ?, ?)
            """,
            (
                uuid4().hex,
                DEFAULT_SUMMARY_FROM,
                json.dumps({"endpoint": RESEND_ENDPOINT, "use_local_secret_fallback": True}),
                now,
                now,
            ),
        )
        # Prefer auto_failover/resend if still on untouched default local_smtp
        if books.get_setting("active_email_mode", "local_smtp") == "local_smtp":
            books.set_settings({"active_email_mode": "auto_failover"})

    async def _senders(self, owner_user_id: str | None = None, *, only_own: bool = False) -> list[dict[str, Any]]:
        """The senders to try, in order: a user's own ones, then the server's."""
        senders, missing = await self._db.aread(lambda books: (
            self._senders_from(books, owner_user_id, only_own), not only_own and self._default_sender_missing(books)
        ))
        if missing:
            await self._db.awrite(self._add_default_sender)
            return await self._senders(owner_user_id, only_own=only_own)
        return senders

    def _senders_from(self, books: OneConnection, owner_user_id: str | None, only_own: bool) -> list[dict[str, Any]]:
        senders = books.fetch_all(
            """
            SELECT p.*, u.role AS owner_role FROM email_providers p JOIN users u ON u.id = p.owner_user_id
            WHERE p.owner_user_id = ? AND p.enabled = 1 ORDER BY p.priority ASC, p.created_at ASC
            """,
            (owner_user_id,),
        ) if owner_user_id else []
        if only_own:
            return senders
        shared = books.fetch_all(
            "SELECT * FROM email_providers WHERE owner_user_id IS NULL AND enabled = 1 ORDER BY priority ASC, created_at ASC"
        )
        mode = str(books.get_setting("active_email_mode", "auto_failover") or "auto_failover")
        # Put mode-matched providers first; if none configured for mode, fall back cleanly
        preferred = shared if mode == "auto_failover" else [row for row in shared if row["provider_type"] == mode]
        return senders + (preferred or shared)

    def _decrypt_provider_secrets(self, row: dict[str, Any]) -> dict[str, Any]:
        enc = str(row.get("encrypted_secrets") or "").strip()
        if not enc:
            return {}
        try:
            return self._vault.decrypt_dict(enc, aad=f"email_provider:{row['id']}")
        except Exception as exc:
            logger.warning("Could not decrypt secrets for email provider %s: %s", row.get("id"), exc)
            return {}

    async def next_code_at(self) -> str | None:
        """None when a code can be sent now, else from when on (ISO time), or "" when nobody can tell."""
        now = datetime.now(timezone.utc)
        senders, today = await self._senders(), now.strftime("%Y-%m-%d")
        free_from = []
        for row in senders:
            used_up = int(row["daily_limit"] or 0) > 0 and row["sent_today_date"] == today and int(row["sent_today"]) >= int(row["daily_limit"])
            free_from.append(max(str(row["paused_until"]), _next_day(now).isoformat() if used_up else ""))
        earliest = min(free_from, default=None)
        if earliest is None:
            return ""
        return earliest if earliest > now.isoformat() else None

    async def send_email(
        self,
        msg: EmailMessagePayload,
        *,
        owner_user_id: str | None = None,
        record_log: bool = True,
        only_own: bool = False,
    ) -> EmailSendResult:
        """Send through the first sender that takes the message. Short trouble is waited out, longest for codes."""
        log_id = uuid4().hex if record_log else None
        if log_id:
            await self._db.aexecute(
                """
                INSERT INTO email_delivery_logs (
                    id, user_id, recipient_email, purpose, subject,
                    provider_id, provider_type, status, error_message, attempts, created_at, sent_at
                ) VALUES (?, ?, ?, ?, ?, NULL, '', 'queued', '', 0, ?, NULL)
                """,
                (log_id, msg.user_id, msg.to, msg.purpose, msg.subject[:200], utc_now_iso()),
            )

        is_code, key, attempts = msg.purpose in CODE_PURPOSES, uuid4().hex, 0
        give_up_at, pause = time.monotonic() + (_CODES_TRIED_FOR_S if is_code else _EXTRAS_TRIED_FOR_S), 1.0
        while True:
            result, tried = await self._try_each(msg, owner_user_id, only_own, key)
            attempts += tried
            wait = max(pause, result.retry_after_s)
            if result.ok or result.reason != "busy" or time.monotonic() + wait > give_up_at:
                break
            await asyncio.sleep(wait)
            pause *= 2.0

        if log_id:
            await self._db.aexecute(
                """
                UPDATE email_delivery_logs
                SET status = ?, provider_id = ?, provider_type = ?, attempts = ?, error_message = ?, sent_at = ?
                WHERE id = ?
                """,
                (
                    "sent" if result.ok else "failed", result.provider_id, result.provider_type, max(1, attempts),
                    result.error, utc_now_iso() if result.ok else None, log_id,
                ),
            )
        return result

    async def _try_each(
        self, msg: EmailMessagePayload, owner_user_id: str | None, only_own: bool, key: str
    ) -> tuple[EmailSendResult, int]:
        """One round over all senders: the result, and how many were really asked."""
        senders = await self._senders(owner_user_id, only_own=only_own)
        if not senders:
            return EmailSendResult(ok=False, error="No enabled email providers configured.", reason="not_set_up"), 0
        is_code, errors, reasons, waits, asked = msg.purpose in CODE_PURPOSES, [], [], [], 0
        for row in senders:
            impl, now = self._provider_impl(str(row["provider_type"])), datetime.now(timezone.utc)
            if impl is None:
                continue
            if not await self._db.awrite(lambda books: _book(books, row, is_code, now)):
                errors.append(f"{row['name']}: daily_limit_reached")
                reasons.append("used_up")
                continue
            asked += 1
            await self._wait_for_turn(row)
            result = await self._send_through(impl, row, msg, key)
            paused_until = ""
            if result.reason == "used_up":
                paused_until = (_next_day(now) if "daily" in result.error or result.http_status == 402 else now + timedelta(hours=6)).isoformat()
            elif result.reason == "busy" and result.retry_after_s:
                self._next_turn[row["id"]] = time.monotonic() + result.retry_after_s
            await self._db.awrite(lambda books: _note_outcome(books, row["id"], result, is_code, now, paused_until))
            if result.ok:
                return result, asked
            errors.append(f"{row['name']}: {result.error}")
            reasons.append(result.reason)
            waits.append(result.retry_after_s)

        reason = next((kind for kind in ("busy", "used_up", "refused") if kind in reasons), "not_set_up")
        return EmailSendResult(
            ok=False, error=" | ".join(errors)[:480] or "All configured email providers failed.", reason=reason,
            retry_after_s=min(waits, default=0.0), retry_at=await self._retry_at(is_code) if reason == "used_up" else None,
        ), asked

    async def _retry_at(self, is_code: bool) -> str:
        return (is_code and await self.next_code_at()) or _next_day(datetime.now(timezone.utc)).isoformat()

    async def _wait_for_turn(self, row: dict[str, Any]) -> None:
        now = time.monotonic()
        turn = max(now, self._next_turn.get(row["id"], 0.0))
        self._next_turn[row["id"]] = turn + _GAP_S.get(str(row["provider_type"]), 0.0)
        if turn > now:
            await asyncio.sleep(turn - now)

    async def _send_through(self, impl: Any, row: dict[str, Any], msg: EmailMessagePayload, key: str) -> EmailSendResult:
        try:
            cfg = json.loads(row.get("config_json") or "{}")
        except Exception:
            cfg = {}
        sec = self._decrypt_provider_secrets(row)
        if row["provider_type"] == "resend" and not row.get("owner_user_id") and not sec.get("api_key"):
            # The server's own key is only for the server's own senders, never for one a user added.
            sec = {**sec, "api_key": await asyncio.to_thread(load_fallback_resend_api_key)}

        # Respect provider's configured sender unless msg explicitly overrides for auth/summary
        effective_from = str(row.get("from_email") or msg.from_email)
        if msg.purpose in CODE_PURPOSES and effective_from.endswith(f"@{DEFAULT_FROM_DOMAIN}"):
            effective_from = DEFAULT_AUTH_FROM
        letter = replace(msg, from_email=effective_from, from_name=str(row.get("from_name") or msg.from_name or "Plane Alerts"))
        extra: dict[str, Any] = {}
        if isinstance(impl, SMTPProvider):
            extra["inside_allowed"] = not row.get("owner_user_id") or row.get("owner_role") in {"owner", "admin"}
        return await impl.send(
            letter, config=cfg, secrets=sec, provider_id=row["id"], provider_name=str(row["name"] or row["provider_type"]), key=key, **extra
        )

    async def send_auth_code_callback(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Bridge callback registered with app.v7.verification_dispatcher.register_email_sender()."""
        msg = EmailMessagePayload(
            to=str(payload["to"]),
            subject=str(payload["subject"]),
            text=str(payload["text"]),
            html=str(payload.get("html") or ""),
            from_email=DEFAULT_AUTH_FROM,
            from_name="Plane Alerts",
            purpose=str(payload.get("purpose") or "signup"),
            user_id=payload.get("user_id"),
        )
        # verification_dispatcher already created the email_delivery_logs row; don't duplicate
        res = await self.send_email(msg, record_log=False)
        return {
            "ok": res.ok,
            "provider_id": res.provider_id,
            "provider_type": res.provider_type,
            "message_id": res.message_id,
            "error": res.error,
            "reason": res.reason,
            "retry_at": res.retry_at,
        }

    async def diagnose(
        self,
        *,
        domain: str = DEFAULT_FROM_DOMAIN,
        test_recipient: str | None = None,
        send_test: bool = False,
    ) -> dict[str, Any]:
        """Live port + DNS (SPF/DKIM/DMARC/MX + root iCloud MX check) + optional test send."""
        def _probe_ports() -> list[dict[str, Any]]:
            targets = [
                ("api.resend.com", 443, "Resend HTTPS API"),
                ("smtp.resend.com", 587, "Resend SMTP STARTTLS"),
                ("smtp.resend.com", 465, "Resend SMTPS"),
                ("127.0.0.1", 25, "Local Postfix SMTP"),
                ("gmail-smtp-in.l.google.com", 25, "Outbound Direct TCP 25 (Gmail MX)"),
            ]
            out: list[dict[str, Any]] = []
            for host, port, label in targets:
                try:
                    ip = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
                    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    s.settimeout(2.5)
                    s.connect((ip, port))
                    s.close()
                    out.append({"label": label, "host": host, "port": port, "open": True, "detail": f"Connected ({ip})"})
                except Exception as exc:
                    out.append({"label": label, "host": host, "port": port, "open": False, "detail": f"{type(exc).__name__}: {exc}"[:120]})
            return out

        def _probe_dns() -> dict[str, Any]:
            dns_report: dict[str, Any] = {"domain": domain, "records": {}, "root_mx_untouched": None}
            try:
                import dns.resolver  # dnspython is pinned in requirements.lock

                resolver = dns.resolver.Resolver()
                resolver.lifetime = 3.0

                def _q(name: str, rtype: str) -> list[str]:
                    try:
                        ans = resolver.resolve(name, rtype)
                        return [str(r).strip() for r in ans]
                    except Exception:
                        return []

                dns_report["records"]["resend_dkim"] = _q(f"resend._domainkey.{domain}", "TXT")
                dns_report["records"]["send_spf"] = _q(f"send.{domain}", "TXT")
                dns_report["records"]["send_mx"] = _q(f"send.{domain}", "MX")
                dns_report["records"]["dmarc"] = _q(f"_dmarc.{domain}", "TXT")
                parts = domain.split(".")
                if len(parts) >= 3:
                    root_domain = ".".join(parts[-2:])
                    root_mx = _q(root_domain, "MX")
                    dns_report["records"]["root_mx"] = root_mx
                    dns_report["root_mx_untouched"] = any("icloud.com" in rec.lower() for rec in root_mx)
            except Exception as exc:
                dns_report["error"] = str(exc)
            return dns_report

        ports, dns_info = await asyncio.gather(
            asyncio.to_thread(_probe_ports),
            asyncio.to_thread(_probe_dns),
        )
        report: dict[str, Any] = {
            "active_email_mode": await self._db.aget_setting("active_email_mode", "auto_failover"),
            "resend_local_secret_present": bool(load_fallback_resend_api_key()),
            "ports": ports,
            "dns": dns_info,
        }
        if send_test and test_recipient:
            test_res = await self.send_email(
                EmailMessagePayload(
                    to=test_recipient,
                    subject="Plane Alerts test email",
                    text="It works. This server can send sign-in codes and daily summaries.",
                    html=layout.letter("It works.", layout.text("This server can send sign-in codes and daily summaries."), why="You get this because somebody tested the email settings of this server."),
                    from_email=DEFAULT_SUMMARY_FROM,
                    purpose="diagnostic",
                )
            )
            report["test_send"] = {
                "ok": test_res.ok,
                "provider_type": test_res.provider_type,
                "provider_name": test_res.provider_name,
                "message_id": test_res.message_id,
                "error": test_res.error,
            }
        return report


email_manager = EmailManager(db=v7_db, vault=secret_vault)
