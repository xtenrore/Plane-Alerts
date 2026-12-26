"""Where the alert loop hands over the positions of flights for the recorded tracks.

The recorder behind it (``app.operational_volume_v561``) takes them into memory and writes them in a thread of its
own. So recording needs no queue, no workers and no time limit here, and no position is lost when many areas report
at once.
"""
from __future__ import annotations

import logging
from typing import Any

from app.intelligence import route_history as route_mod
from app.intelligence.route_intelligence_v46 import observe_v46

logger = logging.getLogger(__name__)

_BASE_OBSERVE = observe_v46
_INSTALLED = False


async def observe_queued(self: route_mod.RouteHistoryService, ac: Any, *, now: float | None = None) -> None:
    await _BASE_OBSERVE(self, ac, now=now)


def install_route_observe_guard_v44() -> None:
    global _INSTALLED
    if _INSTALLED:
        return
    route_mod.RouteHistoryService.observe = observe_queued
    _INSTALLED = True
    logger.info("Route history recording enabled")
