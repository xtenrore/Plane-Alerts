"""One read of the alert states per user and round, instead of one per aircraft."""
from __future__ import annotations

import contextvars
import logging
import time
from typing import Any

from app.worker import monitor

logger = logging.getLogger(__name__)

_INSTALLED = False

_ORIGINAL_GET_DB = monitor.get_db
_ORIGINAL_MATCH = monitor._match_user_aircraft

_APPROACH_STATE_CONTEXT: contextvars.ContextVar[tuple[int, dict[str, dict[str, Any]]] | None] = (
    contextvars.ContextVar("plane_alerts_v423_approach_state_cache", default=None)
)

class _ApproachStatesCollectionProxy:
    def __init__(self, collection: Any, user_id: int, cache: dict[str, dict[str, Any]]) -> None:
        self._collection = collection
        self._user_id = int(user_id)
        self._cache = cache

    async def find_one(self, query: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        """Serve the hot-path user/aircraft lookup from one prefetched batch."""
        if isinstance(query, dict):
            uid = query.get("user_id")
            icao = query.get("aircraft_icao24")
            if (
                uid is not None
                and int(uid) == self._user_id
                and icao
                and set(query).issubset({"user_id", "aircraft_icao24"})
            ):
                return self._cache.get(str(icao))
        return await self._collection.find_one(query, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._collection, name)


class _DbProxy:
    def __init__(self, db: Any, user_id: int, cache: dict[str, dict[str, Any]]) -> None:
        self._db = db
        self._user_id = user_id
        self._cache = cache

    def __getitem__(self, name: str) -> Any:
        collection = self._db[name]
        if name == "approach_states":
            return _ApproachStatesCollectionProxy(collection, self._user_id, self._cache)
        return collection

    def __getattr__(self, name: str) -> Any:
        return getattr(self._db, name)


def _cached_get_db() -> Any:
    db = _ORIGINAL_GET_DB()
    context = _APPROACH_STATE_CONTEXT.get()
    if context is None:
        return db
    user_id, cache = context
    return _DbProxy(db, user_id, cache)


async def _prefetch_approach_states(user_id: int, aircraft_list: list[Any]) -> dict[str, dict[str, Any]]:
    icao24s = sorted(
        {
            str(getattr(ac, "icao24", "") or "").strip()
            for ac in aircraft_list
            if str(getattr(ac, "icao24", "") or "").strip()
        }
    )
    if not icao24s:
        return {}

    collection = _ORIGINAL_GET_DB()["approach_states"]
    cache: dict[str, dict[str, Any]] = {}
    started = time.monotonic()
    cursor = collection.find(
        {
            "user_id": int(user_id),
            "aircraft_icao24": {"$in": icao24s},
        }
    )
    async for document in cursor:
        icao = str(document.get("aircraft_icao24") or "").strip()
        if icao:
            cache[icao] = document
    elapsed_ms = (time.monotonic() - started) * 1000.0
    if elapsed_ms >= 350.0:
        logger.warning(
            "approach_state_batch_slow user=%s aircraft=%d duration_ms=%.1f",
            user_id,
            len(icao24s),
            elapsed_ms,
        )
    return cache


async def _match_user_aircraft_batched(
    user: dict[str, Any],
    aircraft_list: list[Any],
    results_by_provider: dict[str, list[Any]],
) -> int:
    """Replace N sequential Mongo state reads with one query per user/cycle."""
    user_id = int(user["user_id"])
    from app.worker.timing import phase
    with phase("state_batch_read"):
        cache = await _prefetch_approach_states(user_id, aircraft_list)
    token = _APPROACH_STATE_CONTEXT.set((user_id, cache))
    try:
        return await _ORIGINAL_MATCH(user, aircraft_list, results_by_provider)
    finally:
        _APPROACH_STATE_CONTEXT.reset(token)


def install_cadence_guard_v423() -> None:
    global _INSTALLED
    if _INSTALLED:
        return

    monitor.get_db = _cached_get_db
    monitor._match_user_aircraft = _match_user_aircraft_batched
    _INSTALLED = True
