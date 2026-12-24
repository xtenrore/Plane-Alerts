"""Multi-provider Email Manager with encrypted secrets, quota failover & live DNS/SMTP diagnostics."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
import socket
from typing import Any
from uuid import uuid4

from app.v7.db import V7Database, utc_now_iso, v7_db
from app.v7.email.providers import (
    BrevoAPIProvider,
    CloudflareWorkerProvider,
    DEFAULT_AUTH_FROM,
    DEFAULT_FROM_DOMAIN,
    DEFAULT_SUMMARY_FROM,
    EmailMessagePayload,
    EmailSendResult,
    ResendAPIProvider,
    SMTPProvider,
    load_fallback_resend_api_key,
)
from app.v7.security import SecretVault, secret_vault

logger = logging.getLogger(__name__)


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
        """Auto-register Resend on verified mail.xtenrore.com when local secret key exists and DB has no resend provider."""
        if not load_fallback_resend_api_key():
            return
        existing = self._db.fetch_one(
            "SELECT id FROM email_providers WHERE owner_user_id IS NULL AND provider_type = 'resend' LIMIT 1"
        )
        if existing is not None:
            return
        now = utc_now_iso()
        pid = uuid4().hex
        self._db.execute(
            """
            INSERT INTO email_providers (
                id, owner_user_id, name, provider_type, priority, enabled,
                from_email, from_name, config_json, encrypted_secrets,
                daily_limit, sent_today, sent_today_date, last_error, last_success_at,
                created_at, updated_at
            ) VALUES (?, NULL, 'Resend (mail.xtenrore.com)', 'resend', 10, 1, ?, 'Plane Alerts', ?, '', 100, 0, '', '', NULL, ?, ?)
            """,
            (
                pid,
                DEFAULT_SUMMARY_FROM,
                json.dumps({"endpoint": "https://api.resend.com/emails", "use_local_secret_fallback": True}),
                now,
                now,
            ),
        )
        # Prefer auto_failover/resend if still on untouched default local_smtp
        if self._db.get_setting("active_email_mode", "local_smtp") == "local_smtp":
            self._db.set_settings({"active_email_mode": "auto_failover"})

    def _select_candidates(self, *, owner_user_id: str | None = None) -> list[dict[str, Any]]:
        """Return ordered candidate provider rows, honoring user override -> active_email_mode -> failover."""
        candidates: list[dict[str, Any]] = []
        if owner_user_id:
            user_rows = self._db.fetch_all(
                """
                SELECT * FROM email_providers
                WHERE owner_user_id = ? AND enabled = 1
                ORDER BY priority ASC, created_at ASC
                """,
                (owner_user_id,),
            )
            candidates.extend(user_rows)

        global_rows = self._db.fetch_all(
            """
            SELECT * FROM email_providers
            WHERE owner_user_id IS NULL AND enabled = 1
            ORDER BY priority ASC, created_at ASC
            """
        )
        mode = str(self._db.get_setting("active_email_mode", "auto_failover") or "auto_failover")
        if mode == "auto_failover":
            candidates.extend(global_rows)
        else:
            preferred = [r for r in global_rows if r["provider_type"] == mode]
            others = [r for r in global_rows if r["provider_type"] != mode]
            # Put mode-matched providers first; if none configured for mode, fall back cleanly
            candidates.extend(preferred or others)

        # Fallback virtual Resend provider if local secret exists even when table is empty
        if not candidates and load_fallback_resend_api_key():
            candidates.append(
                {
                    "id": None,
                    "name": "Resend (env/secret)",
                    "provider_type": "resend",
                    "from_email": DEFAULT_SUMMARY_FROM,
                    "from_name": "Plane Alerts",
                    "config_json": '{"endpoint":"https://api.resend.com/emails"}',
                    "encrypted_secrets": "",
                    "daily_limit": 100,
                    "sent_today": 0,
                    "sent_today_date": "",
                }
            )
        return candidates

    def _within_daily_quota(self, row: dict[str, Any], today_utc: str) -> bool:
        limit = int(row.get("daily_limit") or 0)
        if limit <= 0:
            return True
        if str(row.get("sent_today_date") or "") != today_utc:
            return True
        return int(row.get("sent_today") or 0) < limit

    def _decrypt_provider_secrets(self, row: dict[str, Any]) -> dict[str, Any]:
        enc = str(row.get("encrypted_secrets") or "").strip()
        if not enc or not row.get("id"):
            return {}
        try:
            return self._vault.decrypt_dict(enc, aad=f"email_provider:{row['id']}")
        except Exception as exc:
            logger.warning("Could not decrypt secrets for email provider %s: %s", row.get("id"), exc)
            return {}

    async def send_email(
        self,
        msg: EmailMessagePayload,
        *,
        owner_user_id: str | None = None,
        record_log: bool = True,
    ) -> EmailSendResult:
        """Send an email through ordered providers with quota check & automatic failover."""
        self.ensure_default_providers()
        today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        candidates = self._select_candidates(owner_user_id=owner_user_id)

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

        if not candidates:
            err = "No enabled email providers configured."
            if log_id:
                await self._db.aexecute(
                    "UPDATE email_delivery_logs SET status = 'failed', error_message = ? WHERE id = ?",
                    (err, log_id),
                )
            return EmailSendResult(ok=False, error=err)

        errors: list[str] = []
        attempts = 0
        for row in candidates:
            if not self._within_daily_quota(row, today_utc):
                errors.append(f"{row['name']}: daily_limit_reached")
                continue
            impl = self._provider_impl(str(row["provider_type"]))
            if impl is None:
                continue

            attempts += 1
            try:
                cfg = json.loads(row.get("config_json") or "{}")
            except Exception:
                cfg = {}
            sec = self._decrypt_provider_secrets(row)
            if row["provider_type"] == "resend" and not row.get("owner_user_id") and not sec.get("api_key"):
                # The server's own key is only for the server's own senders, never for one a user added.
                sec = {**sec, "api_key": load_fallback_resend_api_key()}

            # Respect provider's configured sender unless msg explicitly overrides for auth/summary
            effective_from = msg.from_email
            if row.get("from_email"):
                if msg.purpose in {"signup", "password_reset", "email_change"} and str(row["from_email"]).endswith(f"@{DEFAULT_FROM_DOMAIN}"):
                    effective_from = DEFAULT_AUTH_FROM
                else:
                    effective_from = str(row["from_email"])
            effective_msg = EmailMessagePayload(
                to=msg.to,
                subject=msg.subject,
                text=msg.text,
                html=msg.html,
                from_email=effective_from,
                from_name=str(row.get("from_name") or msg.from_name or "Plane Alerts"),
                reply_to=msg.reply_to,
                purpose=msg.purpose,
                user_id=msg.user_id,
            )

            result = await impl.send(
                effective_msg,
                config=cfg,
                secrets=sec,
                provider_id=row.get("id"),
                provider_name=str(row.get("name") or row["provider_type"]),
            )
            now = utc_now_iso()
            if result.ok:
                if row.get("id"):
                    sent_today = (int(row.get("sent_today") or 0) + 1) if row.get("sent_today_date") == today_utc else 1
                    await self._db.aexecute(
                        """
                        UPDATE email_providers
                        SET sent_today = ?, sent_today_date = ?, last_error = '', last_success_at = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (sent_today, today_utc, now, now, row["id"]),
                    )
                if log_id:
                    await self._db.aexecute(
                        """
                        UPDATE email_delivery_logs
                        SET status = 'sent', provider_id = ?, provider_type = ?, attempts = ?,
                            error_message = '', sent_at = ?
                        WHERE id = ?
                        """,
                        (result.provider_id, result.provider_type, attempts, now, log_id),
                    )
                return result

            errors.append(f"{row['name']}: {result.error}")
            if row.get("id"):
                await self._db.aexecute(
                    "UPDATE email_providers SET last_error = ?, updated_at = ? WHERE id = ?",
                    (result.error[:300], now, row["id"]),
                )

        combined_err = " | ".join(errors)[:480] or "All configured email providers failed."
        if log_id:
            await self._db.aexecute(
                "UPDATE email_delivery_logs SET status = 'failed', attempts = ?, error_message = ? WHERE id = ?",
                (max(1, attempts), combined_err, log_id),
            )
        return EmailSendResult(ok=False, error=combined_err)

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
            "active_email_mode": self._db.get_setting("active_email_mode", "auto_failover"),
            "resend_local_secret_present": bool(load_fallback_resend_api_key()),
            "ports": ports,
            "dns": dns_info,
        }
        if send_test and test_recipient:
            test_res = await self.send_email(
                EmailMessagePayload(
                    to=test_recipient,
                    subject="Plane Alerts v7.0 — Live Mail Diagnostic",
                    text="This is a live diagnostic email from Plane Alerts v7.0 confirming your mail delivery pipeline is active.",
                    html="<p><strong>Plane Alerts v7.0</strong> live mail diagnostic succeeded. Your verification and daily rare-planes summary emails are ready.</p>",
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
