"""Argon2id password hashing, AES-256-GCM secret vault, HttpOnly cookie sessions, CSRF & rate limiting."""
from __future__ import annotations

import base64
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import ipaddress
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import HTTPException, Request, Response, status

from app.config import settings
from app.front_door import members
from app.v7.db import OneConnection, V7Database, v7_db
from app.v7.password_desk import argon2

logger = logging.getLogger(__name__)

SESSION_COOKIE_NAME = "pa_v7_session"
CSRF_COOKIE_NAME = "pa_v7_csrf"
CSRF_HEADER_NAME = "x-csrf-token"

_EMAIL_RE = re.compile(r"^[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)+$")
_USERNAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{2,31}$")

# Precomputed dummy Argon2id hash used to equalize login timing when a user does not exist.
_DUMMY_PASSWORD_HASH: str | None = None
_DUMMY_LOCK = threading.Lock()


def _get_dummy_hash() -> str:
    global _DUMMY_PASSWORD_HASH
    with _DUMMY_LOCK:
        if _DUMMY_PASSWORD_HASH is None:
            _DUMMY_PASSWORD_HASH = hash_password("plane-alerts-v7-timing-dummy-secret")
        return _DUMMY_PASSWORD_HASH


def normalize_email(raw: str) -> str:
    email = str(raw or "").strip().lower()
    if len(email) > 254 or not _EMAIL_RE.fullmatch(email):
        raise ValueError("Enter a valid email address.")
    return email


def email_domain(email: str) -> str:
    return email.rsplit("@", 1)[-1].lower()


def normalize_username(raw: str) -> str:
    username = str(raw or "").strip()
    if not _USERNAME_RE.fullmatch(username):
        raise ValueError("Username must be 3–32 characters using letters, numbers, '.', '_' or '-'.")
    return username


def validate_password_strength(password: str) -> str:
    if not isinstance(password, str):
        raise ValueError("Password must be a string.")
    if len(password) < 8:
        raise ValueError("Password must be at least 8 characters long.")
    if len(password) > 128:
        raise ValueError("Password must be at most 128 characters long.")
    if any(ord(ch) < 32 for ch in password):
        raise ValueError("Password contains invalid control characters.")
    if not password.strip():
        raise ValueError("Password cannot be blank.")
    return password


def validate_timezone(raw: str) -> str:
    tz = str(raw or "UTC").strip() or "UTC"
    try:
        ZoneInfo(tz)
    except Exception as exc:
        raise ValueError(f"Unknown IANA timezone: {tz!r}") from exc
    return tz


def hash_password(password: str) -> str:
    """Hash a password with Argon2id (PHC format, 16-byte random salt). Async code goes through `password_desk`."""
    return str(argon2({"password": password}))


def verify_password(password: str, phc_hash: str) -> bool:
    """Constant-time Argon2id PHC verification. Async code goes through `password_desk`."""
    if not password or not phc_hash or not phc_hash.startswith("$argon2id$"):
        return False
    return bool(argon2({"password": password, "phc": phc_hash}))


def dummy_password_verify(password: str) -> None:
    """Spend comparable Argon2id time on non-existent usernames/emails."""
    verify_password(password or "invalid", _get_dummy_hash())


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def generate_session_token() -> str:
    return secrets.token_urlsafe(32)


def generate_csrf_token() -> str:
    return secrets.token_urlsafe(24)


def generate_verification_code() -> str:
    """Generate a cryptographically random 6-digit numeric verification code."""
    return f"{secrets.randbelow(1_000_000):06d}"


