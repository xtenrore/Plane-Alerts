"""SQLite-backed async document store for Plane Alerts community self-hosting.

The live Plane Alerts code historically uses a small Mongo-style async API. This
module implements the subset required by Plane Alerts on top of one durable
SQLite file so the rest of the application can keep its deterministic runtime
and restart-safety semantics without pretending SQLite is a Mongo URI.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from itertools import takewhile
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import time
from types import SimpleNamespace
from typing import Any, AsyncIterator, Iterable
from uuid import uuid4

from app.storage_metrics_v48 import storage_metrics

try:
    from bson import ObjectId
except Exception:  # pragma: no cover - pymongo is a normal Plane Alerts dependency
    ObjectId = None  # type: ignore[assignment]


logger = logging.getLogger(__name__)

_MISSING = object()
_TYPE_KEY = "$plane_alerts_type"
_PURGE_INTERVAL_S = 60.0
_MAX_KEYS_PER_READ = 500


def default_sqlite_path() -> Path:
    """Return a persistent fallback path outside the replaceable source tree."""
    explicit_dir = os.getenv("PLANE_ALERTS_DATA_DIR", "").strip()
    if explicit_dir:
        return Path(explicit_dir).expanduser() / "planealerts.db"
    if os.name == "nt":
        root = (
            os.getenv("PROGRAMDATA", "").strip()
            or os.getenv("LOCALAPPDATA", "").strip()
            or str(Path.home())
        )
        return Path(root) / "PlaneAlerts" / "data" / "planealerts.db"
    xdg = os.getenv("XDG_DATA_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / "plane-alerts" / "planealerts.db"
    return Path.home() / ".local" / "share" / "plane-alerts" / "planealerts.db"


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _encode(value: Any) -> Any:
    if isinstance(value, datetime):
        # Always UTC, so that the stored text sorts by time (see _purge_expired_sync).
        return {_TYPE_KEY: "datetime", "value": _aware(value).astimezone(timezone.utc).isoformat()}
    if isinstance(value, float) and not math.isfinite(value):
        return None  # not a number: JSON has no word for it, and SQLite could not index the document
    if ObjectId is not None and isinstance(value, ObjectId):
        return {_TYPE_KEY: "objectid", "value": str(value)}
    if isinstance(value, bytes):
        return {_TYPE_KEY: "bytes", "value": value.hex()}
    if isinstance(value, tuple):
        return {_TYPE_KEY: "tuple", "value": [_encode(v) for v in value]}
    if isinstance(value, list):
        return [_encode(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _encode(v) for k, v in value.items()}
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return {_TYPE_KEY: "string", "value": str(value)}


def _decode(value: Any) -> Any:
    if isinstance(value, list):
        return [_decode(v) for v in value]
    if not isinstance(value, dict):
        return value
    if set(value) == {_TYPE_KEY, "value"}:
        kind = value.get(_TYPE_KEY)
        raw = value.get("value")
        if kind == "datetime":
            parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            return _aware(parsed)
        if kind == "objectid" and ObjectId is not None:
            try:
                return ObjectId(str(raw))
            except Exception:
                return str(raw)
        if kind == "bytes":
            try:
                return bytes.fromhex(str(raw))
            except ValueError:
                return b""
        if kind == "tuple":
            return tuple(_decode(v) for v in (raw or []))
        if kind == "string":
            return str(raw)
    return {str(k): _decode(v) for k, v in value.items()}


def _dumps(document: dict[str, Any]) -> str:
    return json.dumps(_encode(document), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _loads(payload: str) -> dict[str, Any]:
    decoded = _decode(json.loads(payload))
    return decoded if isinstance(decoded, dict) else {}


def _quoted(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _column(field: str, *parts: str) -> str:
    """SQL for one field of a stored document. An index only serves queries that use the very same text."""
    path = "$" + "".join(f'."{part}"' for part in (*field.split("."), *parts))
    return f"json_extract(payload,{_quoted(path)})"


def _get(document: Any, path: str) -> Any:
    current = document
    for part in str(path).split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
        else:
            return _MISSING
    return current


def _set(document: dict[str, Any], path: str, value: Any) -> None:
    parts = str(path).split(".")
    current = document
    for part in parts[:-1]:
        nxt = current.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            current[part] = nxt
        current = nxt
    current[parts[-1]] = deepcopy(value)


def _unset(document: dict[str, Any], path: str) -> None:
    parts = str(path).split(".")
    current: Any = document
    for part in parts[:-1]:
        if not isinstance(current, dict) or part not in current:
            return
        current = current[part]
    if isinstance(current, dict):
        current.pop(parts[-1], None)


def _cmp(left: Any, right: Any, op: str) -> bool:
    if left is _MISSING:
        return op == "$ne"
    try:
        if op == "$eq":
            return left == right
        if op == "$ne":
            return left != right
        if op == "$gt":
            return left > right
        if op == "$gte":
            return left >= right
        if op == "$lt":
            return left < right
        if op == "$lte":
            return left <= right
    except TypeError:
        return False
    return False


def _value_matches(value: Any, condition: Any) -> bool:
    if isinstance(condition, dict) and any(str(k).startswith("$") for k in condition):
        for op, wanted in condition.items():
            if op == "$exists":
                if (value is not _MISSING) != bool(wanted):
                    return False
            elif op == "$in":
                options = list(wanted or [])
                if isinstance(value, list):
                    if not any(item in options for item in value):
                        return False
                elif value not in options:
                    return False
            elif op == "$nin":
                options = list(wanted or [])
                if isinstance(value, list):
                    if any(item in options for item in value):
                        return False
                elif value in options:
                    return False
            elif op in {"$eq", "$ne", "$gt", "$gte", "$lt", "$lte"}:
                if not _cmp(value, wanted, op):
                    return False
            elif op == "$not":
                if _value_matches(value, wanted):
                    return False
            elif op == "$regex":
                if value is _MISSING or value is None:
                    return False
                opts = str(condition.get("$options") or "")
                flags = re.IGNORECASE if "i" in opts else 0
                if not re.search(str(wanted), str(value), flags):
                    return False
            elif op == "$options":
                continue
            else:
                raise NotImplementedError(f"SQLite backend does not support query operator {op}")
        return True
    if value is _MISSING:
        return condition is None
    if isinstance(value, list) and not isinstance(condition, list):
        return condition in value
    return value == condition


def _matches(document: dict[str, Any], query: dict[str, Any] | None) -> bool:
    query = query or {}
    for key, condition in query.items():
        if key == "$or":
            if not any(_matches(document, branch) for branch in (condition or [])):
                return False
            continue
        if key == "$and":
            if not all(_matches(document, branch) for branch in (condition or [])):
                return False
            continue
        if key == "$nor":
            if any(_matches(document, branch) for branch in (condition or [])):
                return False
            continue
        if str(key).startswith("$"):
            raise NotImplementedError(f"SQLite backend does not support query operator {key}")
        if not _value_matches(_get(document, str(key)), condition):
            return False
    return True


def _project(document: dict[str, Any], projection: dict[str, Any] | None) -> dict[str, Any]:
    if not projection:
        return deepcopy(document)
    included = [str(k) for k, v in projection.items() if bool(v) and k != "_id"]
    excluded = [str(k) for k, v in projection.items() if not bool(v)]
    if included:
        out: dict[str, Any] = {}
        if projection.get("_id", 1) and "_id" in document:
            out["_id"] = deepcopy(document["_id"])
        for path in included:
            value = _get(document, path)
            if value is not _MISSING:
                _set(out, path, value)
        return out
    out = deepcopy(document)
    for path in excluded:
        _unset(out, path)
    return out


def _normalise_sort(spec: Any, direction: int | None = None) -> list[tuple[str, int]]:
    if isinstance(spec, str):
        return [(spec, int(direction or 1))]
    if isinstance(spec, tuple) and len(spec) == 2 and isinstance(spec[0], str):
        return [(str(spec[0]), int(spec[1]))]
    if isinstance(spec, Iterable):
        result: list[tuple[str, int]] = []
        for item in spec:
            if isinstance(item, (tuple, list)) and len(item) >= 2:
                result.append((str(item[0]), int(item[1])))
        return result
    return []


def _sort_value(value: Any) -> tuple[int, Any]:
    if value is _MISSING or value is None:
        return (0, "")
    if isinstance(value, datetime):
        return (1, _aware(value).timestamp())
    if isinstance(value, (int, float, str)):
        return (1, value)
    return (1, str(value))


def _apply_update(document: dict[str, Any], update: dict[str, Any], *, inserting: bool) -> dict[str, Any]:
    if not any(str(k).startswith("$") for k in update):
        replacement = deepcopy(update)
        if "_id" not in replacement and "_id" in document:
            replacement["_id"] = document["_id"]
        return replacement
    out = deepcopy(document)
    for path, value in (update.get("$set") or {}).items():
        _set(out, str(path), value)
    if inserting:
        for path, value in (update.get("$setOnInsert") or {}).items():
            _set(out, str(path), value)
    for path in (update.get("$unset") or {}):
        _unset(out, str(path))
    for path, delta in (update.get("$inc") or {}).items():
        current = _get(out, str(path))
        current = 0 if current is _MISSING or current is None else current
        _set(out, str(path), current + delta)
    for path, value in (update.get("$max") or {}).items():
        current = _get(out, str(path))
        if current is _MISSING or current < value:
            _set(out, str(path), value)
    for path, value in (update.get("$min") or {}).items():
        current = _get(out, str(path))
        if current is _MISSING or current > value:
            _set(out, str(path), value)
    for path, value in (update.get("$push") or {}).items():
        current = _get(out, str(path))
        values = [] if current is _MISSING or not isinstance(current, list) else list(current)
        if isinstance(value, dict) and "$each" in value:
            values.extend(deepcopy(list(value.get("$each") or [])))
            if "$slice" in value:
                slice_n = int(value["$slice"])
                values = values[:slice_n] if slice_n >= 0 else values[slice_n:]
        else:
            values.append(deepcopy(value))
        _set(out, str(path), values)
    for path, value in (update.get("$addToSet") or {}).items():
        current = _get(out, str(path))
        values = [] if current is _MISSING or not isinstance(current, list) else list(current)
        candidates = list(value.get("$each") or []) if isinstance(value, dict) and "$each" in value else [value]
        for candidate in candidates:
            if candidate not in values:
                values.append(deepcopy(candidate))
        _set(out, str(path), values)
    for path, wanted in (update.get("$pull") or {}).items():
        current = _get(out, str(path))
        if isinstance(current, list):
            _set(out, str(path), [item for item in current if not _value_matches(item, wanted)])
    for path, enabled in (update.get("$currentDate") or {}).items():
        if enabled:
            _set(out, str(path), datetime.now(timezone.utc))
    supported = {
        "$set", "$setOnInsert", "$unset", "$inc", "$max", "$min",
        "$push", "$addToSet", "$pull", "$currentDate",
    }
    unknown = {str(k) for k in update if str(k).startswith("$")} - supported
    if unknown:
        raise NotImplementedError(
            "SQLite backend does not support update operator(s): " + ", ".join(sorted(unknown))
        )
    return out


class SQLiteCursor:
    def __init__(self, collection: "SQLiteCollection", query: dict[str, Any] | None, projection: dict[str, Any] | None) -> None:
        self._collection = collection
        self._query = deepcopy(query or {})
        self._projection = deepcopy(projection) if projection else None
        self._sort: list[tuple[str, int]] = []
        self._limit = 0
        self._skip = 0

    def sort(self, spec: Any, direction: int | None = None) -> "SQLiteCursor":
        self._sort = _normalise_sort(spec, direction)
        return self

    def limit(self, value: int) -> "SQLiteCursor":
        self._limit = max(0, int(value))
        return self

    def skip(self, value: int) -> "SQLiteCursor":
        self._skip = max(0, int(value))
        return self

    async def _rows(self) -> list[dict[str, Any]]:
        database, name = self._collection._database, self._collection.name
        if not self._query and len(self._sort) == 1 and self._limit:
            docs = await database._first_documents(name, *self._sort[0], self._skip + self._limit)
        else:
            docs = await database._find_documents(name, self._query)
        for field, direction in reversed(self._sort):
            docs.sort(key=lambda item, f=field: _sort_value(_get(item, f)), reverse=int(direction) < 0)
        if self._skip:
            docs = docs[self._skip:]
        if self._limit:
            docs = docs[:self._limit]
        return [_project(doc, self._projection) for doc in docs]

    def __aiter__(self) -> AsyncIterator[dict[str, Any]]:
        async def generate() -> AsyncIterator[dict[str, Any]]:
            for row in await self._rows():
                yield row
        return generate()

    async def to_list(self, length: int | None = None) -> list[dict[str, Any]]:
        rows = await self._rows()
        return rows if length is None else rows[: max(0, int(length))]


class SQLiteCollection:
    def __init__(self, database: "SQLiteDatabase", name: str) -> None:
        self._database = database
        self.name = str(name)

    def find(self, query: dict[str, Any] | None = None, projection: dict[str, Any] | None = None) -> SQLiteCursor:
        return SQLiteCursor(self, query, projection)

    async def find_one(self, query: dict[str, Any] | None = None, projection: dict[str, Any] | None = None, *, sort: Any = None) -> dict[str, Any] | None:
        cursor = self.find(query, projection)
        if sort:
            cursor.sort(sort)
        cursor.limit(1)
        rows = await cursor.to_list(1)
        return rows[0] if rows else None

    async def insert_one(self, document: dict[str, Any]) -> Any:
        doc = deepcopy(document)
        doc.setdefault("_id", uuid4().hex)
        await self._database._insert_document(self.name, doc)
        return SimpleNamespace(inserted_id=doc["_id"], acknowledged=True)

    async def insert_many(self, documents: Iterable[dict[str, Any]], ordered: bool = True) -> Any:
        ids = []
        for document in documents:
            result = await self.insert_one(document)
            ids.append(result.inserted_id)
        return SimpleNamespace(inserted_ids=ids, acknowledged=True)

    async def update_one(self, query: dict[str, Any], update: dict[str, Any], *, upsert: bool = False) -> Any:
        return await self._database._update_documents(self.name, query, update, multi=False, upsert=upsert)

    async def update_many(self, query: dict[str, Any], update: dict[str, Any], *, upsert: bool = False) -> Any:
        return await self._database._update_documents(self.name, query, update, multi=True, upsert=upsert)

    async def replace_one(self, query: dict[str, Any], replacement: dict[str, Any], *, upsert: bool = False) -> Any:
        return await self._database._replace_one(self.name, query, replacement, upsert=upsert)

    async def replace_newer(self, documents: Iterable[dict[str, Any]], *, key: tuple[str, ...], clock: str) -> list[Any]:
        """Insert or replace many documents in one transaction, found by their unique fields.

        Returns one entry per document: None when it is saved, the stored document when that one has a later
        ``clock``, or the exception when this document cannot be stored.
        """
        return await self._database._replace_newer(self.name, list(documents), key, clock)

    async def delete_one(self, query: dict[str, Any]) -> Any:
        return await self._database._delete_documents(self.name, query, multi=False)

    async def delete_many(self, query: dict[str, Any]) -> Any:
        return await self._database._delete_documents(self.name, query, multi=True)

    async def count_documents(self, query: dict[str, Any], limit: int | None = None, **_kwargs: Any) -> int:
        count = len(await self._database._find_documents(self.name, query)) if query else await self.estimated_document_count()
        if limit is not None and limit >= 0:
            return min(count, int(limit))
        return count

    async def estimated_document_count(self) -> int:
        return await self._database._count_living(self.name)

    async def distinct(self, key: str, query: dict[str, Any] | None = None) -> list[Any]:
        values: list[Any] = []
        for document in await self._database._find_documents(self.name, query or {}):
            value = _get(document, key)
            if value is _MISSING:
                continue
            candidates = value if isinstance(value, list) else [value]
            for candidate in candidates:
                if candidate not in values:
                    values.append(candidate)
        return values

    async def create_index(self, keys: Any, *, unique: bool = False, expireAfterSeconds: int | float | None = None, name: str | None = None, **_: Any) -> str:
        fields = _normalise_sort(keys)
        if not fields and isinstance(keys, str):
            fields = [(keys, 1)]
        index_name = name or "_".join(f"{field}_{direction}" for field, direction in fields)
        await self._database._create_index(self.name, index_name, fields, unique=bool(unique), expire_after=expireAfterSeconds)
        return index_name

    async def drop(self) -> None:
        await self._database._drop_collection(self.name)


class SQLiteDatabase:
    """Small async Mongo-shaped database facade backed by SQLite.

    Documents are found through real SQLite indexes on their fields, so the cost of a lookup or a save does not
    grow with the number of documents. Writes run one after another on their own thread, reads on another one:
    a slow save, a full disk or a lock held by another program does not stop anybody from reading.
    """

    is_plane_alerts_sqlite = True

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._connection = self._connect()
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute("""
            CREATE TABLE IF NOT EXISTS plane_documents (
                collection TEXT NOT NULL,
                doc_key TEXT NOT NULL,
                payload TEXT NOT NULL,
                PRIMARY KEY (collection, doc_key)
            )
        """)
        self._connection.execute("""
            CREATE TABLE IF NOT EXISTS plane_indexes (
                collection TEXT NOT NULL,
                name TEXT NOT NULL,
                fields_json TEXT NOT NULL,
                unique_flag INTEGER NOT NULL DEFAULT 0,
                expire_after REAL,
                PRIMARY KEY (collection, name)
            )
        """)
        self._reading = self._connect()
        self._reading.execute("PRAGMA query_only=ON")
        self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"{self.path.stem}-write")
        self._reader = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"{self.path.stem}-read")
        self._closed = False
        self._collections: dict[str, SQLiteCollection] = {}
        self._lookups: dict[str, list[tuple[str, list[str]]]] = {}
        self._expiry: dict[str, list[tuple[str, float, str]]] = {}
        self._next_purge = 0.0
        self._learn_indexes_sync()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=5.0, isolation_level=None, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    def __getitem__(self, name: str) -> SQLiteCollection:
        key = str(name)
        if key not in self._collections:
            self._collections[key] = SQLiteCollection(self, key)
        return self._collections[key]

    async def command(self, command: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
        name = str(command if isinstance(command, str) else next(iter(command or {}), ""))
        if name == "ping":
            await self._read(lambda: self._reading.execute("SELECT 1").fetchone())
            return {"ok": 1.0}
        raise NotImplementedError(f"SQLite backend does not support database command {name!r}")

    async def list_collection_names(self) -> list[str]:
        def op() -> list[str]:
            rows = self._reading.execute("SELECT DISTINCT collection FROM plane_documents ORDER BY collection").fetchall()
            return [str(row[0]) for row in rows]
        return await self._read(op)

    async def integrity_check(self) -> tuple[bool, str]:
        def op() -> tuple[bool, str]:
            row = self._reading.execute("PRAGMA integrity_check").fetchone()
            detail = str(row[0] if row else "unknown")
            return detail.lower() == "ok", detail
        return await self._read(op)

    async def backup_to(self, target: str | os.PathLike[str]) -> Path:
        destination = Path(target).expanduser().resolve()
        destination.parent.mkdir(parents=True, exist_ok=True)
        def op() -> None:
            backup = sqlite3.connect(destination, timeout=5.0)
            try:
                self._connection.backup(backup)
            finally:
                backup.close()
        await self._run(op)
        return destination

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        def op() -> None:
            if self._connection.in_transaction:
                self._connection.rollback()
            self._connection.close()
        await self._read(self._reading.close)
        await self._run(op)
        self._reader.shutdown(wait=False)
        self._writer.shutdown(wait=False)

    async def _run(self, func: Callable[[], Any]) -> Any:
        """Run one step on the writing thread, after the steps before it.

        A caller that gives up while its step is still waiting takes it out of the line. A step that has
        started is always finished, so it can never disturb the transaction of the next one.
        """
        return await self._on_thread(self._writer, "update", func)

    async def _read(self, func: Callable[[], Any]) -> Any:
        return await self._on_thread(self._reader, "find", func)

    @staticmethod
    async def _on_thread(executor: ThreadPoolExecutor, kind: str, func: Callable[[], Any]) -> Any:
        def timed() -> Any:
            started, ok = time.perf_counter(), True
            try:
                return func()
            except sqlite3.Error:
                ok = False
                raise
            finally:
                storage_metrics.record_command(kind, (time.perf_counter() - started) * 1000.0, ok)
        return await asyncio.get_running_loop().run_in_executor(executor, timed)

    def _begin_immediate_sync(self) -> None:
        if self._connection.in_transaction:
            self._connection.rollback()
        self._connection.execute("BEGIN IMMEDIATE")

    async def _transaction(self, work: Callable[[], Any]) -> Any:
        """Save everything ``work`` does, or nothing of it."""
        def op() -> Any:
            self._begin_immediate_sync()
            try:
                result = work()
                self._connection.execute("COMMIT")
            except BaseException:
                if self._connection.in_transaction:
                    self._connection.rollback()
                raise
            self._purge_when_due_sync()
            return result
        return await self._run(op)

    # -- indexes ---------------------------------------------------------------

    def _learn_indexes_sync(self) -> None:
        """Remember which fields can be looked up, and when documents expire."""
        existing = {str(row[0]) for row in self._connection.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        lookups: dict[str, list[tuple[str, list[str]]]] = {}
        expiry: dict[str, list[tuple[str, float, str]]] = {}
        for row in self._connection.execute("SELECT * FROM plane_indexes").fetchall():
            collection, index = str(row["collection"]), f"{row['collection']}.{row['name']}"
            fields = [str(field) for field, _ in json.loads(str(row["fields_json"]))]
            if fields and row["expire_after"] is not None:
                expiry.setdefault(collection, []).append((fields[0], float(row["expire_after"]), index if index in existing else ""))
            elif index in existing:
                lookups.setdefault(collection, []).append((index, fields))
        self._lookups, self._expiry = lookups, expiry

    async def _create_index(self, collection: str, name: str, fields: list[tuple[str, int]], *, unique: bool, expire_after: int | float | None) -> None:
        if expire_after is not None:
            columns = [_column(fields[0][0], "value")]  # the time inside a stored datetime
        else:
            columns = [_column(field) for field, _ in fields if field != "_id"]  # _id is the primary key already
        index = f"{collection}.{name}"
        statement = (
            f"CREATE {'UNIQUE ' if unique else ''}INDEX \"{index}\" ON plane_documents({','.join(columns)}) "
            f"WHERE collection={_quoted(collection)}"
        ) if columns else ""

        def work() -> None:
            self._connection.execute(
                "INSERT INTO plane_indexes(collection,name,fields_json,unique_flag,expire_after) VALUES(?,?,?,?,?) "
                "ON CONFLICT(collection,name) DO UPDATE SET fields_json=excluded.fields_json, "
                "unique_flag=excluded.unique_flag, expire_after=excluded.expire_after",
                (collection, name, json.dumps(fields, separators=(",", ":")), 1 if unique else 0, None if expire_after is None else float(expire_after)),
            )
            present = self._connection.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (index,)).fetchone()
            if present is None or present[0] != statement:
                if present is not None:
                    self._connection.execute(f'DROP INDEX "{index}"')
                if statement:
                    self._repair_payloads_sync(collection)
                    try:
                        self._connection.execute(statement)
                    except sqlite3.IntegrityError as exc:
                        raise ValueError(f"Existing records violate unique index {name} on {collection}") from exc
        await self._change_indexes(collection, work)

    async def _change_indexes(self, collection: str, work: Callable[[], None]) -> None:
        # Readers only see an index once it is committed, so until then they do without.
        self._lookups = {name: indexes for name, indexes in self._lookups.items() if name != collection}
        try:
            await self._transaction(work)
        finally:
            await self._run(self._learn_indexes_sync)

    def _repair_payloads_sync(self, collection: str) -> None:
        """Rewrite documents SQLite cannot read, or it refuses to index the whole collection.

        Older releases stored "not a number" values. A document that nobody can read any more is set aside under
        ``<collection>.unreadable`` instead of being deleted.
        """
        rows = self._connection.execute(
            "SELECT doc_key, payload FROM plane_documents WHERE collection=? AND NOT json_valid(payload)", (collection,)
        ).fetchall()
        for row in rows:
            try:
                self._connection.execute(
                    "UPDATE plane_documents SET payload=? WHERE collection=? AND doc_key=?",
                    (_dumps(_loads(str(row["payload"]))), collection, row["doc_key"]),
                )
            except ValueError:
                logger.error("sqlite_document_unreadable collection=%s key=%s action=set_aside", collection, row["doc_key"])
                self._connection.execute(
                    "UPDATE OR REPLACE plane_documents SET collection=? WHERE collection=? AND doc_key=?",
                    (f"{collection}.unreadable", collection, row["doc_key"]),
                )

    # -- reading ---------------------------------------------------------------

    @staticmethod
    def _pinned(query: dict[str, Any] | None) -> dict[str, list[Any]]:
        """The fields a query ties to given values, as far as SQL compares them the way Python does."""
        pinned: dict[str, list[Any]] = {}
        for field, wanted in (query or {}).items():
            options = list(wanted["$in"] or ()) if isinstance(wanted, dict) and set(wanted) == {"$in"} else [wanted]
            if field == "_id":
                options = [value if isinstance(value, dict) else str(value) for value in options]
            if len(options) <= _MAX_KEYS_PER_READ and all(
                isinstance(value, str) or (isinstance(value, int) and -(2**63) <= value < 2**63) for value in options
            ):
                pinned[str(field)] = options
        return pinned

    def _table(self, collection: str, fields: Iterable[str]) -> tuple[str, list[str]]:
        """The table through the index that covers most of the given fields, and the fields it covers."""
        table, covered = "plane_documents", []
        for index, columns in self._lookups.get(collection, ()):
            leading = list(takewhile(set(fields).__contains__, columns))
            if len(leading) > len(covered):
                table, covered = f'plane_documents INDEXED BY "{index}"', leading
        return table, covered

    def _expired(self, collection: str, document: dict[str, Any], now: datetime) -> bool:
        for field, seconds, _index in self._expiry.get(collection, ()):
            value = _get(document, field)
            if isinstance(value, datetime) and _aware(value) + timedelta(seconds=seconds) <= now:
                return True
        return False

    def _matching_sync(self, connection: sqlite3.Connection, collection: str, query: dict[str, Any] | None) -> list[dict[str, Any]]:
        """The living documents that match. Reading never writes, so it also works on a full disk."""
        pinned = self._pinned(query)
        if not all(pinned.values()):
            return []  # one of the fields may have none of the values it needs
        # Only indexed fields narrow down what is read: they hold one value each. Any other field could be a
        # list that contains the wanted value, so _matches looks at the whole document.
        table, fields = ("plane_documents", ["_id"]) if "_id" in pinned else self._table(collection, pinned)
        conditions = "".join(
            f" AND {'doc_key' if field == '_id' else _column(field)} IN ({','.join('?' * len(pinned[field]))})" for field in fields
        )
        # One row for everything: sqlite3 hands over the interpreter between rows, and getting it back can take
        # 5 ms each time while another thread is busy. A payload never contains a line break itself.
        joined = connection.execute(
            f"SELECT group_concat(payload, char(10)) FROM {table} WHERE collection={_quoted(collection)}{conditions}",
            [value for field in fields for value in pinned[field]],
        ).fetchone()[0]
        now = datetime.now(timezone.utc)
        documents = map(_loads, joined.split("\n")) if joined else ()
        return [doc for doc in documents if not self._expired(collection, doc, now) and _matches(doc, query)]

    async def _find_documents(self, collection: str, query: dict[str, Any] | None) -> list[dict[str, Any]]:
        return await self._read(lambda: self._matching_sync(self._reading, collection, query))

    def _living(self, collection: str) -> tuple[str, list[Any]]:
        """SQL for all documents of a collection that have not expired."""
        now, rules = datetime.now(timezone.utc), self._expiry.get(collection, ())
        conditions = "".join(f" AND ifnull({_column(field, 'value')},'~') > ?" for field, _, _ in rules)
        return (
            f"FROM plane_documents WHERE collection={_quoted(collection)}{conditions}",
            [(now - timedelta(seconds=seconds)).isoformat() for _, seconds, _ in rules],
        )

    async def _count_living(self, collection: str) -> int:
        source, values = self._living(collection)
        return await self._read(lambda: int(self._reading.execute(f"SELECT COUNT(*) {source}", values).fetchone()[0]))

    async def _first_documents(self, collection: str, field: str, direction: int, count: int) -> list[dict[str, Any]]:
        """The first documents of a collection by one field, without decoding all the others."""
        source, values = self._living(collection)
        order = f"ifnull({_column(field, 'value')},{_column(field)}) {'DESC' if direction < 0 else 'ASC'}"
        def op() -> list[dict[str, Any]]:
            joined = self._reading.execute(
                f"SELECT group_concat(payload, char(10)) FROM (SELECT payload {source} ORDER BY {order} LIMIT ?)", [*values, count]
            ).fetchone()[0]
            return [_loads(payload) for payload in joined.split("\n")] if joined else []
        return await self._read(op)

    # -- writing ---------------------------------------------------------------

    def _write_document_sync(self, collection: str, document: dict[str, Any]) -> None:
        payload = _dumps(document)
        for attempt in (1, 2):
            try:
                self._connection.execute(
                    "INSERT INTO plane_documents(collection, doc_key, payload) VALUES(?,?,?) "
                    "ON CONFLICT(collection, doc_key) DO UPDATE SET payload=excluded.payload",
                    (collection, str(document["_id"]), payload),
                )
                return
            except sqlite3.IntegrityError as exc:
                # An expired document may still hold the key until it is cleared away.
                if attempt == 2 or not self._purge_expired_sync(collection):
                    raise ValueError(f"SQLite unique index violation on {collection}") from exc

    async def _insert_document(self, collection: str, document: dict[str, Any]) -> None:
        def work() -> None:
            if self._matching_sync(self._connection, collection, {"_id": document["_id"]}):
                raise ValueError(f"Duplicate _id in {collection}")
            self._write_document_sync(collection, document)
        await self._transaction(work)

    @staticmethod
    def _seed_from_query(query: dict[str, Any]) -> dict[str, Any]:
        seed: dict[str, Any] = {}
        for key, value in query.items():
            if str(key).startswith("$"):
                continue
            if isinstance(value, dict) and any(str(k).startswith("$") for k in value):
                continue
            _set(seed, str(key), value)
        return seed

    async def _update_documents(self, collection: str, query: dict[str, Any], update: dict[str, Any], *, multi: bool, upsert: bool) -> Any:
        def work() -> Any:
            matching = self._matching_sync(self._connection, collection, query)
            targets = matching if multi else matching[:1]
            modified = 0
            for existing in targets:
                updated = _apply_update(existing, update, inserting=False)
                updated.setdefault("_id", existing.get("_id") or uuid4().hex)
                self._write_document_sync(collection, updated)
                modified += int(updated != existing)
            upserted_id = None
            if not targets and upsert:
                seed = self._seed_from_query(query)
                seed.setdefault("_id", uuid4().hex)
                inserted = _apply_update(seed, update, inserting=True)
                inserted.setdefault("_id", seed["_id"])
                self._write_document_sync(collection, inserted)
                upserted_id = inserted["_id"]
            return SimpleNamespace(matched_count=len(targets), modified_count=modified, upserted_id=upserted_id, acknowledged=True)
        return await self._transaction(work)

    async def _replace_one(self, collection: str, query: dict[str, Any], replacement: dict[str, Any], *, upsert: bool) -> Any:
        def work() -> Any:
            existing = next(iter(self._matching_sync(self._connection, collection, query)), None)
            upserted_id = None
            matched = 0
            modified = 0
            if existing is not None:
                doc = deepcopy(replacement)
                doc.setdefault("_id", existing.get("_id") or uuid4().hex)
                self._write_document_sync(collection, doc)
                matched = 1
                modified = int(doc != existing)
            elif upsert:
                doc = self._seed_from_query(query)
                doc.update(deepcopy(replacement))
                doc.setdefault("_id", uuid4().hex)
                self._write_document_sync(collection, doc)
                upserted_id = doc["_id"]
            return SimpleNamespace(matched_count=matched, modified_count=modified, upserted_id=upserted_id, acknowledged=True)
        return await self._transaction(work)

    async def _replace_newer(self, collection: str, documents: list[dict[str, Any]], key: tuple[str, ...], clock: str) -> list[Any]:
        """See SQLiteCollection.replace_newer. One SELECT and one INSERT serve the whole batch, because each SQL
        step may have to wait 5 ms for the interpreter while the alert round is busy."""
        def work() -> list[Any]:
            results: list[Any] = [None] * len(documents)
            wanted, rows = [], []
            for position, document in enumerate(documents):
                pinned = self._pinned({field: document.get(field) for field in key})
                if len(pinned) == len(key):
                    wanted.append([position, *(pinned[field][0] for field in key)])
                else:
                    results[position] = ValueError(f"SQLite document without a usable key in {collection}")
            same_key = " AND ".join(f"{_column(field)}=json_extract(wanted.value,'$[{n}]')" for n, field in enumerate(key, 1))
            found = self._connection.execute(
                f"SELECT json_group_array(json_array(json_extract(wanted.value,'$[0]'), doc_key, {_column(clock, 'value')})) "
                f"FROM json_each(?) AS wanted CROSS JOIN {self._table(collection, key)[0]} "
                f"WHERE collection={_quoted(collection)} AND {same_key}", (json.dumps(wanted),),
            ).fetchone()[0]
            stored = {position: (doc_key, stored_clock) for position, doc_key, stored_clock in json.loads(found)}
            for position, *values in wanted:
                doc_key, stored_clock = stored.get(position, (uuid4().hex, None))
                ours = documents[position].get(clock)
                if stored_clock and (ours is None or stored_clock > _encode(ours)["value"]):
                    results[position] = next(iter(self._matching_sync(self._connection, collection, dict(zip(key, values)))), None)
                    continue
                rows.append((position, {**documents[position], "_id": doc_key}))
            try:
                self._connection.execute(
                    f"INSERT INTO plane_documents SELECT {_quoted(collection)}, json_extract(value,'$[0]'), json_extract(value,'$[1]') "
                    "FROM json_each(?) WHERE true ON CONFLICT(collection, doc_key) DO UPDATE SET payload=excluded.payload",
                    (json.dumps([[document["_id"], _dumps(document)] for _, document in rows], ensure_ascii=False),),
                )
            except (sqlite3.IntegrityError, TypeError, ValueError):
                for position, document in rows:  # one of them cannot be stored, the others can
                    try:
                        self._write_document_sync(collection, document)
                    except (TypeError, ValueError) as exc:
                        results[position] = exc
            return results
        return await self._transaction(work)

    async def _delete_documents(self, collection: str, query: dict[str, Any], *, multi: bool) -> Any:
        def work() -> Any:
            matches = self._matching_sync(self._connection, collection, query)
            targets = matches if multi else matches[:1]
            self._connection.executemany(
                "DELETE FROM plane_documents WHERE collection=? AND doc_key=?",
                [(collection, str(doc.get("_id"))) for doc in targets],
            )
            return SimpleNamespace(deleted_count=len(targets), acknowledged=True)
        return await self._transaction(work)

    async def _drop_collection(self, collection: str) -> None:
        def work() -> None:
            for row in self._connection.execute("SELECT name FROM plane_indexes WHERE collection=?", (collection,)).fetchall():
                self._connection.execute(f'DROP INDEX IF EXISTS "{collection}.{row["name"]}"')
            self._connection.execute("DELETE FROM plane_documents WHERE collection=?", (collection,))
            self._connection.execute("DELETE FROM plane_indexes WHERE collection=?", (collection,))
        await self._change_indexes(collection, work)

    # -- expiry ----------------------------------------------------------------

    def _purge_expired_sync(self, collection: str) -> int:
        removed = 0
        for field, seconds, index in self._expiry.get(collection, ()):
            limit = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
            table = f'plane_documents INDEXED BY "{index}"' if index else "plane_documents"
            removed += self._connection.execute(
                f"DELETE FROM {table} WHERE collection={_quoted(collection)} AND {_column(field, 'value')} <= ?", (limit,)
            ).rowcount
        return removed

    def _purge_when_due_sync(self) -> None:
        """Clear expired documents away once a minute. Readers skip them until then."""
        if time.monotonic() < self._next_purge:
            return
        self._next_purge = time.monotonic() + _PURGE_INTERVAL_S
        try:
            for collection in self._expiry:
                self._purge_expired_sync(collection)
        except sqlite3.Error as exc:
            logger.warning("sqlite_expiry_failed database=%s error=%s", self.path.name, exc)


def backend_label(database: Any) -> str:
    return "sqlite" if getattr(database, "is_plane_alerts_sqlite", False) is True else "mongodb"
