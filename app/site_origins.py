"""Which web pages may use this server with somebody's sign-in.

The website may live at an address of its own (``V7_SITE_ORIGINS``). Only the exact addresses in that list may send the
cookie along and read the answer. Everybody else may read what is public, without a cookie, as before.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable, MutableMapping
import re
from typing import Any

from starlette.middleware.cors import CORSMiddleware

from app.config import settings

Scope = MutableMapping[str, Any]
_ORIGIN = re.compile(r"https?://[a-z0-9.-]+(:\d{1,5})?")
_PREFLIGHT_LASTS_S = 7200
_READABLE = "Retry-After, X-RateLimit-Limit-Minute, X-RateLimit-Remaining-Minute, X-RateLimit-Limit-Day, X-RateLimit-Remaining-Day, X-RateLimit-Reset"


def site_origins() -> frozenset[str]:
    """Something that is not exactly an address, such as a star, is left out: it would open the accounts to every page."""
    wanted = (part.strip().rstrip("/").lower() for part in settings.v7_site_origins.split(","))
    return frozenset(part for part in wanted if _ORIGIN.fullmatch(part))


def origin_of(scope: Scope) -> str:
    return next((value.decode("latin-1") for name, value in scope.get("headers", ()) if name == b"origin"), "")


def is_our_site(scope: Scope) -> bool:
    return origin_of(scope).lower() in site_origins()


def open_to(scope: Scope) -> list[tuple[bytes, bytes]]:
    """The headers that let the asking page read an answer."""
    if is_our_site(scope):
        return [(b"access-control-allow-origin", origin_of(scope).encode("latin-1")), (b"access-control-allow-credentials", b"true"),
                (b"access-control-expose-headers", _READABLE.encode()), (b"vary", b"Origin")]
    return [(b"access-control-allow-origin", b"*"), (b"access-control-expose-headers", _READABLE.encode())]


class SiteOrigins:
    """For our own site with the cookie, for all others like the usual open rule without one."""

    def __init__(self, app: Callable[..., Awaitable[None]]) -> None:
        self._app = app
        self._others = CORSMiddleware(app, allow_origins=["*"], allow_credentials=False, allow_methods=["*"], allow_headers=["*"], expose_headers=_READABLE.split(", "))

    async def __call__(self, scope: Scope, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or not is_our_site(scope):
            await (self._others if scope["type"] == "http" else self._app)(scope, receive, send)
            return
        extra = open_to(scope)
        if scope["method"] == "OPTIONS" and any(name == b"access-control-request-method" for name, _ in scope["headers"]):
            extra += [(b"access-control-allow-methods", b"GET, POST, PATCH, PUT, DELETE"), (b"access-control-allow-headers", b"Accept, Content-Type, X-CSRF-Token, X-Captcha"),
                      (b"access-control-max-age", str(_PREFLIGHT_LASTS_S).encode()), (b"content-length", b"0")]
            await send({"type": "http.response.start", "status": 204, "headers": extra})
            await send({"type": "http.response.body", "body": b""})
            return

        async def with_headers(message: MutableMapping[str, Any]) -> None:
            if message["type"] == "http.response.start":
                kept = [(name, value) for name, value in message.get("headers", ()) if not name.lower().startswith(b"access-control-")]
                message = {**message, "headers": kept + extra}
            await send(message)

        await self._app(scope, receive, with_headers)


class Guarded:
    """Rules for browsers: no guessing of file types, no page of ours inside somebody else's page.

    Telegram shows its Next 60 page inside a frame, so that one may be framed by Telegram's own addresses.
    """

    _COMMON = ((b"x-content-type-options", b"nosniff"), (b"referrer-policy", b"strict-origin-when-cross-origin"))
    _RULES = "object-src 'none'; base-uri 'self'; frame-ancestors "

    def __init__(self, app: Callable[..., Awaitable[None]]) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        async def guarded(message: MutableMapping[str, Any]) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", ()))
                there = {name.lower() for name, _ in headers}
                extra = list(self._COMMON)
                if any(name.lower() == b"content-type" and value.startswith(b"text/html") for name, value in headers):
                    telegram = scope["path"].startswith("/next60")
                    extra.append((b"content-security-policy", (self._RULES + ("'self' https://web.telegram.org https://*.telegram.org" if telegram else "'none'")).encode()))
                    if not telegram:
                        extra.append((b"x-frame-options", b"DENY"))
                message = {**message, "headers": headers + [pair for pair in extra if pair[0] not in there]}
            await send(message)

        await self._app(scope, receive, guarded)


class NeverKept:
    """What belongs to one person must not stay in any cache on the way. Answers that say something else keep it."""

    def __init__(self, app: Callable[..., Awaitable[None]]) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or not scope["path"].startswith(("/api/v7/", "/admin/", "/api/next60")):
            await self._app(scope, receive, send)
            return

        async def closed(message: MutableMapping[str, Any]) -> None:
            if message["type"] == "http.response.start" and not any(name.lower() == b"cache-control" for name, _ in message.get("headers", ())):
                message = {**message, "headers": [*message.get("headers", ()), (b"cache-control", b"no-store")]}
            await send(message)

        await self._app(scope, receive, closed)