def generate_invite_code() -> tuple[str, str]:
    """Generate a readable invite code (PA-XXXX-XXXX-XXXX) and its safe prefix."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    groups = ["".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(3)]
    full = f"PA-{'-'.join(groups)}"
    prefix = f"PA-{groups[0]}-****"
    return full, prefix


class SecretVault:
    """AES-256-GCM vault for encrypting stored SMTP/API secrets & HMAC verification codes."""

    def __init__(self, db: V7Database = v7_db) -> None:
        self._db = db
        self._lock = threading.RLock()
        self._cached_key: bytes | None = None
        self._cached_key_path: Path | None = None

    def reset_cache(self) -> None:
        with self._lock:
            self._cached_key = None
            self._cached_key_path = None

    def _derive_key_bytes(self, raw: str) -> bytes:
        text = raw.strip()
        try:
            decoded = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
            if len(decoded) == 32:
                return decoded
        except Exception:
            pass
        try:
            decoded_hex = bytes.fromhex(text)
            if len(decoded_hex) == 32:
                return decoded_hex
        except ValueError:
            pass
        return hashlib.sha256(text.encode("utf-8")).digest()

    def _key_file_path(self) -> Path:
        return self._db.path.parent / ".v7_master.key"

    def get_key(self) -> bytes:
        with self._lock:
            env_key = os.getenv("V7_MASTER_KEY", "").strip() or settings.v7_master_key.strip()
            if env_key:
                return self._derive_key_bytes(env_key)

            key_path = self._key_file_path()
            if self._cached_key is not None and self._cached_key_path == key_path and key_path.exists():
                return self._cached_key

            key_path.parent.mkdir(parents=True, exist_ok=True)
            if key_path.exists():
                raw = key_path.read_text(encoding="utf-8").strip()
                if raw:
                    self._cached_key = self._derive_key_bytes(raw)
                    self._cached_key_path = key_path
                    return self._cached_key

            generated = secrets.token_bytes(32)
            encoded = base64.urlsafe_b64encode(generated).decode("ascii")
            key_path.write_text(encoded + "\n", encoding="utf-8")
            if os.name != "nt":
                try:
                    os.chmod(key_path, 0o600)
                except OSError:
                    pass
            self._cached_key = generated
            self._cached_key_path = key_path
            return generated

    def encrypt_text(self, plaintext: str, *, aad: str = "") -> str:
        key = self.get_key()
        nonce = os.urandom(12)
        aesgcm = AESGCM(key)
        ct = aesgcm.encrypt(nonce, plaintext.encode("utf-8"), aad.encode("utf-8") if aad else None)
        blob = base64.urlsafe_b64encode(nonce + ct).decode("ascii")
        return f"v7enc:1:{blob}"

    def decrypt_text(self, ciphertext: str, *, aad: str = "") -> str:
        if not ciphertext or not ciphertext.startswith("v7enc:1:"):
            raise ValueError("Unsupported or empty secret envelope.")
        blob = base64.urlsafe_b64decode(ciphertext.split(":", 2)[2].encode("ascii"))
        if len(blob) < 28:
            raise ValueError("Corrupted secret envelope.")
        nonce, ct = blob[:12], blob[12:]
        aesgcm = AESGCM(self.get_key())
        try:
            plain = aesgcm.decrypt(nonce, ct, aad.encode("utf-8") if aad else None)
        except InvalidTag as exc:
            raise ValueError("Failed to authenticate encrypted secret.") from exc
        return plain.decode("utf-8")

    def encrypt_dict(self, payload: dict[str, Any], *, aad: str = "") -> str:
        return self.encrypt_text(json.dumps(payload, separators=(",", ":"), sort_keys=True), aad=aad)

    def decrypt_dict(self, ciphertext: str, *, aad: str = "") -> dict[str, Any]:
        if not ciphertext:
            return {}
        data = json.loads(self.decrypt_text(ciphertext, aad=aad))
        return data if isinstance(data, dict) else {}

    def hmac_code(self, purpose: str, user_id: str, code: str) -> str:
        msg = f"v7-code:{purpose}:{user_id}:{code.strip()}".encode("utf-8")
        return hmac.new(self.get_key(), msg, hashlib.sha256).hexdigest()


secret_vault = SecretVault(v7_db)


class SlidingWindowRateLimiter:
    """Thread-safe in-memory sliding-window rate limiter for auth & security endpoints."""

    _SWEEP_EVERY_S = 60.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = {}
        self._used_until: dict[str, float] = {}
        self._swept = 0.0

    def clear(self) -> None:
        with self._lock:
            self._buckets.clear()
            self._used_until.clear()

    def check(self, key: str, *, limit: int, window_seconds: int) -> tuple[bool, int]:
        now = time.monotonic()
        with self._lock:
            if now - self._swept > self._SWEEP_EVERY_S:
                self._swept = now
                for idle in [k for k, until in self._used_until.items() if until <= now]:
                    del self._buckets[idle], self._used_until[idle]
            bucket = self._buckets.setdefault(key, deque())
            while bucket and bucket[0] <= now - window_seconds:
                bucket.popleft()
            self._used_until[key] = now + window_seconds
            if len(bucket) >= limit:
                return False, max(1, int(bucket[0] + window_seconds - now) + 1)
            bucket.append(now)
            return True, 0

    def give_back(self, key: str) -> None:
        """Forget the newest use of `key`, because it turned out to be a good one."""
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket:
                bucket.pop()

    def enforce(self, key: str, *, limit: int, window_seconds: int, detail: str = "Too many requests. Please slow down.") -> None:
        allowed, retry_after = self.check(key, limit=limit, window_seconds=window_seconds)
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=detail,
                headers={"Retry-After": str(retry_after)},
            )


auth_rate_limiter = SlidingWindowRateLimiter()
_PROXY_NETWORKS = tuple(
    ipaddress.ip_network(net)
    for net in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "::1/128", "fc00::/7", "fe80::/10")
)


def _parse_ip(raw: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(str(raw or "").strip())
    except ValueError:
        return None


def _is_proxy_address(raw: str) -> bool:
    """True for loopback and private peers: cloudflared, a container bridge or a LAN proxy."""
    ip = _parse_ip(raw)
    if ip is None:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    ip = mapped or ip
    return any(ip.version == net.version and ip in net for net in _PROXY_NETWORKS)


def client_ip(request: Request) -> str:
    """Address of the real caller. Forwarding headers count only when a proxy sent them."""
    peer = str(request.client.host) if request.client and request.client.host else ""
    if _is_proxy_address(peer):
        cf_ip = _parse_ip(request.headers.get("cf-connecting-ip", ""))
        if cf_ip is not None:
            return str(cf_ip)
        hops = [ip for ip in (_parse_ip(h) for h in request.headers.get("x-forwarded-for", "").split(",")) if ip is not None]
        # Each proxy appends the peer it saw, so the last public hop is the one nobody could forge.
        for ip in reversed(hops):
            if not _is_proxy_address(str(ip)):
                return str(ip)
        if hops:
            return str(hops[0])
    return peer[:64] or "unknown"


def _networks(address: str) -> tuple[str, str | None]:
    """The home or office an address belongs to, and with IPv6 also the wider range one provider line may hold."""
    ip = _parse_ip(address)
    ip = getattr(ip, "ipv4_mapped", None) or ip
    if ip is None or ip.version == 4:
        return str(ip or address), None
    return tuple(str(ipaddress.ip_network((ip, bits), strict=False)) for bits in (64, 48))  # type: ignore[return-value]


def network_of(address: str) -> str:
    """Who is counted together: with IPv6 every device can use any address of its home network."""
    return _networks(address)[0]


def client_network(request: Request) -> str:
    return network_of(client_ip(request))


def limit_network(
    request: Request, action: str, *, limit: int, window_seconds: int, detail: str = "Too many requests. Please slow down."
) -> None:
    """Limit what one network may do. Whole schools and phone networks share one, so leave room for many people."""
    address = client_ip(request)
    if _is_proxy_address(address):
        limit *= 10  # maybe a proxy that does not say for whom it asks: then this is everybody
    network, wide = _networks(address)
    auth_rate_limiter.enforce(f"{action}:{network}", limit=limit, window_seconds=window_seconds, detail=detail)
    if wide is not None:
        auth_rate_limiter.enforce(f"{action}:{wide}", limit=4 * limit, window_seconds=window_seconds, detail=detail)


_HOME_NAMES = (".local", ".lan", ".home", ".home.arpa", ".internal", ".localdomain", ".fritz.box", ".ts.net")


def from_home_network(request: Request) -> bool:
    """Whether the caller sits in the server's own network: every address on the way is private, and so is the name used.

    The name counts as well, because not every proxy says for whom it asks.
    """
    headers = request.headers
    named = [headers.get(name, "") for name in ("cf-connecting-ip", "true-client-ip", "x-real-ip")]
    named += headers.get("x-forwarded-for", "").split(",")
    if "forwarded" in headers or any(hop.strip() and not _is_proxy_address(hop) for hop in named):
        return False
    peer = request.client.host if request.client else ""
    if _parse_ip(peer) is not None and not _is_proxy_address(peer):
        return False
    try:
        host = urlsplit(f"//{headers.get('host', '')}").hostname or ""
    except ValueError:
        return False
    if _parse_ip(host) is not None:
        return _is_proxy_address(host)
    return bool(host) and ("." not in host or host.endswith(_HOME_NAMES))


def is_https_request(request: Request) -> bool:
    mode = (os.getenv("V7_COOKIE_SECURE", "").strip() or settings.v7_cookie_secure.strip() or "auto").lower()
    if mode in {"1", "true", "yes", "always"}:
        return True
    if mode in {"0", "false", "no", "never"}:
        return False
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    if proto == "https":
        return True
    cf_visitor = request.headers.get("cf-visitor", "").lower()
    if '"https"' in cf_visitor:
        return True
    return request.url.scheme == "https"


def parse_device_label(user_agent: str) -> str:
    ua = user_agent or ""
    ua_l = ua.lower()
    if "iphone" in ua_l:
        os_name = "iPhone"
    elif "ipad" in ua_l:
        os_name = "iPad"
    elif "android" in ua_l:
        os_name = "Android"
    elif "mac os" in ua_l or "macintosh" in ua_l:
        os_name = "macOS"
    elif "windows" in ua_l:
        os_name = "Windows"
    elif "linux" in ua_l:
        os_name = "Linux"
    else:
        os_name = "Device"

    if "edg/" in ua_l:
        browser = "Edge"
    elif "firefox/" in ua_l:
        browser = "Firefox"
    elif "crios/" in ua_l or "chrome/" in ua_l:
        browser = "Chrome"
    elif "safari/" in ua_l:
        browser = "Safari"
    elif "curl/" in ua_l or "httpx" in ua_l or "python" in ua_l:
        browser = "API Client"
    else:
        browser = "Browser"
    return f"{os_name} · {browser}"


def set_auth_cookies(
    response: Response,
    request: Request,
    *,
    session_token: str,
    csrf_token: str,
    max_age_seconds: int,
) -> None:
    secure = is_https_request(request)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=session_token,
        max_age=max_age_seconds,
        httponly=True,
        secure=secure,
        samesite="lax",
        path="/",
    )
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=csrf_token,
        max_age=max_age_seconds,
        httponly=False,
        secure=secure,
        samesite="lax",
        path="/",
    )


def clear_auth_cookies(response: Response, request: Request) -> None:
    secure = is_https_request(request)
    for name, httponly in ((SESSION_COOKIE_NAME, True), (CSRF_COOKIE_NAME, False)):
        response.delete_cookie(
            key=name,
            path="/",
            httponly=httponly,
            secure=secure,
            samesite="lax",
        )


@dataclass(slots=True)
class NewSession:
    """A sign-in. It is saved in the same transaction as whatever made it possible."""

    id: str
    token: str
    csrf_token: str
    ip_address: str
    user_agent: str
    device_label: str
    created_at: str
    expires_at: str
    max_age_seconds: int

    @classmethod
    def of(cls, request: Request) -> NewSession:
        now, days = datetime.now(timezone.utc), max(1, min(365, int(settings.v7_session_ttl_days)))
        user_agent = request.headers.get("user-agent", "")[:256]
        return cls(
            id=uuid4().hex,
            token=generate_session_token(),
            csrf_token=generate_csrf_token(),
            ip_address=client_ip(request),
            user_agent=user_agent,
            device_label=parse_device_label(user_agent),
            created_at=now.isoformat(),
            expires_at=(now + timedelta(days=days)).isoformat(),
            max_age_seconds=days * 86400,
        )

    def save(self, books: OneConnection, user_id: str) -> None:
        books.execute(
            """
            INSERT INTO sessions (
                id, user_id, token_hash, csrf_token_hash,
                ip_address, user_agent, device_label,
                created_at, last_seen_at, expires_at, revoked_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
            """,
            (
                self.id,
                user_id,
                sha256_hex(self.token),
                sha256_hex(self.csrf_token),
                self.ip_address,
                self.user_agent,
                self.device_label,
                self.created_at,
                self.created_at,
                self.expires_at,
            ),
        )
        books.execute("UPDATE users SET last_login_at = ?, last_seen_at = ?, updated_at = ? WHERE id = ?", (self.created_at, self.created_at, self.created_at, user_id))

    def hand_over(self, request: Request, response: Response) -> dict[str, Any]:
        """Set the cookies. What it returns belongs into the answer."""
        set_auth_cookies(
            response, request, session_token=self.token, csrf_token=self.csrf_token, max_age_seconds=self.max_age_seconds
        )
        return {"session_id": self.id, "csrf_token": self.csrf_token, "expires_at": self.expires_at}


@dataclass(slots=True)
class AuthContext:
    user: dict[str, Any]
    session: dict[str, Any]

    @property
    def user_id(self) -> str:
        return str(self.user["id"])

    @property
    def role(self) -> str:
        return str(self.user["role"])

    @property
    def is_admin(self) -> bool:
        return self.role in {"owner", "admin"}

    @property
    def is_owner(self) -> bool:
        return self.role == "owner"

    @property
    def actor_label(self) -> str:
        return f"{self.user['username']} ({self.role})"


def sanitize_user(user: dict[str, Any]) -> dict[str, Any]:
    """Return a strictly public-safe user projection — NEVER exposes password_hash."""
    return {
        "id": str(user["id"]),
        "email": str(user["email"]),
        "username": str(user["username"]),
        "display_name": str(user.get("display_name") or ""),
        "role": str(user["role"]),
        "is_verified": bool(user.get("is_verified")),
        "is_suspended": bool(user.get("is_suspended")),
        "suspended_reason": str(user.get("suspended_reason") or ""),
        "timezone": str(user.get("timezone") or "UTC"),
        "max_profiles_override": user.get("max_profiles_override"),
        "max_push_devices_override": user.get("max_push_devices_override"),
        "max_nodes_override": user.get("max_nodes_override"),
        "created_at": str(user.get("created_at") or ""),
        "updated_at": str(user.get("updated_at") or ""),
        "last_login_at": user.get("last_login_at"),
    }


_SESSION_SQL = """
    SELECT
        s.id AS s_id, s.user_id AS s_user_id, s.csrf_token_hash AS s_csrf_token_hash,
        s.ip_address AS s_ip_address, s.user_agent AS s_user_agent, s.device_label AS s_device_label,
        s.created_at AS s_created_at, s.last_seen_at AS s_last_seen_at, s.expires_at AS s_expires_at,
        u.id, u.email, u.username, u.display_name, u.role,
        u.is_verified, u.is_suspended, u.suspended_reason, u.timezone,
        u.max_profiles_override, u.max_push_devices_override, u.max_nodes_override,
        u.created_at, u.updated_at, u.last_login_at
    FROM sessions s
    JOIN users u ON u.id = s.user_id
    WHERE s.token_hash = ? AND s.revoked_at IS NULL AND s.expires_at > ? AND u.is_suspended = 0
"""


async def _is_signed_in(token_hash: str) -> bool:
    return await v7_db.afetch_one(_SESSION_SQL, (token_hash, datetime.now(timezone.utc).isoformat())) is not None


members.look_up = _is_signed_in


async def get_optional_auth(request: Request) -> AuthContext | None:
    raw_token = request.cookies.get(SESSION_COOKIE_NAME, "").strip()
    if not raw_token:
        return None
    token_hash = sha256_hex(raw_token)
    now = datetime.now(timezone.utc)
    row = await v7_db.afetch_one(_SESSION_SQL, (token_hash, now.isoformat()))
    if row is None:
        members.forget(token_hash)
        return None
    members.remember(token_hash)
    if str(row["s_last_seen_at"]) < (now - timedelta(seconds=60)).isoformat():
        def seen(books: OneConnection) -> None:
            books.execute("UPDATE sessions SET last_seen_at = ? WHERE id = ?", (now.isoformat(), row["s_id"]))
            books.execute("UPDATE users SET last_seen_at = ? WHERE id = ?", (now.isoformat(), row["id"]))

        v7_db.write_soon(seen)
    return AuthContext(
        user={key: value for key, value in row.items() if not key.startswith("s_")},
        session={key[2:]: value for key, value in row.items() if key.startswith("s_")},
    )


async def require_auth(request: Request) -> AuthContext:
    ctx = await get_optional_auth(request)
    if ctx is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
        )
    return ctx


def verify_csrf_token(request: Request, ctx: AuthContext) -> None:
    """Enforce double-submit CSRF cookie + header bound to the active SQL session."""
    cookie_csrf = request.cookies.get(CSRF_COOKIE_NAME, "").strip()
    header_csrf = request.headers.get(CSRF_HEADER_NAME, "").strip()
    if not cookie_csrf or not header_csrf:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Missing CSRF token.",
        )
    if not hmac.compare_digest(cookie_csrf.encode(), header_csrf.encode()):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="CSRF token mismatch.",
        )
    expected_hash = str(ctx.session.get("csrf_token_hash") or "")
    if not expected_hash or not hmac.compare_digest(sha256_hex(header_csrf), expected_hash):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid CSRF token for session.",
        )


async def require_auth_csrf(request: Request) -> AuthContext:
    ctx = await require_auth(request)
    verify_csrf_token(request, ctx)
    if not ctx.is_admin and bool(await v7_db.aget_setting("read_only_lockdown", False)):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Platform is temporarily in read-only maintenance lockdown.",
        )
    return ctx


async def require_admin(request: Request) -> AuthContext:
    ctx = await require_auth(request)
    if not ctx.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required.",
        )
    return ctx


async def require_admin_csrf(request: Request) -> AuthContext:
    ctx = await require_admin(request)
    verify_csrf_token(request, ctx)
    return ctx


async def require_owner_csrf(request: Request) -> AuthContext:
    ctx = await require_admin_csrf(request)
    if not ctx.is_owner:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Owner privileges required.",
        )
    return ctx
