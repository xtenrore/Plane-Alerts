"""Who may create the first account, the one that runs the server.

A new server has no users, and whoever comes first would own it. That is fine for somebody in the same home network.
From anywhere else it takes the setup code, which only somebody with access to the server can read.
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import os
from pathlib import Path

from fastapi import HTTPException, Request, status

from app.v7.db import V7Database, v7_db
from app.v7.security import auth_rate_limiter, from_home_network, generate_invite_code, limit_network

logger = logging.getLogger(__name__)

_FILE = "setup-code.txt"


def _file(db: V7Database) -> Path:
    return db.path.parent / _FILE


def _setup_code(db: V7Database) -> str:
    """V7_SETUP_CODE when it is set, otherwise the code in a file next to the database, written when it is first needed."""
    configured = os.getenv("V7_SETUP_CODE", "").strip()
    if configured:
        return configured
    path = _file(db)
    try:
        written = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        written = ""
    if written:
        return written
    code = generate_invite_code()[0]
    path.unlink(missing_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
        file.write(code + "\n")
    logger.warning("Somebody outside the home network opened the setup. The code they need is in %s", path)
    return code


async def check_may_create_owner(request: Request, code: str, db: V7Database = v7_db) -> None:
    if from_home_network(request):
        return
    limit_network(request, "setup-code", limit=10, window_seconds=900)
    auth_rate_limiter.enforce("setup-code", limit=100, window_seconds=3600)
    expected = await asyncio.to_thread(_setup_code, db)
    if not hmac.compare_digest(code.strip().upper().encode(), expected.upper().encode()):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "setup_code_needed",
                "message": (
                    "The first account runs this server. Create it from the server's own home network, or enter the setup code: "
                    f"it is in the file {_FILE} in the server's data folder, or in V7_SETUP_CODE."
                ),
            },
        )


async def owner_exists(db: V7Database = v7_db) -> bool:
    """Somebody has to run the server; other accounts alone do not count."""
    return bool(await db.afetch_scalar("SELECT EXISTS (SELECT 1 FROM users WHERE role = 'owner')"))


async def setup_finished(db: V7Database = v7_db) -> None:
    await asyncio.to_thread(_file(db).unlink, missing_ok=True)
