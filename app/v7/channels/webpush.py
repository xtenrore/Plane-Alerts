"""Pure-cryptography RFC 8291 (aes128gcm) + RFC 8292 (VAPID ES256) Web Push channel.

Works natively with Apple Push Notification service (iOS 16.4+ Home Screen PWA),
Google FCM (Android Chrome / Edge / Brave), Mozilla AutoPush, and Desktop browsers
at $0 cost and zero extra binary dependencies beyond pinned ``cryptography`` & ``httpx``.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
import json
import logging
import os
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

from app.v7.channels.base import ChannelResult, FlightAlertPayload
from app.v7.db import V7Database, utc_now_iso, v7_db
from app.v7.security import SecretVault, secret_vault

logger = logging.getLogger(__name__)

_DEFAULT_VAPID_SUBJECT = "mailto:noreply@mail.xtenrore.com"
_WEBPUSH_INFO_PREFIX = b"WebPush: info\x00"
_CEK_INFO = b"Content-Encoding: aes128gcm\x00"
_NONCE_INFO = b"Content-Encoding: nonce\x00"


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
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("Push subscription endpoint must be a valid https:// URL.")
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

    def set_transport(self, transport: httpx.AsyncBaseTransport | None) -> None:
        """Override HTTP transport (primarily for deterministic automated testing)."""
        self._transport = transport

    async def send_to_subscription(
        self,
        sub: dict[str, Any],
        payload: FlightAlertPayload,
    ) -> dict[str, Any]:
        sub_id = str(sub["id"])
        user_id = str(sub["user_id"])
        platform = str(sub.get("platform") or "desktop")
        endpoint = str(sub["endpoint"])
        body_bytes = json.dumps(payload.to_webpush_json(), separators=(",", ":"), ensure_ascii=False).encode("utf-8")

        try:
            encrypted = encrypt_webpush_payload(
                body_bytes,
                ua_public_b64url=str(sub["p256dh"]),
                auth_secret_b64url=str(sub["auth"]),
            )
            auth_header = self._vapid.build_authorization_header(endpoint)
        except Exception as exc:
            err = f"encrypt_error:{type(exc).__name__}:{exc}"[:300]
            await self._record_failure(sub_id, user_id, platform, payload.title, None, err, deactivate=False)
            return {"subscription_id": sub_id, "platform": platform, "status": "failed", "error": err}

        headers = {
            "Authorization": auth_header,
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
            "TTL": str(max(0, min(86400, int(payload.ttl_seconds)))),
            "Urgency": payload.urgency if payload.urgency in {"very-low", "low", "normal", "high"} else "high",
        }
        is_apple_endpoint = "push.apple.com" in endpoint.lower()
        if payload.tag and not is_apple_endpoint:
            clean_topic = "".join(ch for ch in payload.tag if ch.isalnum() or ch in "-_")[:32]
            # RFC 8030 Topic must be valid URL-safe base64; len % 4 == 1 is invalid base64
            if len(clean_topic) % 4 == 1:
                clean_topic = clean_topic[:-1]
            if clean_topic:
                headers["Topic"] = clean_topic

        client_kwargs: dict[str, Any] = {"timeout": self._timeout}
        if self._transport is not None:
            client_kwargs["transport"] = self._transport

        now = utc_now_iso()
        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                resp = await client.post(endpoint, content=encrypted, headers=headers)
        except Exception as exc:
            err = f"network:{type(exc).__name__}:{exc}"[:300]
            await self._record_failure(sub_id, user_id, platform, payload.title, None, err, deactivate=False)
            return {"subscription_id": sub_id, "platform": platform, "status": "failed", "http_status": None, "error": err}

        code = int(resp.status_code)
        if 200 <= code < 300:
            await self._db.aexecute(
                "UPDATE push_subscriptions SET fail_count = 0, last_push_at = ?, last_error = '', updated_at = ? WHERE id = ?",
                (now, now, sub_id),
            )
            await self._log_delivery(user_id, sub_id, platform, payload.title, "sent", code, "")
            return {"subscription_id": sub_id, "platform": platform, "status": "sent", "http_status": code}

        if code in {404, 410}:
            err = f"HTTP {code} subscription gone"
            await self._record_failure(sub_id, user_id, platform, payload.title, code, err, deactivate=True)
            return {"subscription_id": sub_id, "platform": platform, "status": "expired", "http_status": code, "error": err}

        if code == 400:
            # HTTP 400 is a request-formatting error, never an expired user subscription.
            err = f"HTTP {code}: {(resp.text or '')[:180]}"
            await self._record_failure(
                sub_id, user_id, platform, payload.title, code, err, deactivate=False, count_toward_disable=False
            )
            return {"subscription_id": sub_id, "platform": platform, "status": "failed", "http_status": code, "error": err}

        err = f"HTTP {code}: {(resp.text or '')[:180]}"
        await self._record_failure(sub_id, user_id, platform, payload.title, code, err, deactivate=False)
        return {"subscription_id": sub_id, "platform": platform, "status": "failed", "http_status": code, "error": err}

    async def _record_failure(
        self,
        sub_id: str,
        user_id: str,
        platform: str,
        title: str,
        http_status: int | None,
        error: str,
        *,
        deactivate: bool,
        count_toward_disable: bool = True,
    ) -> None:
        now = utc_now_iso()
        if deactivate:
            await self._db.aexecute(
                "UPDATE push_subscriptions SET is_active = 0, fail_count = fail_count + 1, last_error = ?, updated_at = ? WHERE id = ?",
                (error[:300], now, sub_id),
            )
            await self._log_delivery(user_id, sub_id, platform, title, "expired", http_status, error)
        elif not count_toward_disable:
            await self._db.aexecute(
                "UPDATE push_subscriptions SET last_error = ?, updated_at = ? WHERE id = ?",
                (error[:300], now, sub_id),
            )
            await self._log_delivery(user_id, sub_id, platform, title, "failed", http_status, error)
        else:
            await self._db.aexecute(
                """
                UPDATE push_subscriptions
                SET fail_count = fail_count + 1,
                    is_active = CASE WHEN fail_count + 1 >= 5 THEN 0 ELSE is_active END,
                    last_error = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (error[:300], now, sub_id),
            )
            await self._log_delivery(user_id, sub_id, platform, title, "failed", http_status, error)

    async def _log_delivery(
        self,
        user_id: str,
        sub_id: str,
        platform: str,
        title: str,
        status_str: str,
        http_status: int | None,
        error: str,
    ) -> None:
        await self._db.aexecute(
            """
            INSERT INTO push_delivery_logs (
                id, user_id, subscription_id, platform, title, status, http_status, error_message, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (uuid4().hex, user_id, sub_id, platform, title[:120], status_str, http_status, error[:300], utc_now_iso()),
        )

    async def send_to_user(
        self,
        user_id: str,
        payload: FlightAlertPayload,
        *,
        target_subscription_id: str | None = None,
    ) -> ChannelResult:
        if target_subscription_id:
            subs = await self._db.afetch_all(
                "SELECT * FROM push_subscriptions WHERE id = ? AND user_id = ? AND is_active = 1",
                (target_subscription_id, user_id),
            )
        else:
            subs = await self._db.afetch_all(
                "SELECT * FROM push_subscriptions WHERE user_id = ? AND is_active = 1 ORDER BY updated_at DESC",
                (user_id,),
            )

        res = ChannelResult(channel=self.name)
        if not subs:
            res.skipped = True
            return res

        res.attempted = len(subs)
        for sub in subs:
            outcome = await self.send_to_subscription(sub, payload)
            res.details.append(outcome)
            if outcome["status"] == "sent":
                res.delivered += 1
            elif outcome["status"] == "expired":
                res.expired += 1
            else:
                res.failed += 1
        return res


webpush_channel = WebPushChannel(db=v7_db, vapid=vapid_manager)
