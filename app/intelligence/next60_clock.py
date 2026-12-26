"""When the clocks change, flights keep their local time.

A flight that passed at 09:00 UTC all summer passes at 10:00 UTC from the last Sunday of October on. Only the
difference between two days matters here, so the zone of the nearest town in the time zone tables will do.
"""
from __future__ import annotations

from datetime import datetime
from functools import lru_cache
import importlib.util
import logging
import math
from pathlib import Path
import re
import zoneinfo

logger = logging.getLogger(__name__)

_POSITION = re.compile(r"^([+-])(\d{2})(\d{2})(\d{2})?([+-])(\d{3})(\d{2})(\d{2})?$")
_STEP_S = 1800.0  # clocks change on the full or half hour


def _degrees(sign: str, degrees: str, minutes: str, seconds: str | None) -> float:
    value = int(degrees) + int(minutes) / 60.0 + int(seconds or 0) / 3600.0
    return -value if sign == "-" else value


def _tables() -> list[Path]:
    folders = [Path(folder) for folder in zoneinfo.TZPATH]
    package = importlib.util.find_spec("tzdata")
    if package is not None and package.origin:  # Windows has no tables of its own
        folders.append(Path(package.origin).parent / "zoneinfo")
    return [folder / name for name in ("zone.tab", "zone1970.tab") for folder in folders]


@lru_cache(maxsize=1)
def _towns() -> list[tuple[float, float, str]]:
    for table in _tables():
        try:
            lines = table.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        towns = []
        for line in lines:
            fields = line.split("\t")
            found = _POSITION.match(fields[1]) if len(fields) >= 3 and not line.startswith("#") else None
            if found:
                towns.append((_degrees(*found.groups()[:4]), _degrees(*found.groups()[4:]), fields[2]))
        if towns:
            return towns
    logger.warning("next60_time_zones_unknown action=clock_changes_ignored")
    return []


@lru_cache(maxsize=4096)
def _zone_at(latitude: float, longitude: float) -> zoneinfo.ZoneInfo | None:
    per_lon = math.cos(math.radians(latitude))

    def apart(town: tuple[float, float, str]) -> float:
        return math.hypot(town[0] - latitude, ((town[1] - longitude + 540.0) % 360.0 - 180.0) * per_lon)

    for town in sorted(_towns(), key=apart)[:3]:
        try:
            return zoneinfo.ZoneInfo(town[2])
        except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError):
            continue
    return None


class LocalClock:
    """Moves earlier moments to where the clock of a place would put them today."""

    def __init__(self, latitude: float, longitude: float, now: float, days: int) -> None:
        self._zone = _zone_at(round(latitude, 1), round(longitude, 1))
        self._today = self._offset(now)
        self._known: dict[int, float] = {}
        self._changed = any(self._offset(now - day * 86400.0) != self._today for day in range(1, days + 1))

    def _offset(self, at: float) -> float:
        if self._zone is None:
            return 0.0
        offset = datetime.fromtimestamp(at, self._zone).utcoffset()
        return offset.total_seconds() if offset is not None else 0.0

    def shift(self, at: float) -> float:
        """Seconds to add to that moment to compare it with today."""
        if not self._changed:
            return 0.0
        step = int(at // _STEP_S)
        if step not in self._known:
            self._known[step] = self._offset(step * _STEP_S) - self._today
        return self._known[step]
