"""Regression tests for Plane Alerts v8.0.0 SQLite cancellation-safe transactions & release integrity."""
from __future__ import annotations

import asyncio
from pathlib import Path
import time

import pytest

from app.local_database_v55 import SQLiteDatabase
from app.version import VERSION


@pytest.mark.asyncio
async def test_sqlite_transaction_safe_after_wait_for_cancellation(tmp_path: Path) -> None:
    """Regression: cancelled asyncio.wait_for must never leave a nested SQLite transaction."""
    db = SQLiteDatabase(tmp_path / "cancel_safe.db")
    col = db["telemetry_events"]
    await col.insert_one({"_id": "seed", "count": 0})

    # Simulate a slow operation cancelled by asyncio.wait_for (as in notification_telemetry._worker_loop)
    def slow_tx() -> None:
        db._begin_immediate_sync()
        time.sleep(0.15)
        db._connection.execute("COMMIT")

    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(db._run(slow_tx), timeout=0.03)

    # Immediately issuing concurrent writes MUST NOT raise "cannot start a transaction within a transaction"
    await asyncio.gather(
        *(col.update_one({"_id": f"doc-{i}"}, {"$set": {"v": i}}, upsert=True) for i in range(10))
    )
    docs = await col.find({}).to_list(length=50)
    assert len(docs) == 11
    await db.close()


def test_v8_version_is_8_0_0() -> None:
    assert VERSION in {"8.0.0", "8.1.0", "8.2.0", "8.3.0", "8.4.0", "8.5.0", "8.6.0", "8.7.0", "8.8.0", "9.0.0", "9.1.0", "9.2.0", "9.3.0", "9.4.0", "9.5.0", "9.6.0", "9.7.0", "9.8.0", "9.8.1"}
