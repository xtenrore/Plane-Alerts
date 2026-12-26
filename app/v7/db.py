"""Relational SQLite (WAL) database engine & migration runner for Plane Alerts v7.0.

The methods with an "a" in front (`afetch_one`, `aread`, `awrite`, ...) are for async code. They run on threads of
their own whose connections stay open, because opening one costs a hundred times more than most queries. All others
block and belong into worker threads: tests/test_v88_accounts_more.py fails when one is called on the event loop.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any, Iterator, TypeVar
from uuid import uuid4

from app.config import settings
from app.local_database_v55 import default_sqlite_path
from app.v7.threads import UrgentFirst

logger = logging.getLogger(__name__)
T = TypeVar("T")

# What alerts need has reading threads of its own, so a busy website cannot hold it up. SQLite lets one write in at a
# time, so there is one writing thread, and it takes what belongs to alerts first.
_readers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="v7-read")
_alert_readers = ThreadPoolExecutor(max_workers=3, thread_name_prefix="alert-read")
_writer = UrgentFirst(1, "v7-write")
_kept = threading.local()
_BUSY_MS = 5000
_BUSY_AGAIN_MS = 250
_UNIMPORTANT_MAX = 500

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
_MIGRATION_RE = re.compile(r"^(\d+)_([a-zA-Z0-9_]+)\.sql$")

DEFAULT_SYSTEM_SETTINGS: dict[str, Any] = {
    "public_signups_enabled": True,
    "require_email_verification": True,
    "invite_only_mode": False,
    "allowed_email_domains": [],
    "blocked_email_domains": [
        "mailinator.com",
        "guerrillamail.com",
        "10minutemail.com",
        "tempmail.com",
        "throwaway.email",
        "yopmail.com",
    ],
    "max_users_cap": 0,
    "max_profiles_per_user": 10,
    "max_push_devices_per_user": 10,
    "max_nodes_per_user": 5,
    "maintenance_mode": False,
    "maintenance_message": "",
    "read_only_lockdown": False,
    "daily_summaries_global_enabled": True,
    "community_relay_enabled": True,
    "telegram_legacy_default_enabled": False,
    "active_email_mode": "local_smtp",
    "exposure_mode": "lan_only",
    "default_summary_local_time": "08:00",
    "default_min_rarity_score": 60,
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def default_v7_sqlite_path() -> Path:
    """Resolve the default v7 relational SQLite path strictly alongside local SSD app data."""
    explicit = (os.getenv("V7_SQLITE_PATH", "").strip() or settings.v7_sqlite_path.strip())
    if explicit:
        return Path(explicit).expanduser()
    legacy_env = os.getenv("SQLITE_PATH", "").strip()
    if legacy_env:
        base = Path(legacy_env).expanduser().parent
        return base / "planealerts_v7.db"
    return default_sqlite_path().parent / "planealerts_v7.db"


class OneConnection:
    """What can be read and changed on one open connection."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn, self.execute = conn, conn.execute

    def fetch_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        row = self.execute(sql, params).fetchone()
        return dict(row) if row is not None else None

    def fetch_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        return [dict(row) for row in self.execute(sql, params).fetchall()]

    def fetch_scalar(self, sql: str, params: tuple[Any, ...] = (), default: Any = None) -> Any:
        row = self.execute(sql, params).fetchone()
        return default if row is None else row[0]

    def get_all_settings(self) -> dict[str, Any]:
        merged = dict(DEFAULT_SYSTEM_SETTINGS)
        for row in self.fetch_all("SELECT key, value_json FROM system_settings"):
            merged[row["key"]] = _setting_value(row["value_json"])
        return merged

    def get_setting(self, key: str, default: Any = None) -> Any:
        row = self.fetch_one("SELECT value_json FROM system_settings WHERE key = ?", (key,))
        return DEFAULT_SYSTEM_SETTINGS.get(key, default) if row is None else _setting_value(row["value_json"])

    def set_settings(self, updates: dict[str, Any], *, actor_user_id: str | None = None) -> dict[str, Any]:
        now = utc_now_iso()
        for key, value in updates.items():
            self.execute(
                """
                INSERT INTO system_settings (key, value_json, updated_by_user_id, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_by_user_id = excluded.updated_by_user_id,
                    updated_at = excluded.updated_at
                """,
                (key, json.dumps(value, separators=(",", ":")), actor_user_id, now),
            )
        return self.get_all_settings()

    def write_audit(
        self,
        *,
        action: str,
        actor_user_id: str | None = None,
        actor_label: str = "",
        target_type: str = "",
        target_id: str = "",
        ip_address: str = "",
        details: dict[str, Any] | None = None,
    ) -> str:
        audit_id = uuid4().hex
        self.execute(
            """
            INSERT INTO audit_logs (
                id, actor_user_id, actor_label, action,
                target_type, target_id, ip_address, details_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                audit_id,
                actor_user_id,
                actor_label,
                action,
                target_type,
                str(target_id or ""),
                ip_address,
                json.dumps(details or {}, separators=(",", ":"), default=str),
                utc_now_iso(),
            ),
        )
        return audit_id


def _setting_value(raw: str) -> Any:
    try:
        return json.loads(raw)
    except Exception:
        return raw


def _note_if_refused(job: Future[Any]) -> None:
    if not job.cancelled() and job.exception() is not None:
        logger.info("v7_write_left_out error=%s", job.exception())


def _forget_kept_connection() -> None:
    conn = getattr(_kept, "conn", None)
    _kept.file = _kept.conn = None
    if conn is not None:
        conn.close()


class V7Database:
    """Thread-safe, async-friendly relational SQLite WAL store for Plane Alerts v7.0."""

    def __init__(self, path: str | Path | None = None) -> None:
        self._explicit_path = Path(path).expanduser() if path is not None else None
        self._resolved_path: Path | None = None
        self._lock = threading.RLock()
        self._initialized = False
        self._locked_out = False

    @property
    def path(self) -> Path:
        if self._resolved_path is not None:
            return self._resolved_path
        if self._explicit_path is not None:
            return self._explicit_path
        return default_v7_sqlite_path()

    def reconfigure(self, path: str | Path | None) -> None:
        """Re-point database path (primarily for isolated tests & setup transitions)."""
        with self._lock:
            self._explicit_path = Path(path).expanduser() if path is not None else None
            self._resolved_path = None
            self._initialized = False

    def _connect(self) -> sqlite3.Connection:
        db_path = self.path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(db_path),
            timeout=15.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute(f"PRAGMA busy_timeout={_BUSY_MS};")
        conn.execute("PRAGMA temp_store=MEMORY;")
        return conn

    def initialize(self) -> Path:
        """Create DB file, run pending SQL migrations, and seed default system settings."""
        with self._lock:
            if self._initialized and self._resolved_path == self.path and self._resolved_path.exists():
                return self._resolved_path
            target = self.path
            target.parent.mkdir(parents=True, exist_ok=True)
            conn = self._connect()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS schema_migrations (
                        version INTEGER PRIMARY KEY,
                        name TEXT NOT NULL,
                        applied_at TEXT NOT NULL
                    )
                    """
                )
                applied = {
                    int(row["version"])
                    for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
                }
                for version, name, sql_file in self._discover_migrations():
                    if version in applied:
                        continue
                    script = sql_file.read_text(encoding="utf-8")
                    conn.execute("BEGIN")
                    try:
                        for statement in _split_sql_statements(script):
                            conn.execute(statement)
                        conn.execute(
                            "INSERT OR IGNORE INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                            (version, name, utc_now_iso()),
                        )
                        conn.execute("COMMIT")
                        logger.info("Applied v7 SQL migration %03d_%s", version, name)
                    except Exception:
                        conn.execute("ROLLBACK")
                        raise

                now = utc_now_iso()
                conn.execute("BEGIN")
                try:
                    for key, default_val in DEFAULT_SYSTEM_SETTINGS.items():
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO system_settings (key, value_json, updated_by_user_id, updated_at)
                            VALUES (?, ?, NULL, ?)
                            """,
                            (key, json.dumps(default_val, separators=(",", ":")), now),
                        )
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
            finally:
                conn.close()

            if os.name != "nt" and target.exists():
                try:
                    os.chmod(target, 0o600)
                except OSError:
                    pass
            self._resolved_path = target
            self._initialized = True
            return target

    def _discover_migrations(self) -> list[tuple[int, str, Path]]:
        found: list[tuple[int, str, Path]] = []
        if not MIGRATIONS_DIR.exists():
            return found
        for item in sorted(MIGRATIONS_DIR.iterdir()):
            m = _MIGRATION_RE.fullmatch(item.name)
            if m:
                found.append((int(m.group(1)), m.group(2), item))
        found.sort(key=lambda tup: tup[0])
        return found

    @contextmanager
    def connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        if not self._initialized or self._resolved_path != self.path:
            self.initialize()
        if write:
            with self._lock:
                conn = self._connect()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    yield conn
                    conn.execute("COMMIT")
                except Exception:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
                finally:
                    conn.close()
        else:
            conn = self._connect()
            try:
                yield conn
            finally:
                conn.close()

    # ── Blocking, for worker threads ─────────────────────────────────────────

    def fetch_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with self.connection() as conn:
            return OneConnection(conn).fetch_one(sql, params)

    def fetch_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self.connection() as conn:
            return OneConnection(conn).fetch_all(sql, params)

    def fetch_scalar(self, sql: str, params: tuple[Any, ...] = (), default: Any = None) -> Any:
        with self.connection() as conn:
            return OneConnection(conn).fetch_scalar(sql, params, default)

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        with self.connection(write=True) as conn:
            return int(conn.execute(sql, params).rowcount)

    def get_all_settings(self) -> dict[str, Any]:
        with self.connection() as conn:
            return OneConnection(conn).get_all_settings()

    def get_setting(self, key: str, default: Any = None) -> Any:
        with self.connection() as conn:
            return OneConnection(conn).get_setting(key, default)

    def set_settings(self, updates: dict[str, Any], *, actor_user_id: str | None = None) -> dict[str, Any]:
        with self.connection(write=True) as conn:
            return OneConnection(conn).set_settings(updates, actor_user_id=actor_user_id)

    def write_audit(self, **entry: Any) -> str:
        with self.connection(write=True) as conn:
            return OneConnection(conn).write_audit(**entry)

    # ── For async code ───────────────────────────────────────────────────────

    async def aread(self, query: Callable[[OneConnection], T], *, for_alert: bool = False) -> T:
        """Answer `query` on a reading thread. Reading goes on while somebody else writes."""
        pool = _alert_readers if for_alert else _readers
        return await asyncio.get_running_loop().run_in_executor(pool, self._ask, query)

    async def awrite(self, change: Callable[[OneConnection], T], *, for_alert: bool = False) -> T:
        """Run `change` in one transaction: all of it is saved, or nothing when it raises. Alerts go first.

        It is also saved when the caller is gone before its turn comes, like a connection that has just been closed.
        """
        return await asyncio.shield(asyncio.wrap_future(_writer.submit(self._save, change, urgent=for_alert)))

    def write_soon(self, change: Callable[[OneConnection], Any]) -> None:
        """Save something small that nobody waits for. It is left out when the database cannot keep up."""
        if _writer.ahead_of() < _UNIMPORTANT_MAX:
            _writer.submit(self._save, change).add_done_callback(_note_if_refused)

    async def ainit(self) -> Path:
        return await asyncio.to_thread(self.initialize)

    async def afetch_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        return await self.aread(lambda books: books.fetch_one(sql, params))

    async def afetch_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        return await self.aread(lambda books: books.fetch_all(sql, params))

    async def afetch_scalar(self, sql: str, params: tuple[Any, ...] = (), default: Any = None) -> Any:
        return await self.aread(lambda books: books.fetch_scalar(sql, params, default))

    async def aexecute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        return await self.awrite(lambda books: int(books.execute(sql, params).rowcount))

    async def aget_all_settings(self) -> dict[str, Any]:
        return await self.aread(lambda books: books.get_all_settings())

    async def aget_setting(self, key: str, default: Any = None) -> Any:
        return await self.aread(lambda books: books.get_setting(key, default))

    async def aset_settings(self, updates: dict[str, Any], *, actor_user_id: str | None = None) -> dict[str, Any]:
        return await self.awrite(lambda books: books.set_settings(updates, actor_user_id=actor_user_id))

    async def awrite_audit(self, **entry: Any) -> str:
        return await self.awrite(lambda books: books.write_audit(**entry))

    def _ask(self, query: Callable[[OneConnection], T]) -> T:
        try:
            return query(OneConnection(self._kept_connection()))
        except sqlite3.Error:
            _forget_kept_connection()
            raise

    def _save(self, change: Callable[[OneConnection], T]) -> T:
        with self._lock:
            conn = self._kept_connection()
            # Once another process has kept the database locked for long, whoever comes next hears it at once.
            conn.execute(f"PRAGMA busy_timeout={_BUSY_AGAIN_MS if self._locked_out else _BUSY_MS}")
            try:
                conn.execute("BEGIN IMMEDIATE")
                result = change(OneConnection(conn))
                conn.execute("COMMIT")
                self._locked_out = False
                return result
            except BaseException as exc:
                self._locked_out = isinstance(exc, sqlite3.OperationalError) and "locked" in str(exc)
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                if isinstance(exc, sqlite3.DatabaseError) and not self._locked_out and not isinstance(exc, sqlite3.IntegrityError):
                    _forget_kept_connection()
                raise

    def _kept_connection(self) -> sqlite3.Connection:
        """The connection of this thread, for as long as the file stays the same one."""
        if not self._initialized or self._resolved_path != self.path:
            self.initialize()
        path = str(self.path)
        file = (path, os.stat(path).st_ino)
        if getattr(_kept, "file", None) != file:
            _forget_kept_connection()
            _kept.conn = self._connect()
            _kept.file = file
        return _kept.conn

    def db_size_bytes(self) -> int:
        total = 0
        base = self.path
        for suffix in ("", "-wal", "-shm"):
            p = Path(f"{base}{suffix}")
            if p.exists():
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
        return total

    def applied_migrations(self) -> list[dict[str, Any]]:
        return self.fetch_all("SELECT version, name, applied_at FROM schema_migrations ORDER BY version ASC")


def _split_sql_statements(script: str) -> list[str]:
    """Split a migration SQL file cleanly into executable statements."""
    lines: list[str] = []
    for raw in script.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("--"):
            continue
        lines.append(raw)
    joined = "\n".join(lines)
    statements: list[str] = []
    buf: list[str] = []
    in_single = False
    for ch in joined:
        if ch == "'":
            in_single = not in_single
        if ch == ";" and not in_single:
            stmt = "".join(buf).strip()
            if stmt:
                statements.append(stmt)
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        statements.append(tail)
    return statements


v7_db = V7Database()
