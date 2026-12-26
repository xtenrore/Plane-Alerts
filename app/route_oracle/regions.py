"""The parts of the world a local archive keeps.

The day files hold the traffic of the whole world, far too much for one server. So only traffic that touches the
regions of the users is kept, and every stored day says which regions that were.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
from typing import Iterable

from .geo_math import bbox_for_radius, haversine_km


@dataclass(frozen=True, slots=True)
class Region:
    latitude: float
    longitude: float
    radius_km: float

    def is_home_of(self, latitude: float, longitude: float) -> bool:
        """Whether somebody here is far enough from the edge to find all the traffic that could reach them."""
        return haversine_km(self.latitude, self.longitude, latitude, longitude) <= 0.45 * self.radius_km


class Regions:
    """A fixed set of regions, with a quick answer whether a track touches one of them, however many there are."""

    def __init__(self, regions: Iterable[Region]) -> None:
        self.all = tuple(dict.fromkeys(regions))
        self._cells = frozenset(cell for region in self.all for cell in _whole_degrees(region))

    def touched_by(self, points: Iterable[tuple[float, float]]) -> bool:
        cells = self._cells
        return any((math.floor(lat), math.floor(lon) % 360) in cells for lat, lon in points)

    def home_of(self, latitude: float, longitude: float) -> Region | None:
        return next((region for region in self.all if region.is_home_of(latitude, longitude)), None)

    def as_text(self) -> str:
        return json.dumps([[r.latitude, r.longitude, r.radius_km] for r in self.all])

    @classmethod
    def from_text(cls, text: str) -> Regions | None:
        """None for a day that was not limited to regions."""
        try:
            return cls(Region(*map(float, row)) for row in json.loads(text)) if text else None
        except (TypeError, ValueError):
            return None


def _whole_degrees(region: Region) -> Iterable[tuple[int, int]]:
    south, north, west, east = bbox_for_radius(region.latitude, region.longitude, region.radius_km)
    for row in range(math.floor(south), math.floor(north) + 1):
        for column in range(math.floor(west), math.floor(east) + 1):
            yield row, column % 360
