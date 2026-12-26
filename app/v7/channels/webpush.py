"""Pure-cryptography RFC 8291 (aes128gcm) + RFC 8292 (VAPID ES256) Web Push channel.

Works natively with Apple Push Notification service (iOS 16.4+ Home Screen PWA),
Google FCM (Android Chrome / Edge / Brave), Mozilla AutoPush, and Desktop browsers
at $0 cost and zero extra binary dependencies beyond pinned ``cryptography`` & ``httpx``.
"""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
import logging
import os
import sqlite3
import struct
import threading
import time
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
import httpx

from app.v7.alert_books import alert_books, read
from app.v7.channels.base import ChannelResult, FlightAlertPayload
from app.v7.channels.reach import Reach, Unreachable
from app.v7.db import V7Database, utc_now_iso, v7_db
from app.v7.outside import InsideAddress, looks_inside, outside_transport
from app.v7.security import SecretVault, secret_vault

logger = logging.getLogger(__name__)

_DEFAULT_VAPID_SUBJECT = "mailto:noreply@mail.xtenrore.com"
_WEBPUSH_INFO_PREFIX = b"WebPush: info\x00"
_CEK_INFO = b"Content-Encoding: aes128gcm\x00"
_NONCE_INFO = b"Content-Encoding: nonce\x00"

# Each push service has its own lane, so one that hangs cannot hold up the others.
_PUSH_SERVICES = ("googleapis.com", "push.apple.com", "mozilla.com", "notify.windows.com")
_LANE_WIDTH = 64
_OTHER_LANE_WIDTH = 16
_PASSING_STATUS = frozenset({408, 425, 429})
_SAME_ERROR_NOTED_AGAIN_S = 60.0
_LOG_KEPT = timedelta(days=30)
_LOG_TIDIED_EVERY_S = 3600.0


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(data: str) -> bytes:
    cleaned = str(data or "").strip()
    pad = "=" * (-len(cleaned) % 4)
    return base64.urlsafe_b64decode((cleaned + pad).encode("ascii"))


def validate_push_subscription_keys(endpoint: str, p256dh: str, auth: str) -> tuple[str, str, str]:
    """Validate HTTPS push endpoint & RFC 8291 P-256/auth subscription keys."""
    ep = str(endpoint or "").strip()
    parsed = urlsplit(ep)
    if parsed.scheme != "https" or not parsed.hostname or looks_inside(parsed.hostname):
        raise ValueError("Push subscription endpoint must be a valid public https:// URL.")
    if len(ep) > 1024:
        raise ValueError("Push subscription endpoint URL is too long.")

    try:
        ua_pub = b64url_decode(p256dh)
        auth_bytes = b64url_decode(auth)
    except Exception as exc:
        raise ValueError("Invalid base64url encoding in push keys.") from exc

    if len(ua_pub) != 65 or ua_pub[0] != 0x04:
        raise ValueError("p256dh must be a 65-byte uncompressed P-256 public key.")
    try:
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_pub)
    except Exception as exc:
        raise ValueError("p256dh is not a valid P-256 elliptic curve point.") from exc

    if not 12 <= len(auth_bytes) <= 32:
        raise ValueError("auth secret must be 12–32 bytes.")

    return ep, b64url_encode(ua_pub), b64url_encode(auth_bytes)


def encrypt_webpush_payload(
    plaintext: bytes,
    *,
    ua_public_b64url: str,
    auth_secret_b64url: str,
    salt: bytes | None = None,
    ephemeral_private_key: ec.EllipticCurvePrivateKey | None = None,
) -> bytes:
    """Encrypt a push payload using RFC 8291 + RFC 8188 (``aes128gcm``)."""
    ua_pub_bytes = b64url_decode(ua_public_b64url)
    auth_secret = b64url_decode(auth_secret_b64url)
    ua_pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_pub_bytes)

    as_priv = ephemeral_private_key or ec.generate_private_key(ec.SECP256R1())
    as_pub_bytes = as_priv.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    salt_bytes = salt if salt is not None else os.urandom(16)
    if len(salt_bytes) != 16:
        raise ValueError("RFC 8291 salt must be exactly 16 bytes.")

    ecdh_secret = as_priv.exchange(ec.ECDH(), ua_pub)
    ikm = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=auth_secret,
        info=_WEBPUSH_INFO_PREFIX + ua_pub_bytes + as_pub_bytes,
    ).derive(ecdh_secret)

    cek = HKDF(
        algorithm=hashes.SHA256(),
        length=16,
        salt=salt_bytes,
        info=_CEK_INFO,
    ).derive(ikm)
    nonce = HKDF(
        algorithm=hashes.SHA256(),
        length=12,
        salt=salt_bytes,
        info=_NONCE_INFO,
    ).derive(ikm)

    # RFC 8188 final record delimiter 0x02
    padded = plaintext + b"\x02"
    ciphertext = AESGCM(cek).encrypt(nonce, padded, None)
    record_size = max(4096, len(padded) + 64)
    header = salt_bytes + struct.pack("!IB", record_size, len(as_pub_bytes)) + as_pub_bytes
    return header + ciphertext


