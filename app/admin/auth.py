"""Authentication helpers for Plane Alerts delegated administration."""
from __future__ import annotations

import base64
import hashlib
import hmac
from typing import Any

from fastapi import HTTPException, Request, status
from starlette.datastructures import MutableHeaders
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from app.config import settings
from app.database import users_col
from app.v7.security import auth_rate_limiter, client_network

_TOKEN_PREFIX = "plane-admin-v1"


def make_delegated_admin_token(user_id: int) -> str:
    """Create a deterministic signed token for a delegated admin user."""
    secret = settings.admin_password.strip()
    if not secret:
        raise RuntimeError("ADMIN_PASSWORD must be configured before delegating admin access")
    payload = str(int(user_id))
    digest = hmac.new(
        secret.encode("utf-8"),
        f"{_TOKEN_PREFIX}:{payload}".encode("utf-8"),
        hashlib.sha256,
    ).digest()
    signature = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return f"{payload}.{signature}"


def verify_delegated_admin_token(token: str) -> int | None:
    """Validate token signature and return its user id when valid."""
    secret = settings.admin_password.strip()
    if not secret or not token or "." not in token:
        return None
    payload, supplied = token.split(".", 1)
    try:
        user_id = int(payload)
    except (TypeError, ValueError):
        return None
    expected = make_delegated_admin_token(user_id).split(".", 1)[1]
    if not hmac.compare_digest(expected.encode("utf-8"), supplied.encode("utf-8")):
        return None
    return user_id


async def delegated_admin_user(token: str) -> int | None:
    """Validate a signed token and confirm that access has not been revoked."""
    user_id = verify_delegated_admin_token(token)
    if user_id is None:
        return None
    doc = await users_col().find_one({"user_id": user_id}, {"is_admin": 1})
    if not doc or not bool(doc.get("is_admin")):
        return None
    return user_id


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Unauthorized",
        headers={"WWW-Authenticate": "Basic"},
    )


_GUESSES, _GUESSES_WINDOW_S = 10, 900


def password_is_right(supplied: str, request: Request | None) -> bool:
    """Compare with ADMIN_PASSWORD. After ten wrong ones a network waits, whatever it sends next."""
    configured = settings.admin_password.strip()
    if not configured:
        # Fail closed. Self-hosted deployments may expose the application port;
        # an empty password must never turn that into anonymous root access.
        return False
    key = f"admin_password:{client_network(request) if request is not None else 'unknown'}"
    auth_rate_limiter.enforce(key, limit=_GUESSES, window_seconds=_GUESSES_WINDOW_S, detail="Too many wrong passwords. Please wait.")
    right = hmac.compare_digest(supplied.encode("utf-8"), configured.encode("utf-8"))
    if right:
        auth_rate_limiter.give_back(key)
    return right


def basic_password(request: Request) -> str:
    """The password of a Basic sign-in, empty when there is none."""
    kind, _, value = request.headers.get("authorization", "").partition(" ")
    if kind.lower() != "basic":
        return ""
    try:
        return base64.b64decode(value).decode("utf-8").split(":", 1)[1]
    except (ValueError, IndexError):
        return ""


async def get_admin_actor(request: Request) -> dict[str, Any]:
    """Return root/delegated actor metadata for administration endpoints."""
    delegated_id = getattr(request.state, "delegated_admin_user_id", None)
    if delegated_id is not None:
        return {"root": False, "kind": "delegated", "user_id": int(delegated_id)}

    password = basic_password(request)
    if password and password_is_right(password, request):
        return {"root": True, "kind": "root", "user_id": None}

    raise _unauthorized()


def require_root(actor: dict[str, Any]) -> None:
    if not actor.get("root"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Root admin access required")


class DelegatedAdminMiddleware(BaseHTTPMiddleware):
    """Translate valid bearer admin links into the dashboard's existing Basic auth.

    Existing /admin endpoints remain unchanged. A delegated admin presents the
    signed bearer token from the administration link; after revocation the users
    collection check fails immediately.
    """

    async def dispatch(self, request: Request, call_next):  # type: ignore[override]
        if str(request.scope.get("path") or "").startswith("/admin"):  # not request.url: that is rebuilt from the Host header
            auth = request.headers.get("authorization", "")
            if auth.lower().startswith("bearer "):
                token = auth.split(" ", 1)[1].strip()
                try:
                    user_id = await delegated_admin_user(token)
                except Exception:
                    user_id = None
                if user_id is None:
                    return JSONResponse({"detail": "Unauthorized"}, status_code=401)

                request.state.delegated_admin_user_id = user_id
                basic_value = base64.b64encode(
                    f"delegated:{settings.admin_password}".encode("utf-8")
                ).decode("ascii")
                MutableHeaders(scope=request.scope)["authorization"] = f"Basic {basic_value}"

        return await call_next(request)
