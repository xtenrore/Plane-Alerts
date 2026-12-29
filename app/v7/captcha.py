"""Cloudflare Turnstile before sign-in, sign-up and "forgot password". Google reCAPTCHA stands in where it does not work.

It is off unless both keys are set, so servers that people run themselves work without it. When Cloudflare itself does not
answer, people still get in: the limits for wrong passwords and codes hold back guessing with or without it.
"""
from __future__ import annotations

import logging

from fastapi import HTTPException, Request
import httpx

from app.aircraft.providers import get_http_client
from app.config import settings
from app.v7.security import client_ip

logger = logging.getLogger(__name__)

VERIFY = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
VERIFY_SECOND = "https://www.google.com/recaptcha/api/siteverify"
SECOND = "recaptcha:"  # what a proof of the second check starts with


def site_key() -> str | None:
    return settings.turnstile_site_key.strip() or None if settings.turnstile_secret_key.strip() else None


def second_site_key() -> str | None:
    """Only next to the first check, never alone."""
    if site_key() is None or not settings.recaptcha_secret_key.strip():
        return None
    return settings.recaptcha_site_key.strip() or None


def _again(why: str) -> HTTPException:
    return HTTPException(status_code=403, detail={"code": "captcha", "message": why})


async def captcha(request: Request) -> None:
    """A dependency for the addresses it protects."""
    if site_key() is None:
        return
    token = request.headers.get("x-captcha", "").strip()
    url, secret = VERIFY, settings.turnstile_secret_key
    if token.startswith(SECOND) and second_site_key() is not None:
        token, url, secret = token[len(SECOND):], VERIFY_SECOND, settings.recaptcha_secret_key
    if not token or len(token) > 4096:
        raise _again("The check that you are a person has not finished. Wait a moment and try again.")
    try:
        answer = await (await get_http_client()).post(
            url, data={"secret": secret.strip(), "response": token, "remoteip": client_ip(request)}, timeout=httpx.Timeout(5.0)
        )
        answer.raise_for_status()
        said = answer.json()
        passed, errors = bool(said["success"]), {str(code) for code in said.get("error-codes") or []}
    except Exception as exc:
        logger.warning("captcha_not_checked error=%s", type(exc).__name__)
        return
    if passed:
        return
    if errors & {"missing-input-secret", "invalid-input-secret", "internal-error"}:
        # Our own setting is wrong or Cloudflare has trouble. That must not lock everybody out, the owner included.
        logger.error("captcha_misconfigured codes=%s", ",".join(sorted(errors)))
        return
    raise _again("The check that you are a person has run out. It is done again now, then try once more." if "timeout-or-duplicate" in errors else "The check that you are a person did not pass. Reload the page and try again.")