def decrypt_webpush_payload(
    body: bytes,
    *,
    ua_private_key: ec.EllipticCurvePrivateKey,
    auth_secret_b64url: str,
) -> bytes:
    """Decrypt an RFC 8291 ``aes128gcm`` payload (used for cryptographic verification & tests)."""
    if len(body) < 86 + 17:
        raise ValueError("aes128gcm payload too short.")
    salt_bytes = body[:16]
    _rs, idlen = struct.unpack("!IB", body[16:21])
    as_pub_bytes = body[21 : 21 + idlen]
    ciphertext = body[21 + idlen :]

    as_pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_pub_bytes)
    ua_pub_bytes = ua_private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    auth_secret = b64url_decode(auth_secret_b64url)

    ecdh_secret = ua_private_key.exchange(ec.ECDH(), as_pub)
    ikm = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=auth_secret,
        info=_WEBPUSH_INFO_PREFIX + ua_pub_bytes + as_pub_bytes,
    ).derive(ecdh_secret)
    cek = HKDF(algorithm=hashes.SHA256(), length=16, salt=salt_bytes, info=_CEK_INFO).derive(ikm)
    nonce = HKDF(algorithm=hashes.SHA256(), length=12, salt=salt_bytes, info=_NONCE_INFO).derive(ikm)

    padded = AESGCM(cek).decrypt(nonce, ciphertext, None)
    # Strip trailing 0x00 padding bytes and final 0x02 delimiter
    idx = len(padded) - 1
    while idx >= 0 and padded[idx] == 0:
        idx -= 1
    if idx < 0 or padded[idx] != 0x02:
        raise ValueError("Missing RFC 8188 final record delimiter 0x02.")
    return padded[:idx]


@dataclass(slots=True)
class VapidKeyPair:
    key_id: str
    public_key_b64url: str
    private_key: ec.EllipticCurvePrivateKey
    subject: str


