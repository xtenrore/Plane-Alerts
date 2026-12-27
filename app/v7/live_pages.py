"""Tells open pages that something has changed at their place, so they look again at once and not only every half minute.

Nothing about flights goes over this line, only "look again". The answer comes from the usual address with all its rules.
A page is told at most every ten seconds, and only when the change is worth it: a flight appears or goes, its state
changes, or its time or distance moves noticeably.
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime
import logging
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from app.v7.live_bridge import v7_synthetic_user_id
from app.v7.security import AuthContext, get_optional_auth, require_auth

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/me", tags=["v7-live"])

PATH = "/api/v7/me/live"
QUIET_S = 10.0
BEAT_S = 25.0  # Cloudflare ends a connection that is silent for 100 seconds
STILL_HIM_S = 300.0
MOST_EACH, MOST = 5, 5000
_TIME_MOVED_S, _DISTANCE_MOVED_KM = 30.0, 0.5
_GONE = frozenset({"passed", "completed", "cancelled", "canceled", "departed", "receding_passed", "will not approach", "moving away", "turning away"})


def _cpa(state: dict[str, Any]) -> float | None:
    at, left = state.get("prediction_at"), state.get("time_to_cpa_s")
    return at.timestamp() + float(left) if isinstance(at, datetime) and isinstance(left, int | float) else None


class LivePages:
    def __init__(self) -> None:
        self._pages: dict[int, set[asyncio.Event]] = {}
        self._shown: dict[int, dict[str, tuple[Any, ...]]] = {}

    def __len__(self) -> int:
        return sum(map(len, self._pages.values()))

    def open(self, user_id: int) -> asyncio.Event | None:
        pages = self._pages.setdefault(user_id, set())
        if len(pages) >= MOST_EACH or len(self) >= MOST:
            if not pages:
                del self._pages[user_id]
            return None
        page = asyncio.Event()
        pages.add(page)
        return page

    def close(self, user_id: int, page: asyncio.Event) -> None:
        pages = self._pages.get(user_id, set())
        pages.discard(page)
        if not pages:
            self._pages.pop(user_id, None)
            self._shown.pop(user_id, None)

    def wake(self, user_id: int) -> None:
        for page in self._pages.get(user_id, ()):
            page.set()

    def note(self, user_id: int, icao24: str, state: dict[str, Any]) -> None:
        """Called for every saved state. For people without an open page this is one look into a dictionary."""
        if user_id not in self._pages:
            return
        shown = self._shown.setdefault(user_id, {})
        stage, doubt = str(state.get("stage") or "").lower(), str(state.get("candidate_state") or "").lower()
        if stage in _GONE or doubt in _GONE or not state.get("active"):
            if shown.pop(icao24, None) is not None:
                self.wake(user_id)
            return
        cpa, km, before = _cpa(state), state.get("projected_closest_km"), shown.get(icao24)
        if cpa is None or cpa < time.time():
            return
        if before is not None and before[0] == stage and abs(before[1] - cpa) < _TIME_MOVED_S and abs((before[2] or 0.0) - (km or 0.0)) < _DISTANCE_MOVED_KM:
            return
        shown[icao24] = stage, cpa, km
        self.wake(user_id)


live_pages = LivePages()


async def _lines(request: Request, user_id: int, page: asyncio.Event) -> AsyncIterator[bytes]:
    checked = time.monotonic()
    try:
        yield b"retry: 5000\n: open\n\n"
        while True:
            try:
                await asyncio.wait_for(page.wait(), BEAT_S)
            except asyncio.TimeoutError:
                yield b": still here\n\n"
            else:
                page.clear()
                yield b"event: look\ndata: 1\n\n"
                await asyncio.sleep(QUIET_S)
            if time.monotonic() - checked > STILL_HIM_S:
                if await get_optional_auth(request) is None:
                    yield b"event: over\ndata: 1\n\n"
                    return
                checked = time.monotonic()
    finally:
        live_pages.close(user_id, page)


@router.get("/live")
async def my_live_line(request: Request, ctx: AuthContext = Depends(require_auth)) -> StreamingResponse:
    user_id = v7_synthetic_user_id(ctx.user_id)
    page = live_pages.open(user_id)
    if page is None:
        raise HTTPException(status_code=429, detail="Too many open pages. This one asks every half minute instead.")
    return StreamingResponse(_lines(request, user_id, page), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
