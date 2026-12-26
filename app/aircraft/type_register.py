"""Which type an aircraft is, by its number. OpenSky's live picture does not say.

The list is OpenSky's own aircraft database, loaded once in a while and kept as one small sorted file. It knows about two
in three aircraft. Where another source has said the type, that one counts.
"""
from __future__ import annotations

import asyncio
import csv
import io
import logging
import os
from pathlib import Path
import sys
import tempfile
import time
import zipfile

import httpx

from app.storage_pressure import extras_paused

logger = logging.getLogger(__name__)

URL = "https://s3.opensky-network.org/data-samples/metadata/aircraftDatabase.zip"
_ROW = 7  # three bytes number, four bytes type
_RENEW_S = 90 * 86400.0
_AGAIN_S = 6 * 3600.0
_MOST_BYTES = 80 * 1024 * 1024
_LEAST_ROWS = 100_000


def build(source: Path, target: Path) -> int:
    """Turn the downloaded database into the small file. Returns the number of aircraft."""
    found: dict[int, bytes] = {}
    with zipfile.ZipFile(source) as archive:
        name = next(info for info in archive.infolist() if info.filename.endswith(".csv"))
        with archive.open(name) as raw:
            for row in csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8", errors="replace")):
                number, kind = (row.get("icao24") or "").strip(), (row.get("typecode") or "").strip().upper()
                if len(number) == 6 and 2 <= len(kind) <= 4 and kind.isascii() and kind.isalnum():
                    try:
                        found[int(number, 16)] = kind.encode()
                    except ValueError:
                        continue
    if len(found) < _LEAST_ROWS:
        raise ValueError(f"only {len(found)} aircraft in the database")
    data = b"".join(number.to_bytes(3, "big") + found[number].ljust(4) for number in sorted(found))
    part = target.with_suffix(".part")
    part.write_bytes(data)
    os.replace(part, target)
    return len(found)


class TypeRegister:
    def __init__(self) -> None:
        self._data = b""

    def load(self, path: Path) -> None:
        data = path.read_bytes()
        self._data = data if len(data) % _ROW == 0 else b""

    def type_of(self, icao24: str) -> str:
        """The type, or nothing when it is not known."""
        try:
            wanted = int(icao24, 16).to_bytes(3, "big")
        except (ValueError, OverflowError):
            return ""
        low, high = 0, len(self._data) // _ROW
        while low < high:
            middle = (low + high) // 2
            row = self._data[middle * _ROW:(middle + 1) * _ROW]
            if row[:3] == wanted:
                return row[3:].decode().strip()
            if row[:3] < wanted:
                low = middle + 1
            else:
                high = middle
        return ""

    async def keep_fresh(self, path: Path) -> None:
        """Runs for as long as the server does. Without the file everything works, only with fewer types."""
        while True:
            pause = _AGAIN_S
            try:
                if path.exists() and not self._data:
                    await asyncio.to_thread(self.load, path)
                old = not path.exists() or time.time() - path.stat().st_mtime > _RENEW_S
                if old and not extras_paused():
                    await self._renew(path)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("type_register_not_renewed error=%s", type(exc).__name__)
            await asyncio.sleep(pause)

    async def _renew(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=path.parent) as folder:
            file, size = Path(folder) / "database.zip", 0
            async with httpx.AsyncClient(timeout=60.0) as client, client.stream("GET", URL) as answer:
                answer.raise_for_status()
                with file.open("wb") as out:
                    async for block in answer.aiter_bytes(1024 * 1024):
                        size += len(block)
                        if size > _MOST_BYTES:
                            raise ValueError("the database is too big")
                        await asyncio.to_thread(out.write, block)
            # In a process of its own: reading half a million rows would slow down the alerts.
            worker = await asyncio.create_subprocess_exec(
                *(["nice", "-n", "15"] if os.name != "nt" else []), sys.executable, "-c",
                "import sys; from pathlib import Path; from app.aircraft.type_register import build; print(build(Path(sys.argv[1]), Path(sys.argv[2])))",
                str(file), str(path), cwd=str(Path(__file__).resolve().parents[2]),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                said, _ = await asyncio.wait_for(worker.communicate(), 300.0)
            except BaseException:
                if worker.returncode is None:
                    worker.kill()
                raise
            if worker.returncode:
                raise ValueError("the database could not be read")
        await asyncio.to_thread(self.load, path)
        logger.info("type_register_ready aircraft=%s", said.decode().strip())


type_register = TypeRegister()
