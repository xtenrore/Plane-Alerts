"""Database work around alerts.

A message must never wait for a slow, locked or full database. Reads have threads of their own (see V7Database.aread),
so a busy website cannot hold them up. Writes are handed over here, saved in batches ahead of everything else, and tried
again until they are in.
"""
from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
import logging
import sqlite3
from typing import Any, TypeVar

from app.v7.db import OneConnection, V7Database

logger = logging.getLogger(__name__)
T = TypeVar("T")

_WAITING_MAX = 5000
_BATCH_MAX = 64
_PAUSES_S = (0.5, 1.0, 2.0, 5.0, 10.0, 20.0)
_PASSING_TROUBLE = ("locked", "busy", "full", "i/o", "readonly", "unable to open")


async def read(db: V7Database, query: Callable[[OneConnection], T]) -> T:
    return await db.aread(query, for_alert=True)


@dataclass(slots=True)
class _Entry:
    db: V7Database
    write: Callable[[OneConnection], Any]
    saved: asyncio.Event = field(default_factory=asyncio.Event)


def _is_passing(exc: Exception) -> bool:
    return isinstance(exc, (sqlite3.OperationalError, OSError)) and any(word in str(exc).lower() for word in _PASSING_TROUBLE)


def _save(books: OneConnection, batch: list[_Entry]) -> None:
    """Save a batch in one transaction. One bad entry does not hold up the others."""
    for entry in batch:
        books.execute("SAVEPOINT entry")
        try:
            entry.write(books)
        except Exception as exc:
            if _is_passing(exc):
                raise
            books.execute("ROLLBACK TO entry")
            logger.warning("alert_books_entry_refused", exc_info=True)
        books.execute("RELEASE entry")


class AlertBooks:
    def __init__(self) -> None:
        self._waiting: deque[_Entry] = deque()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
        self._closing = False
        self.dropped = 0

    def add(self, db: V7Database, write: Callable[[OneConnection], Any]) -> _Entry:
        """Hand over one write; it is saved within milliseconds, or as soon as the database answers again."""
        entry = _Entry(db, write)
        if len(self._waiting) >= _WAITING_MAX:
            self._waiting.popleft()
            self.dropped += 1
        self._waiting.append(entry)
        loop = asyncio.get_running_loop()
        if self._loop is not loop or self._task is None or self._task.done():
            self._loop, self._closing = loop, False
            self._task = loop.create_task(self._work(), name="alert-books")
        return entry

    async def wait(self, entry: _Entry, limit_s: float) -> bool:
        """Whether the write is in, after waiting at most `limit_s` for it."""
        try:
            async with asyncio.timeout(limit_s):
                await entry.saved.wait()
        except TimeoutError:
            return False
        return True

    async def flushed(self, limit_s: float) -> bool:
        """Whether everything handed over so far is in, after waiting at most `limit_s` for it."""
        return not self._waiting or await self.wait(self._waiting[-1], limit_s)

    def __len__(self) -> int:
        return len(self._waiting)

    async def close(self, limit_s: float = 5.0) -> None:
        self._closing = True
        if self._task is not None and self._loop is asyncio.get_running_loop() and not self._task.done():
            await asyncio.wait({self._task}, timeout=limit_s)
        if self._waiting:
            logger.error("alert_books_not_saved entries=%d", len(self._waiting))

    async def _work(self) -> None:
        tries = 0
        while self._waiting:
            db = self._waiting[0].db
            batch = []
            for entry in self._waiting:
                if entry.db is not db or len(batch) >= _BATCH_MAX:
                    break
                batch.append(entry)
            try:
                await db.awrite(lambda books: _save(books, batch), for_alert=True)
            except Exception as exc:
                if tries == 0:
                    logger.warning("alert_books_waiting entries=%d error=%s", len(self._waiting), exc)
                if self._closing:
                    return
                await asyncio.sleep(_PAUSES_S[min(tries, len(_PAUSES_S) - 1)])
                tries += 1
                continue
            tries = 0
            for entry in batch:
                if self._waiting and self._waiting[0] is entry:
                    self._waiting.popleft()
                entry.saved.set()


alert_books = AlertBooks()
