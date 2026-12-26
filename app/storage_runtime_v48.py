"""Plane Alerts v4.8 in-process storage resilience runtime.

The live aircraft loop consumes verified in-memory configuration and encounter
state. Database refresh and persistence happen on bounded background loops so a
slow or full disk cannot stretch the five-second alert path.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import logging
import time
from types import SimpleNamespace
from typing import Any

from app.storage_metrics_v48 import error_text, storage_metrics
from app.task_shutdown import stop_tasks

logger = logging.getLogger(__name__)

_CONFIG_REFRESH_S = 5.0
_FLUSH_IDLE_S = 0.25
_FLUSH_FAILURE_BACKOFF_S = 1.0
_FLUSH_FAILURE_BACKOFF_MAX_S = 8.0
_FLUSH_BATCH = 500
_SLOW_WRITE_S = 1.25
# A state without a message only helps to confirm a coming alert. Losing the last minute of it in a crash
# delays that alert by one or two rounds, so it is not worth writing it to the disk every few seconds.
_CANDIDATE_SAVE_S = 60.0
_CLOSE_SAVE_LIMIT_S = 5.0
_APPROACH_CACHE_MAX = 50_000
# The matcher ignores a state that nobody updated for 30 minutes (app/worker/monitor.py).
_STATE_KEEP_S = 3600.0
_PRUNE_INTERVAL_S = 60.0
_STATUS_PENDING_MAX = 32
_OPTIONAL_PENDING_MAX = 512


def _aware_datetime(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _is_newer(left: Any, right: Any) -> bool:
    """Return True when left is a strictly newer datetime than right."""
    ldt = _aware_datetime(left)
    rdt = _aware_datetime(right)
    return bool(ldt is not None and (rdt is None or ldt > rdt))


def _state_key(document: dict[str, Any]) -> tuple[int, str] | None:
    try:
        uid = int(document.get("user_id"))
    except (TypeError, ValueError):
        return None
    icao = str(document.get("aircraft_icao24") or "").strip()
    return (uid, icao) if icao else None


def _apply_mongo_style_update(document: dict[str, Any], update: dict[str, Any]) -> dict[str, Any]:
    out = dict(document)
    for key, value in (update.get("$set") or {}).items():
        out[str(key)] = value
    for key in (update.get("$unset") or {}):
        out.pop(str(key), None)
    for key, value in (update.get("$inc") or {}).items():
        out[str(key)] = (out.get(str(key), 0) or 0) + value
    return out


class StorageRuntimeV48:
    """Bounded last-known-good cache plus coalesced persistence queues."""

    def __init__(self) -> None:
        self._users: dict[int, dict[str, Any]] = {}
        self._config_loaded = False
        self._last_config_refresh_mono = 0.0
        self._config_refresh_took_s = 0.0
        self._config_invalidated = True

        # Ordered by the last update, the oldest first.
        self.on_saved: Callable[[int, str, dict[str, Any]], None] | None = None  # open pages want to know
        self._approach: OrderedDict[tuple[int, str], dict[str, Any]] = OrderedDict()
        self._approach_versions: dict[tuple[int, str], int] = {}
        self._user_aircraft: dict[int, set[str]] = {}
        self._next_prune_mono = 0.0
        # Changed since the last save, in the order in which they started waiting.
        self._dirty: OrderedDict[tuple[int, str], None] = OrderedDict()
        self._candidates: OrderedDict[tuple[int, str], float] = OrderedDict()

        self._status_pending: OrderedDict[str, tuple[int, dict[str, Any]]] = OrderedDict()
        self._status_versions: dict[str, int] = {}
        self._optional_pending: OrderedDict[tuple[str, str], tuple[float, dict[str, Any]]] = OrderedDict()

        self._refresh_task: asyncio.Task | None = None
        self._flush_task: asyncio.Task | None = None
        self._closed = False
        self._flush_failures = 0
        self._next_flush_attempt_mono = 0.0
        self._write_started_mono = 0.0

    @property
    def config_loaded(self) -> bool:
        return self._config_loaded

    @property
    def monitoring_safe(self) -> bool:
        """A cold process is not safe until at least one verified config load succeeds."""
        return self._config_loaded

    @staticmethod
    def _db() -> Any:
        from app.database import get_db

        return get_db()

    async def _load_active_users(self, db: Any) -> dict[int, dict[str, Any]]:
        """Load everybody to watch for: Telegram users from this database, web users from theirs."""
        def web_users() -> dict[int, dict[str, Any]]:
            from app.v7.live_bridge import load_active_v7_monitor_users

            return {int(user["user_id"]): self._same_record({"admin_control": {}, **user}) for user in load_active_v7_monitor_users()}

        out = await self._load_telegram_users(db)
        try:
            out.update(await asyncio.to_thread(web_users))
        except Exception:
            # Keep the web users that were being watched until the database answers again.
            logger.exception("storage_v48_web_users_unavailable action=preserve_lkg")
            for uid, previous in self._users.items():
                if uid < 0:
                    out.setdefault(uid, previous)
        return out

    async def _load_telegram_users(self, db: Any) -> dict[int, dict[str, Any]]:
        """Load only location and preferences that were saved together.

        A save that failed half way must not drop a user who was being watched: the last good pair stays. After
        a restart there is no such pair, then it is repaired from the active profile.
        """
        rows = {
            int(row["user_id"]): row
            async for row in db["users"].find(
                {"setup_complete": True}, {"user_id": 1, "admin_controls": 1, "active_profile_id": 1}
            )
        }
        if not rows:
            return {}
        locations = {int(row["user_id"]): row async for row in db["locations"].find({"user_id": {"$in": list(rows)}})}
        preferences = {int(row["user_id"]): row async for row in db["preferences"].find({"user_id": {"$in": list(rows)}})}
        out: dict[int, dict[str, Any]] = {}
        for uid, row in rows.items():
            controls = dict(row.get("admin_controls") or {})
            pair = (locations.get(uid), preferences.get(uid))
            if not self._coherent(*pair):
                previous = self._users.get(uid)
                if previous is not None:
                    logger.warning("storage_v48_config_generation_incomplete user=%s action=preserve_lkg", uid)
                    out[uid] = {**previous, "admin_control": controls}
                    continue
                pair = await self._repair_config(db, uid, str(row.get("active_profile_id") or ""))
                if pair is None:
                    continue
            out[uid] = self._same_record({"user_id": uid, "location": pair[0], "preferences": pair[1], "admin_control": controls})
        return out

    def _same_record(self, user: dict[str, Any]) -> dict[str, Any]:
        """The record that is already in use when nothing in it changed, so the round need not prepare it again."""
        known = self._users.get(int(user["user_id"]))
        return known if known == user else user

    @staticmethod
    def _coherent(location: dict[str, Any] | None, preferences: dict[str, Any] | None) -> bool:
        revision = (location or {}).get("config_revision")
        return bool(revision and revision == (preferences or {}).get("config_revision"))

    async def _repair_config(self, db: Any, uid: int, profile_id: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
        try:
            profile = await db["profiles"].find_one({"user_id": uid, "profile_id": profile_id}) if profile_id else None
            if not profile:
                logger.warning("storage_v48_config_generation_incomplete user=%s action=cold_skip profile=%s", uid, profile_id or "none")
                return None
            from app import alert_profiles

            await alert_profiles.materialize_profile(profile)
            pair = (await db["locations"].find_one({"user_id": uid}), await db["preferences"].find_one({"user_id": uid}))
        except Exception as exc:
            logger.warning("storage_v48_config_generation_repair_failed user=%s error=%s", uid, type(exc).__name__)
            return None
        if not self._coherent(*pair):
            logger.error("storage_v48_config_generation_repair_unverified user=%s", uid)
            return None
        logger.warning("storage_v48_config_generation_repaired user=%s profile=%s", uid, profile_id)
        return pair

    async def _load_restart_states(self, db: Any) -> list[dict[str, Any]]:
        """What the alert loop has to remember after a restart, the oldest first."""
        cursor = db["approach_states"].find(
            {"$or": [{"active": True}, {"expires_at": {"$gt": datetime.now(timezone.utc)}}]}
        )
        rows = [row async for row in cursor]

        def updated(row: dict[str, Any]) -> float:
            stamp = _aware_datetime(row.get("updated_at"))
            return stamp.timestamp() if stamp else 0.0

        if len(rows) > _APPROACH_CACHE_MAX:
            rows.sort(key=lambda row: (bool(row.get("active")), updated(row)), reverse=True)
            logger.error("storage_v48_restart_states_truncated stored=%d limit=%d", len(rows), _APPROACH_CACHE_MAX)
        return sorted(rows[:_APPROACH_CACHE_MAX], key=updated)

    async def warm(self, db: Any | None = None) -> None:
        """Load the minimum state needed for safe live monitoring and restart dedupe."""
        db = self._db() if db is None else db
        self._config_invalidated = False
        users, states = await asyncio.gather(self._load_active_users(db), self._load_restart_states(db))
        self._users = users
        self._config_loaded = True
        self._last_config_refresh_mono = time.monotonic()
        for document in states:
            self._cache_state(document, dirty=False)
        storage_metrics.set_state("healthy")
        logger.info(
            "storage_v48_warm users=%d encounter_states=%d",
            len(self._users),
            len(self._approach),
        )

    async def refresh_config_once(self, db: Any | None = None) -> bool:
        """Replace the user snapshot only after a complete successful read.

        A read that takes long is not given up: with many users that would mean nobody new is ever watched.
        """
        started = time.monotonic()
        self._config_invalidated = False  # a change from here on asks for the next refresh
        try:
            users = await self._load_active_users(self._db() if db is None else db)
        except Exception as exc:
            self._config_invalidated = True
            storage_metrics.set_state("degraded")
            logger.warning("storage_v48_config_refresh_failed error=%s", error_text(exc))
            return False

        self._users = users
        self._config_loaded = True
        self._last_config_refresh_mono = time.monotonic()
        self._config_refresh_took_s = self._last_config_refresh_mono - started
        storage_metrics.set_state("healthy")
        return True

    def _config_refresh_due(self) -> bool:
        """Reading everybody's settings may take a twentieth of the time, or a fifth right after a change."""
        idle = time.monotonic() - self._last_config_refresh_mono
        if self._config_invalidated:
            return idle >= 4.0 * self._config_refresh_took_s
        return idle >= max(_CONFIG_REFRESH_S, 20.0 * self._config_refresh_took_s)

    def invalidate_user_config(self, user_id: int | None = None) -> None:
        # We intentionally keep last-known-good data until the refresh succeeds.
        # This flag only accelerates the next DB refresh; it never deletes the
        # configuration that keeps an existing user monitorable during outage.
        self._config_invalidated = True

    def active_users(self) -> list[dict[str, Any]]:
        """The users to watch for. These are the cached records themselves: read only.

        A record stays the same object until something in it changes.
        """
        return list(self._users.values())

    def approach_states(self, user_id: int, icao24s: list[str] | set[str]) -> dict[str, dict[str, Any]]:
        uid = int(user_id)
        known = self._user_aircraft.get(uid)
        if not known:
            return {}
        return {icao: dict(self._approach[(uid, icao)]) for icao in known.intersection(icao24s)}

    def _cache_state(self, document: dict[str, Any], *, dirty: bool) -> tuple[int, str] | None:
        key = _state_key(document)
        if key is None:
            return None
        existing = self._approach.get(key)
        # A background refresh/recovery read must never replace newer live state.
        if existing is not None and _is_newer(existing.get("updated_at"), document.get("updated_at")):
            return key
        self._approach[key] = dict(document)
        self._approach.move_to_end(key)
        self._user_aircraft.setdefault(key[0], set()).add(key[1])
        if dirty:
            self._approach_versions[key] = self._approach_versions.get(key, 0) + 1
            # A state that is already waiting keeps its place, or one that changes every round is never saved.
            if document.get("active") or document.get("message_id") or (existing or {}).get("active"):
                self._candidates.pop(key, None)
                self._dirty.setdefault(key)
            elif key not in self._dirty:
                self._candidates.setdefault(key, time.monotonic() + _CANDIDATE_SAVE_S)
        if time.monotonic() >= self._next_prune_mono or len(self._approach) > _APPROACH_CACHE_MAX:
            self._prune_states()
        return key

    def _find_state_key_by_id(self, mongo_id: Any) -> tuple[int, str] | None:
        for key, row in self._approach.items():
            if row.get("_id") == mongo_id:
                return key
        return None

    def apply_approach_update(
        self,
        user_id: int,
        cycle_cache: dict[str, dict[str, Any]],
        query: dict[str, Any],
        update: dict[str, Any],
        *,
        upsert: bool = False,
    ) -> Any:
        """Apply lifecycle persistence to memory immediately and coalesce Mongo work."""
        icao = str(query.get("aircraft_icao24") or "").strip()
        key: tuple[int, str] | None = (int(user_id), icao) if icao else None
        if key is None and "_id" in query:
            key = self._find_state_key_by_id(query.get("_id"))
        if key is None:
            storage_metrics.record_drop(optional=False)
            logger.error("storage_v48_state_key_unresolved user=%s", user_id)
            return SimpleNamespace(matched_count=0, modified_count=0, upserted_id=None)

        existing = self._approach.get(key) or cycle_cache.get(key[1])
        # A late delivery result names the alert it belongs to; the state may already be about the next one.
        conditions = {name: value for name, value in query.items() if name not in {"_id", "user_id", "aircraft_icao24"}}
        matches = existing is not None and all(existing.get(name) == value for name, value in conditions.items())
        if not matches and not (upsert and existing is None):
            return SimpleNamespace(matched_count=0, modified_count=0, upserted_id=None)
        base = dict(existing or {"user_id": key[0], "aircraft_icao24": key[1]})
        document = _apply_mongo_style_update(base, update)
        document.setdefault("user_id", key[0])
        document.setdefault("aircraft_icao24", key[1])
        if _is_newer(base.get("updated_at"), document.get("updated_at")):
            document["updated_at"] = base["updated_at"]  # the clock was set back; this is still the latest state
        self._cache_state(document, dirty=True)
        cycle_cache[key[1]] = dict(document)
        return SimpleNamespace(
            matched_count=1 if existing is not None else 0,
            modified_count=1,
            upserted_id=None,
        )

    def _forget_state(self, key: tuple[int, str]) -> None:
        self._approach.pop(key, None)
        self._approach_versions.pop(key, None)
        self._dirty.pop(key, None)
        self._candidates.pop(key, None)
        aircraft = self._user_aircraft.get(key[0])
        if aircraft is not None:
            aircraft.discard(key[1])
            if not aircraft:
                del self._user_aircraft[key[0]]

    def _prune_states(self) -> None:
        """Forget states that nobody updated for an hour, alerts of aircraft that went out of reach included."""
        self._next_prune_mono = time.monotonic() + _PRUNE_INTERVAL_S
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=_STATE_KEEP_S)
        old: list[tuple[int, str]] = []
        for key, row in self._approach.items():
            updated = _aware_datetime(row.get("updated_at"))
            if updated is not None and updated > cutoff:
                break  # all others were updated later
            if key not in self._dirty:
                old.append(key)
        for key in old:
            self._forget_state(key)

        excess = len(self._approach) - _APPROACH_CACHE_MAX
        if excess <= 0:
            return
        # Too many at once: first those without an alert, the oldest first. A tenth more than needed, so that
        # this does not run again for every new aircraft.
        order = sorted(self._approach, key=lambda key: (bool(self._approach[key].get("active")), key in self._dirty))
        for key in order[: excess + _APPROACH_CACHE_MAX // 10]:
            if key in self._dirty:
                storage_metrics.record_drop(optional=False)
            self._forget_state(key)
        logger.error("storage_v48_state_pressure limit=%d forgotten=%d", _APPROACH_CACHE_MAX, excess + _APPROACH_CACHE_MAX // 10)

    def enqueue_status_update(self, document_id: str, values: dict[str, Any]) -> None:
        key = str(document_id)
        version = self._status_versions.get(key, 0) + 1
        self._status_versions[key] = version
        merged = dict(self._status_pending.get(key, (0, {}))[1])
        merged.update(values)
        self._status_pending[key] = (version, merged)
        self._status_pending.move_to_end(key)
        while len(self._status_pending) > _STATUS_PENDING_MAX:
            self._status_pending.popitem(last=False)
            storage_metrics.record_drop(optional=True)

    def enqueue_optional_document(
        self,
        collection: str,
        document: dict[str, Any],
        *,
        document_id: str,
    ) -> bool:
        """Queue one idempotent analytical record for later Mongo persistence."""
        key = (str(collection), str(document_id))
        payload = dict(document)
        payload["_id"] = str(document_id)
        payload.setdefault("storage_queued_at", datetime.now(timezone.utc))
        if key not in self._optional_pending and len(self._optional_pending) >= _OPTIONAL_PENDING_MAX:
            self._optional_pending.popitem(last=False)
            storage_metrics.record_drop(optional=True)
            logger.warning("storage_v48_optional_queue_full limit=%d", _OPTIONAL_PENDING_MAX)
        self._optional_pending[key] = (time.monotonic(), payload)
        self._optional_pending.move_to_end(key)
        return True

    async def _save_state(self, collection: Any, key: tuple[int, str], document: dict[str, Any]) -> dict[str, Any] | None:
        """Save one state in MongoDB. Returns the stored one when that is newer."""
        clean = {name: value for name, value in document.items() if name != "_id"}
        identity = {"user_id": key[0], "aircraft_icao24": key[1]}
        local_updated = _aware_datetime(clean.get("updated_at"))
        guarded = dict(identity)
        if local_updated is not None:
            guarded["$or"] = [
                {"updated_at": {"$lte": local_updated}},
                {"updated_at": {"$exists": False}},
            ]
        result = await collection.replace_one(guarded, clean, upsert=False)
        if int(getattr(result, "matched_count", 0) or 0) == 0:
            existing = await collection.find_one(identity)
            if existing is not None and _is_newer(existing.get("updated_at"), clean.get("updated_at")):
                return existing
            await collection.replace_one(identity, clean, upsert=existing is None)
        return None

    async def _save_states(self, db: Any) -> int:
        """Save every state that waits now, in the order in which they started waiting."""
        in_one_go = getattr(db, "is_plane_alerts_sqlite", False) is True
        size = _FLUSH_BATCH if in_one_go else 1
        waiting = list(self._dirty)
        saved = 0
        for start in range(0, len(waiting), size):
            batch = [(key, self._approach_versions.get(key, 0), dict(self._approach[key])) for key in waiting[start:start + size] if key in self._approach]
            try:
                if in_one_go:
                    results = await db["approach_states"].replace_newer(
                        [document for _, _, document in batch], key=("user_id", "aircraft_icao24"), clock="updated_at"
                    )
                else:
                    results = [await self._save_state(db["approach_states"], key, document) for key, _, document in batch]
            except Exception:
                for key, _, _ in batch:
                    if key in self._dirty:
                        self._dirty.move_to_end(key)  # the others get their turn before the next try
                raise
            for (key, version, document), stored in zip(batch, results):
                if self.on_saved is not None and not isinstance(stored, Exception):
                    self.on_saved(key[0], key[1], document)
                unchanged = self._approach_versions.get(key, 0) == version
                if isinstance(stored, Exception):
                    storage_metrics.record_drop(optional=False)
                    logger.error("storage_v48_state_not_storable user=%s icao=%s error=%s", key[0], key[1], stored)
                elif stored is not None:
                    logger.warning("storage_v48_newer_persisted_state_preserved user=%s icao=%s", key[0], key[1])
                    if unchanged:
                        self._cache_state(stored, dirty=False)
                if unchanged:
                    self._dirty.pop(key, None)
                elif key in self._dirty:
                    self._dirty.move_to_end(key)
                saved += 1
        return saved

    async def _persist_status(self, db: Any, key: str, version: int, values: dict[str, Any]) -> None:
        await db["system_status"].update_one({"_id": key}, {"$set": values}, upsert=True)
        current = self._status_pending.get(key)
        if current is not None and current[0] == version:
            self._status_pending.pop(key, None)

    async def _persist_optional(self, db: Any, key: tuple[str, str], queued_mono: float, document: dict[str, Any]) -> None:
        payload = dict(document)
        delay = max(0.0, time.monotonic() - queued_mono)
        payload["storage_persistence_state"] = "delayed" if delay >= 1.0 else "direct"
        payload["storage_deferred_seconds"] = round(delay, 3)
        await db[key[0]].replace_one({"_id": key[1]}, payload, upsert=True)
        current = self._optional_pending.get(key)
        if current is not None and current[1].get("_id") == document.get("_id"):
            self._optional_pending.pop(key, None)

    def _flush_failed(self, exc: Exception) -> None:
        self._flush_failures += 1
        delay = min(_FLUSH_FAILURE_BACKOFF_MAX_S, _FLUSH_FAILURE_BACKOFF_S * 2 ** min(self._flush_failures - 1, 5))
        self._next_flush_attempt_mono = time.monotonic() + delay
        storage_metrics.record_retry()
        storage_metrics.set_state("degraded")
        logger.warning("storage_v48_flush_failed error=%s retry_in_s=%.1f", error_text(exc), delay)

    async def flush_once(self, db: Any | None = None) -> int:
        """Save what is waiting, alerts before everything else; return how much was saved.

        A save that has started is waited for however long it takes. It would finish in its thread anyway, and
        counting it as failed only makes the queue start again with the same record.
        """
        now_mono = time.monotonic()
        while self._candidates and next(iter(self._candidates.values())) <= now_mono:
            self._dirty.setdefault(self._candidates.popitem(last=False)[0])
        if not self._dirty and not self._status_pending and not self._optional_pending:
            return 0
        if now_mono < self._next_flush_attempt_mono:
            return 0

        completed = 0
        self._write_started_mono = now_mono
        try:
            db = self._db() if db is None else db
            completed += await self._save_states(db)
            for key, (version, values) in list(self._status_pending.items())[:8]:
                await self._persist_status(db, key, version, dict(values))
                completed += 1

            for key, (queued_mono, document) in list(self._optional_pending.items())[:16]:
                await self._persist_optional(db, key, queued_mono, dict(document))
                completed += 1
        except Exception as exc:
            self._flush_failed(exc)
            return completed
        finally:
            self._write_started_mono = 0.0

        self._flush_failures = 0
        self._next_flush_attempt_mono = 0.0
        if completed:
            storage_metrics.set_state("healthy")
        return completed

    async def _refresh_loop(self) -> None:
        while True:
            try:
                failed = self._config_refresh_due() and not await self.refresh_config_once()
                await asyncio.sleep(3.0 if failed else 0.5)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("storage_v48_refresh_loop_failed")
                await asyncio.sleep(1.0)

    async def _flush_loop(self) -> None:
        while True:
            try:
                await self.flush_once()
                await asyncio.sleep(_FLUSH_IDLE_S)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("storage_v48_flush_loop_failed")
                await asyncio.sleep(_FLUSH_FAILURE_BACKOFF_S)

    def start(self) -> None:
        self._closed = False
        if self._refresh_task is None or self._refresh_task.done():
            self._refresh_task = asyncio.create_task(self._refresh_loop(), name="storage-v48-config-refresh")
        if self._flush_task is None or self._flush_task.done():
            self._flush_task = asyncio.create_task(self._flush_loop(), name="storage-v48-persistence")

    async def close(self) -> None:
        """Stop the loops, then save everything that still waits, within a few seconds."""
        self._closed = True
        await stop_tasks((self._refresh_task, self._flush_task))
        self._refresh_task = None
        self._flush_task = None
        for key in self._candidates:
            self._dirty.setdefault(key)
        self._candidates.clear()
        deadline = time.monotonic() + _CLOSE_SAVE_LIMIT_S
        while self._dirty and time.monotonic() < deadline:
            self._next_flush_attempt_mono = 0.0  # no point in waiting between attempts now
            await asyncio.wait({asyncio.create_task(self.flush_once())}, timeout=deadline - time.monotonic())
            if self._dirty:
                await asyncio.sleep(0.2)
        if self._dirty:
            logger.error("storage_v48_unsaved_at_shutdown states=%d", len(self._dirty))

    def snapshot(self) -> dict[str, Any]:
        config_age = (
            max(0.0, time.monotonic() - self._last_config_refresh_mono)
            if self._last_config_refresh_mono
            else None
        )
        retry_in = max(0.0, self._next_flush_attempt_mono - time.monotonic()) if self._next_flush_attempt_mono else 0.0
        running = time.monotonic() - self._write_started_mono if self._write_started_mono else 0.0
        return {
            "config_loaded": self._config_loaded,
            "monitoring_safe": self.monitoring_safe,
            "cached_users": len(self._users),
            "config_age_s": round(config_age, 1) if config_age is not None else None,
            "cached_encounters": len(self._approach),
            "critical_write_queue_depth": len(self._dirty),
            "unconfirmed_write_queue_depth": len(self._candidates),
            "status_write_queue_depth": len(self._status_pending),
            "optional_write_queue_depth": len(self._optional_pending),
            "flush_failures": self._flush_failures,
            "flush_retry_in_s": round(retry_in, 1),
            "write_running_s": round(running, 1),
            "write_slow": running >= _SLOW_WRITE_S,
        }


storage_runtime = StorageRuntimeV48()


def invalidate_user_config(user_id: int | None = None) -> None:
    storage_runtime.invalidate_user_config(user_id)
