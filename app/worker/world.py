"""OpenSky's picture of the whole world, taken once for everybody.

It costs the same however many people use it. A position in it can be a minute and a half old, and one in seven is much
older because the aircraft was last heard long ago. So every use says how old a position may be, and nothing in here is
ever treated as if it had been measured just now.
"""
from __future__ import annotations

from collections import defaultdict
import math
import time
from typing import Any

FRESH_S = 150.0  # one pull may fail before the picture counts as gone
OLDEST_POSITION_S = 60.0  # when the picture is taken; what is older is left out
_CELL = 2.0


class World:
    def __init__(self) -> None:
        self.taken_at = -math.inf  # wall clock
        self.count = 0
        self._cells: dict[tuple[int, int], list[Any]] = {}

    def take(self, rows: list[Any], now: float) -> None:
        cells: dict[tuple[int, int], list[Any]] = defaultdict(list)
        count = 0
        for ac in rows:
            if ac.has_position and ac.on_ground is not True and ac.timestamp is not None and now - float(ac.timestamp) <= OLDEST_POSITION_S:
                cells[math.floor(ac.latitude / _CELL), math.floor(ac.longitude / _CELL)].append(ac)
                count += 1
        if count:  # an answer without a single aircraft is a fault of the source, not an empty sky
            self.taken_at, self.count, self._cells = now, count, dict(cells)

    def age_s(self, now: float | None = None) -> float:
        return (time.time() if now is None else now) - self.taken_at

    def is_fresh(self, now: float | None = None) -> bool:
        return self.age_s(now) <= FRESH_S

    def near(self, latitude: float, longitude: float, reach_km: float) -> list[Any]:
        """Aircraft in the cells around a place, as they were reported. A few are a little outside."""
        up = reach_km / 111.2
        across = 180.0 if abs(latitude) + up >= 89.0 else min(180.0, up / math.cos(math.radians(abs(latitude) + up)))
        rows = range(math.floor((latitude - up) / _CELL), math.floor((latitude + up) / _CELL) + 1)
        first, last = math.floor((longitude - across) / _CELL), math.floor((longitude + across) / _CELL)
        # Around the date line the numbers start again.
        columns = {(column + 90) % 180 - 90 for column in range(first, min(last, first + 179) + 1)}
        return [ac for row in rows for column in columns for ac in self._cells.get((row, column), ())]


world = World()