class VapidKeyManager:
    """Generates, encrypts (AES-256-GCM), persists in SQL, and signs RFC 8292 VAPID JWTs."""

    def __init__(self, db: V7Database = v7_db, vault: SecretVault = secret_vault) -> None:
        self._db = db
        self._vault = vault
        self._lock = threading.RLock()
        self._cached: VapidKeyPair | None = None
        self._cached_db_path: str | None = None

    def reset_cache(self) -> None:
        with self._lock:
            self._cached = None
            self._cached_db_path = None

    @property
    def loaded(self) -> bool:
        return self._cached is not None and self._cached_db_path == str(self._db.path)

    def get_or_create(self) -> VapidKeyPair:
        with self._lock:
            current_path = str(self._db.path)
            if self._cached is not None and self._cached_db_path == current_path:
                return self._cached

            row = self._db.fetch_one(
                "SELECT id, public_key_b64url, encrypted_private_pem, subject FROM vapid_keys WHERE is_active = 1 ORDER BY created_at DESC LIMIT 1"
            )
            if row is not None:
                pem = self._vault.decrypt_text(row["encrypted_private_pem"], aad=f"vapid:{row['id']}")
                priv = serialization.load_pem_private_key(pem.encode("ascii"), password=None)
                assert isinstance(priv, ec.EllipticCurvePrivateKey)
                pair = VapidKeyPair(
                    key_id=str(row["id"]),
                    public_key_b64url=str(row["public_key_b64url"]),
                    private_key=priv,
                    subject=str(row["subject"] or _DEFAULT_VAPID_SUBJECT),
                )
                self._cached = pair
                self._cached_db_path = current_path
                return pair

            key_id = uuid4().hex
            priv = ec.generate_private_key(ec.SECP256R1())
            pub_raw = priv.public_key().public_bytes(
                encoding=serialization.Encoding.X962,
                format=serialization.PublicFormat.UncompressedPoint,
            )
            pub_b64 = b64url_encode(pub_raw)
            pem_str = priv.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            ).decode("ascii")
            enc_pem = self._vault.encrypt_text(pem_str, aad=f"vapid:{key_id}")
            subject = os.getenv("V7_VAPID_SUBJECT", "").strip() or _DEFAULT_VAPID_SUBJECT

            self._db.execute(
                """
                INSERT INTO vapid_keys (id, public_key_b64url, encrypted_private_pem, subject, is_active, created_at)
                VALUES (?, ?, ?, ?, 1, ?)
                """,
                (key_id, pub_b64, enc_pem, subject, utc_now_iso()),
            )
            pair = VapidKeyPair(key_id=key_id, public_key_b64url=pub_b64, private_key=priv, subject=subject)
            self._cached = pair
            self._cached_db_path = current_path
            return pair

    def build_authorization_header(self, endpoint: str, *, ttl_seconds: int = 43200) -> str:
        """Build an RFC 8292 ``Authorization: vapid t=..., k=...`` header for ``endpoint``."""
        pair = self.get_or_create()
        parsed = urlsplit(endpoint)
        aud = f"{parsed.scheme}://{parsed.netloc}"
        header_b64 = b64url_encode(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode("utf-8"))
        claims = {
            "aud": aud,
            "exp": int(time.time()) + max(60, min(86400, int(ttl_seconds))),
            "sub": pair.subject,
        }
        payload_b64 = b64url_encode(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        der_sig = pair.private_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
        r, s = decode_dss_signature(der_sig)
        raw_sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
        jwt_token = f"{header_b64}.{payload_b64}.{b64url_encode(raw_sig)}"
        return f"vapid t={jwt_token}, k={pair.public_key_b64url}"


vapid_manager = VapidKeyManager(v7_db, secret_vault)


def _service_of(endpoint: str) -> str:
    host = (urlsplit(endpoint).hostname or "").lower()
    return next((name for name in _PUSH_SERVICES if host == name or host.endswith("." + name)), "other")


def _topic(tag: str) -> str:
    """A waiting push is replaced by the next one with the same topic (RFC 8030: at most 32 characters)."""
    return b64url_encode(hashlib.sha256(tag.encode("utf-8")).digest()[:18])


def _retry_after_s(header: str) -> float:
    """Seconds to wait, from a number or a date; 0 when the service did not say."""
    text = str(header or "").strip()
    if not text:
        return 0.0
    try:
        if text.isdigit():
            return float(text)
        return max(0.0, (parsedate_to_datetime(text) - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return 0.0


class WebPushChannel:
    """Primary native notification channel delivering RFC 8291/8292 pushes to iOS, Android & Desktop."""

    name = "webpush"

    def __init__(
        self,
        *,
        db: V7Database = v7_db,
        vapid: VapidKeyManager = vapid_manager,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = 10.0,
    ) -> None:
        self._db = db
        self._vapid = vapid
        self._transport = transport
        self._timeout = timeout_seconds
        self._client: httpx.AsyncClient | None = None
        self._lanes: dict[str, asyncio.Semaphore] = {}
        self._reach: dict[str, Reach] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._noted: dict[str, tuple[str, float]] = {}
        self._log_tidied = 0.0

    def set_transport(self, transport: httpx.AsyncBaseTransport | None) -> None:
        """Override HTTP transport (primarily for deterministic automated testing)."""
        self._transport = transport
        self._client = None

    async def close(self) -> None:
        client, self._client = self._client, None
        if client is not None and self._loop is asyncio.get_running_loop():
            await client.aclose()

    async def _post(self, endpoint: str, body: bytes, headers: dict[str, str]) -> tuple[int, str, str]:
        """Status, start of the answer and Retry-After. The time limits hold for the request as a whole."""
        loop = asyncio.get_running_loop()
        if self._client is None or self._loop is not loop:
            self._loop, self._lanes, self._reach = loop, {}, {}
            limits = httpx.Limits(max_connections=None, max_keepalive_connections=64, keepalive_expiry=60.0)
            # Browsers name the address, so it must not lead into our own network.
            transport = self._transport or outside_transport(limits)
            self._client = httpx.AsyncClient(transport=transport, timeout=self._timeout, limits=limits)
        service = _service_of(endpoint)
        lane = self._lanes.get(service)
        if lane is None:
            lane = self._lanes[service] = asyncio.Semaphore(_OTHER_LANE_WIDTH if service == "other" else _LANE_WIDTH)
        try:
            async with asyncio.timeout(self._timeout):
                await lane.acquire()
        except TimeoutError:
            raise Unreachable from None
        code, text, retry_after = 0, b"", ""
        try:
            with self._reach_of(endpoint).attempt(is_answer=lambda _exc: code > 0):
                async with asyncio.timeout(self._timeout):
                    async with self._client.stream("POST", endpoint, content=body, headers=headers) as answer:
                        code, retry_after = answer.status_code, answer.headers.get("Retry-After", "")
                        async for chunk in answer.aiter_bytes():
                            text += chunk
                            if len(text) > 2048:
                                break
        except Exception:
            if not code:  # with a status the service has decided, whatever happens to the rest of its answer
                raise
        finally:
            lane.release()
        return code, text[:180].decode("utf-8", "replace"), retry_after

    def _reach_of(self, endpoint: str) -> Reach:
        host = urlsplit(endpoint).hostname or ""
        reach = self._reach.get(host)
        if reach is None:
            while len(self._reach) >= 1000:
                self._reach.pop(next(iter(self._reach)))
            reach = self._reach[host] = Reach()
        return reach

    async def send_to_subscription(
        self,
        sub: dict[str, Any],
        payload: FlightAlertPayload,
    ) -> dict[str, Any]:
        """Send to one device. Once the push service has accepted, the answer is "sent", whatever the database does."""
        endpoint = str(sub["endpoint"])
        not_tried = {
            "subscription_id": str(sub["id"]), "platform": str(sub.get("platform") or ""), "status": "failed", "http_status": None,
            "error": "the push service cannot be reached at the moment", "again": True, "busy": True, "retry_after_s": 0.0,
        }
        if self._reach_of(endpoint).must_wait():
            return not_tried
        body_bytes = json.dumps(payload.to_webpush_json(), separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        try:
            if not self._vapid.loaded:
                await asyncio.to_thread(self._vapid.get_or_create)
            encrypted = encrypt_webpush_payload(
                body_bytes,
                ua_public_b64url=str(sub["p256dh"]),
                auth_secret_b64url=str(sub["auth"]),
            )
            auth_header = self._vapid.build_authorization_header(endpoint)
        except Exception as exc:
            again = isinstance(exc, sqlite3.OperationalError)
            return await self._done(sub, payload, "failed", None, f"encrypt_error:{type(exc).__name__}:{exc}", again=again)

        headers = {
            "Authorization": auth_header,
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
            "TTL": str(max(0, min(86400, int(payload.ttl_seconds)))),
            "Urgency": payload.urgency if payload.urgency in {"very-low", "low", "normal", "high"} else "high",
        }
        if payload.tag and _service_of(endpoint) != "push.apple.com":
            headers["Topic"] = _topic(payload.tag)

        try:
            code, text, retry_after = await self._post(endpoint, encrypted, headers)
        except Unreachable:
            return not_tried
        except InsideAddress as exc:
            return await self._done(sub, payload, "failed", None, f"address:{exc}")
        except Exception as exc:
            outcome = await self._done(sub, payload, "failed", None, f"network:{type(exc).__name__}:{exc}", again=True)
            return outcome | {"busy": self._reach_of(endpoint).down}

        if 200 <= code < 300:
            return await self._done(sub, payload, "sent", code, "")
        if code in {404, 410}:
            return await self._done(sub, payload, "expired", code, f"HTTP {code} subscription gone")
        # Everything else is our trouble or the push service's, never a reason to switch the device off.
        return await self._done(
            sub, payload, "failed", code, f"HTTP {code}: {text}",
            again=code >= 500 or code in _PASSING_STATUS, retry_after_s=_retry_after_s(retry_after),
        )

    async def _done(
        self,
        sub: dict[str, Any],
        payload: FlightAlertPayload,
        status: str,
        http_status: int | None,
        error: str,
        *,
        again: bool = False,
        retry_after_s: float = 0.0,
    ) -> dict[str, Any]:
        """Hand the result to the books and return it."""
        sub_id, platform, error = str(sub["id"]), str(sub.get("platform") or "desktop"), error[:300]
        if not error or self._is_news(sub_id, error):
            if error:
                service = _service_of(str(sub["endpoint"]))
                if self._is_news(service, error):
                    logger.warning("push_not_accepted service=%s error=%s", service, error[:160])
            entry = alert_books.add(
                self._db, _book_push(sub_id, str(sub["user_id"]), platform, payload.title[:120], status, http_status, error)
            )
            if time.monotonic() - self._log_tidied > _LOG_TIDIED_EVERY_S:
                self._log_tidied = time.monotonic()
                alert_books.add(self._db, _tidy_log)
            # Whoever asked wants to see the result in the device list; an unavailable database is not waited for.
            await alert_books.wait(entry, 0.5)
        if not error:
            self._noted.pop(sub_id, None)
        outcome: dict[str, Any] = {"subscription_id": sub_id, "platform": platform, "status": status, "http_status": http_status}
        if error:
            outcome["error"] = error
        if again:
            outcome |= {"again": True, "retry_after_s": retry_after_s}
        return outcome

    def _is_news(self, who: str, error: str) -> bool:
        """Whether this error is worth writing down; an outage repeats the same one with every try."""
        kind, now = error[:40], time.monotonic()
        last = self._noted.get(who)
        if last is not None and last[0] == kind and now - last[1] < _SAME_ERROR_NOTED_AGAIN_S:
            return False
        while len(self._noted) >= 4096:
            self._noted.pop(next(iter(self._noted)))
        self._noted[who] = (kind, now)
        return True

    async def send_to_user(
        self,
        user_id: str,
        payload: FlightAlertPayload,
        *,
        target_subscription_id: str | None = None,
        skip: frozenset[str] = frozenset(),
    ) -> ChannelResult:
        """Send to all devices of a user side by side."""
        devices = await read(self._db, lambda reader: reader.fetch_all(
            "SELECT * FROM push_subscriptions WHERE user_id = ? AND is_active = 1 ORDER BY updated_at DESC", (user_id,)
        ))
        subs = [
            sub for sub in devices
            if str(sub["id"]) not in skip and target_subscription_id in (None, "", str(sub["id"]))
        ]

        res = ChannelResult(channel=self.name)
        if not subs:
            res.skipped = True
            return res

        res.attempted = len(subs)
        res.details = list(await asyncio.gather(*(self.send_to_subscription(sub, payload) for sub in subs)))
        for outcome in res.details:
            if outcome["status"] == "sent":
                res.delivered += 1
                res.served.append(outcome["subscription_id"])
            elif outcome["status"] == "expired":
                res.expired += 1
            else:
                res.failed += 1
            res.again = res.again or bool(outcome.get("again"))
            res.busy = res.busy or bool(outcome.get("busy"))
            res.retry_after_s = max(res.retry_after_s, outcome.get("retry_after_s", 0.0))
        return res


def _book_push(
    sub_id: str, user_id: str, platform: str, title: str, status: str, http_status: int | None, error: str
):
    """The write that notes one push on the device and in the delivery log."""
    now = utc_now_iso()

    def write(conn: sqlite3.Connection) -> None:
        if status == "sent":
            conn.execute(
                "UPDATE push_subscriptions SET fail_count = 0, last_push_at = ?, last_error = '', updated_at = ? WHERE id = ?",
                (now, now, sub_id),
            )
        elif status == "expired":
            conn.execute(
                "UPDATE push_subscriptions SET is_active = 0, fail_count = fail_count + 1, last_error = ?, updated_at = ? WHERE id = ?",
                (error, now, sub_id),
            )
        else:
            conn.execute(
                "UPDATE push_subscriptions SET last_error = ?, updated_at = ? WHERE id = ?", (error, now, sub_id)
            )
        conn.execute(
            """
            INSERT INTO push_delivery_logs (
                id, user_id, subscription_id, platform, title, status, http_status, error_message, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (uuid4().hex, user_id, sub_id, platform, title, status, http_status, error, now),
        )

    return write


def _tidy_log(conn: sqlite3.Connection) -> None:
    """Remove old log entries, a limited number at a time."""
    before = (datetime.now(timezone.utc) - _LOG_KEPT).isoformat()
    for status in ("sent", "expired", "failed"):
        conn.execute(
            "DELETE FROM push_delivery_logs WHERE id IN "
            "(SELECT id FROM push_delivery_logs WHERE status = ? AND created_at < ? LIMIT 2000)",
            (status, before),
        )


webpush_channel = WebPushChannel(db=v7_db, vapid=vapid_manager)
