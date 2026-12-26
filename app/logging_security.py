"""Production logging hardening for credentials and provider secrets."""
from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterable

from app.config import settings

_REDACTED = "[REDACTED]"


class SecretRedactionFilter(logging.Filter):
    """Remove configured secret values from log records, also from the traceback that goes with them."""

    def __init__(self, secrets: Iterable[str]) -> None:
        super().__init__()
        # The longest first: a short secret inside a long one would leave the rest of it readable.
        self._secrets = tuple(sorted({s.strip() for s in secrets if isinstance(s, str) and len(s.strip()) >= 6}, key=len, reverse=True))

    def _clean(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, _REDACTED)
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        if not self._secrets:
            return True
        try:
            record.msg, record.args = self._clean(record.getMessage()), ()
            if record.exc_info:
                # A formatter uses exc_text when it is there, and adds the original traceback only without it.
                record.exc_text = self._clean(record.exc_text or _FORMATTER.formatException(record.exc_info))
            if record.stack_info:
                record.stack_info = self._clean(record.stack_info)
        except Exception:
            # Logging must never make the application fail.
            pass
        return True


_FORMATTER = logging.Formatter()
_SECRET_NAMES = ("TOKEN", "SECRET", "PASS", "KEY", "AUTH", "CREDENTIAL", "MONGO_URI", "OPENSKY")
_NOT_SECRET = {"true", "false", "none", "default"}


def configured_secrets() -> set[str]:
    """Every value that is named like a secret, in the settings and in the environment, however many keys there are."""
    named = {**os.environ, **{name.upper(): value for name, value in settings.model_dump().items()}}
    found: set[str] = set()
    for name, value in named.items():
        if not isinstance(value, str) or not any(word in name.upper() for word in _SECRET_NAMES):
            continue
        # Some settings hold a list of keys, others an address or a pair with the secret inside.
        for part in (value, *re.split(r"[\s,;]+", value), *re.findall(r"[\w.~-]{20,}", value)):
            part = part.strip()
            # Paths to key files, numbers and switches are no secrets, and without them the log could not be read.
            if len(part) >= 8 and part.lower() not in _NOT_SECRET and not part.startswith(("/", "./", "~")) and not part.isdigit():
                found.add(part)
    return found


def configure_secure_logging() -> None:
    """Configure application logging without provider credentials in output."""
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
    )

    # httpx logs full request URLs at INFO. Telegram embeds the bot token in its
    # API URL, so production request tracing must never run at INFO.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    redactor = SecretRedactionFilter(configured_secrets())
    for handler in logging.getLogger().handlers:
        handler.addFilter(redactor)
