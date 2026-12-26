"""Gives memory that is no longer used back to the computer.

The C library keeps what the program has freed, for later. After six hours with 100 users that was 600 MB of 1.8 GB,
which the other services on a small computer could have used.
"""
from __future__ import annotations

import asyncio
import ctypes
import logging
import sys

logger = logging.getLogger(__name__)

EVERY_S = 600.0


def give_back() -> bool:
    """Only the GNU library has this. Elsewhere nothing happens."""
    if not sys.platform.startswith("linux"):
        return False
    trim = getattr(ctypes.CDLL(None), "malloc_trim", None)
    if trim is None:
        return False
    trim.argtypes, trim.restype = [ctypes.c_size_t], ctypes.c_int
    return bool(trim(0))


async def give_back_now_and_then() -> None:
    while True:
        await asyncio.sleep(EVERY_S)
        try:
            await asyncio.to_thread(give_back)  # ctypes lets everything else run meanwhile
        except (OSError, RuntimeError) as exc:
            logger.warning("spare_memory_kept error=%s", type(exc).__name__)
