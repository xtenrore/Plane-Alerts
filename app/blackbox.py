"""Remembers how the server is doing, so that after an outage it can say when it was gone and why.

Two things are kept beside the accounts database: a tiny file that says "alive" every ten seconds, and `uptime.sqlite3`
with one row a minute (kept for 90 days) and one row for each outage (kept for ever, even one a day is nothing).
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import time
from typing import Any
import urllib.request
from uuid import uuid4

from app.config import settings

logger = logging.getLogger(__name__)

ALIVE_EVERY_S = 10.0
KEEP_MINUTES_DAYS = 90
SHORT_S = 20.0  # an unnoticed blink, such as a quick restart, is written down but is not "down"
_NET_AWAY_AFTER = 3
_ASKED = (("1.1.1.1", 443), ("8.8.8.8", 443), ("9.9.9.9", 443))

CAUSES = {
    "internet": "No internet at home",
    "power": "The computer was off",
    "planned": "Planned restart or update",
    "crash": "Plane Alerts stopped by itself",
    "unclear": "Not clear",
}
_SCHEMA = """
CREATE TABLE IF NOT EXISTS minutes (at INTEGER PRIMARY KEY, rss_mb REAL, cpu_pct REAL, swap_mb REAL, free_gb REAL, round_ms REAL, answer_ms REAL, requests INTEGER, data_age_s REAL, internet INTEGER) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS outages (id TEXT PRIMARY KEY, began REAL NOT NULL, ended REAL NOT NULL, cause TEXT NOT NULL, is_bug INTEGER NOT NULL, detail TEXT NOT NULL DEFAULT '{}');
CREATE INDEX IF NOT EXISTS idx_outages_ended ON outages(ended);
"""


def machine_start() -> str:
    """Changes when the computer, or the container this runs in, has been started again."""
    try:
        first = Path("/proc/1/stat").read_text().rsplit(")", 1)[1].split()[19]
        return f"{Path('/proc/sys/kernel/random/boot_id').read_text().strip()}:{first}"
    except (OSError, IndexError):
        return ""


def cause_of(last: dict[str, Any], machine: str) -> str:
    """Why the server was gone, from what it wrote last. Nothing is guessed: signs that do not fit are "unclear"."""
    if last.get("stopped"):
        return "planned"
    if not machine or not last.get("machine"):
        return "unclear"
    return "crash" if last["machine"] == machine else "power"


class BlackBox:
    def __init__(self, folder: Callable[[], Path]) -> None:
        self._folder = folder
        self._last: dict[str, Any] = {}
        self.internet = True
        self._net_failures = 0
        self._net_away_since = 0.0
        self._cpu = (time.process_time(), time.monotonic())
        self.requests = 0
        self.outside: dict[str, Any] | None = None
        self.readings: Callable[[], dict[str, float | None]] = dict  # round_ms, answer_ms, data_age_s

    @property
    def _alive_file(self) -> Path:
        return self._folder() / "alive.json"

    def _open(self) -> sqlite3.Connection:
        books = sqlite3.connect(self._folder() / "uptime.sqlite3", timeout=5.0)
        books.executescript(_SCHEMA)
        return books

    def write_alive(self, *, stopped: str = "", now: float | None = None) -> None:
        self._last = {"at": time.time() if now is None else now, "machine": machine_start(), "stopped": stopped, "internet": self.internet, "minute": self._last.get("minute")}
        part = self._alive_file.with_suffix(".part")
        part.write_text(json.dumps(self._last), encoding="utf-8")
        os.replace(part, self._alive_file)

    def came_back(self, now: float | None = None) -> dict[str, Any] | None:
        """Called once at the start: what happened since the last sign of life."""
        now = time.time() if now is None else now
        try:
            last = json.loads(self._alive_file.read_text(encoding="utf-8"))
            began = float(last["at"])
        except FileNotFoundError:
            return None  # the first start ever
        except (OSError, ValueError, KeyError, TypeError):
            logger.warning("last_sign_of_life_unreadable")
            return None
        if now <= began:  # the clock was set back
            return None
        cause = cause_of(last, machine_start())
        return self.add_outage(began, now, cause, {"last_minute": last.get("minute"), "internet_before": last.get("internet"), "stopped": last.get("stopped") or ""})

    def add_outage(self, began: float, ended: float, cause: str, detail: dict[str, Any] | None = None) -> dict[str, Any]:
        row = {"id": uuid4().hex, "began": began, "ended": ended, "cause": cause, "is_bug": cause == "crash", "detail": detail or {}}
        with self._open() as books:
            books.execute("INSERT INTO outages VALUES (?, ?, ?, ?, ?, ?)", (row["id"], began, ended, cause, int(row["is_bug"]), json.dumps(row["detail"])))
        books.close()
        return row

    def away_s(self, since: float) -> float:
        """How long the server was off since then, as far as it was written down."""
        books = self._open()
        try:
            rows = books.execute("SELECT began, ended FROM outages WHERE ended > ? AND cause != 'internet'", (since,)).fetchall()
        finally:
            books.close()
        return _covered([(max(since, began), ended) for began, ended in rows])

    # ---- seen from outside -------------------------------------------------------------------------
    def ask_watcher(self, url: str) -> None:
        """What the watcher at Cloudflare saw. A home without internet cannot know how long nobody could reach it."""
        request = urllib.request.Request(url, headers={"User-Agent": "plane-alerts"})
        with urllib.request.urlopen(request, timeout=8.0) as answer:
            found = json.loads(answer.read(500_000))
        rows = [{"began": float(row["began"]), "ended": float(row["ended"]), "why": str(row["why"])[:60]} for row in found["outages"][:500]]
        self.outside = {"asked_at": time.time(), "outages": rows}

    # ---- while running ----------------------------------------------------------------------------
    def note_internet(self, works: bool, now: float | None = None) -> dict[str, Any] | None:
        """Three failed looks in a row count as away. Returns the outage once it is over."""
        now = time.time() if now is None else now
        if works:
            over = None
            if not self.internet:
                over = self.add_outage(self._net_away_since, now, "internet")
            self.internet, self._net_failures = True, 0
            return over
        if not self._net_failures:
            self._net_away_since = now
        self._net_failures += 1
        if self._net_failures >= _NET_AWAY_AFTER:
            self.internet = False
        return None

    def note_minute(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        cpu, clock = time.process_time(), time.monotonic()
        used = 100.0 * (cpu - self._cpu[0]) / max(0.001, clock - self._cpu[1])
        self._cpu = cpu, clock
        requests, self.requests = self.requests, 0
        rss, swap = _memory_mb()
        more = self.readings()
        row = {
            "rss_mb": rss, "cpu_pct": round(used, 1), "swap_mb": swap, "free_gb": round(shutil.disk_usage(self._folder()).free / 1e9, 1),
            "round_ms": more.get("round_ms"), "answer_ms": more.get("answer_ms"), "requests": requests, "data_age_s": more.get("data_age_s"), "internet": int(self.internet),
        }
        self._last["minute"] = row
        with self._open() as books:
            books.execute(f"INSERT OR REPLACE INTO minutes VALUES (?{', ?' * len(row)})", (int(now // 60 * 60), *row.values()))
            books.execute("DELETE FROM minutes WHERE at < ?", (int(now - KEEP_MINUTES_DAYS * 86400),))
        books.close()

    def report(self, days: int, now: float | None = None) -> dict[str, Any]:
        now = time.time() if now is None else now
        since = now - days * 86400.0
        books = self._open()
        try:
            books.row_factory = sqlite3.Row
            outages = [dict(row) | {"detail": json.loads(row["detail"])} for row in books.execute("SELECT * FROM outages WHERE ended > ? ORDER BY began DESC LIMIT 500", (since,))]
            first = books.execute("SELECT MIN(at) FROM minutes").fetchone()[0]
            first = min([value for value in (first, books.execute("SELECT MIN(began) FROM outages").fetchone()[0]) if value is not None], default=now)
            step = max(60, days * 86400 // 240 // 60 * 60)
            names = ("rss_mb", "cpu_pct", "swap_mb", "round_ms", "answer_ms", "requests", "data_age_s")
            sums = ", ".join(f"MAX({n}) AS {n}_most, ROUND(AVG({n}), 1) AS {n}_usual" for n in names)
            total = dict(books.execute(f"SELECT {sums}, MIN(free_gb) AS free_gb_least FROM minutes WHERE at >= ?", (since,)).fetchone())
            series = [dict(row) for row in books.execute(f"SELECT at / {step} * {step} AS at, {', '.join(f'MAX({n}) AS {n}' for n in names)} FROM minutes WHERE at >= ? GROUP BY at / {step} ORDER BY 1", (since,))]
        finally:
            books.close()
        known = max(1.0, now - max(since, first))
        for row in outages:
            row["seconds"] = round(row["ended"] - row["began"])
            row["cause_text"] = CAUSES.get(row["cause"], row["cause"])
            row["is_bug"] = bool(row["is_bug"])
        gone = _covered([(max(since, row["began"]), row["ended"]) for row in outages if row["ended"] - row["began"] > SHORT_S])
        own = _covered([(max(since, row["began"]), row["ended"]) for row in outages if row["cause"] == "crash"])
        return {
            "days": days, "known_since": datetime.fromtimestamp(first, timezone.utc).isoformat(), "uptime_pct": round(100.0 * (1.0 - gone / known), 3), "own_fault_s": round(own),
            "down_s": round(gone), "outages": outages, "restarts": sum(row["cause"] in ("planned", "crash", "power") for row in outages), "highs": total, "series": series, "step_s": step,
            "internet": self.internet,
            "outside": None if self.outside is None else [
                {**row, "seconds": round(row["ended"] - row["began"])} for row in self.outside["outages"] if row["ended"] > since
            ],
        }

    async def run(self, report: Callable[[dict[str, Any]], Any]) -> None:
        """Sign of life, minute values and a look at the internet, for as long as the server runs."""
        round_ = 0
        while True:
            try:
                await asyncio.to_thread(self.write_alive)
                if round_ % 3 == 0:
                    works = await asyncio.to_thread(reach_internet)
                    over = await asyncio.to_thread(self.note_internet, works)
                    if over:
                        await report(over)
                if settings.outside_watcher_url and round_ % 60 == 2:
                    try:
                        await asyncio.to_thread(self.ask_watcher, settings.outside_watcher_url)
                    except Exception as exc:
                        logger.info("watcher_not_reachable error=%s", type(exc).__name__)
                if round_ % 6 == 5:
                    await asyncio.to_thread(self.note_minute)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # a full disk must not end the watch
                logger.warning("blackbox_not_written error=%s", type(exc).__name__)
            round_ += 1
            await asyncio.sleep(ALIVE_EVERY_S)


def _covered(spans: list[tuple[float, float]]) -> float:
    """Seconds covered by at least one of the spans. The internet can be away while the server is off too."""
    total, end = 0.0, float("-inf")
    for began, ended in sorted(spans):
        total += max(0.0, ended - max(began, end))
        end = max(end, ended)
    return total


def reach_internet(timeout: float = 3.0) -> bool:
    """Any of three well-known servers is enough. By number, so a broken name service is not taken for no internet."""
    for address in _ASKED:
        try:
            socket.create_connection(address, timeout).close()
            return True
        except OSError:
            continue
    return False


def _memory_mb() -> tuple[float | None, float | None]:
    try:
        lines = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines() if ":" in line)
        return tuple(round(int(lines[name].split()[0]) / 1024, 1) for name in ("VmRSS", "VmSwap"))  # type: ignore[return-value]
    except (OSError, KeyError, ValueError):
        return None, None


def _beside_the_accounts() -> Path:
    from app.v7.db import v7_db

    return v7_db.path.parent


blackbox = BlackBox(_beside_the_accounts)
