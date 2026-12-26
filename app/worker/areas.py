"""Which circles cover everybody?

One question to a flight-data source covers up to 250 nautical miles, and questions are what we have
least of. So people near each other share a circle. A circle keeps its key, and with it its picture and
its timers, while people join, leave or move a little.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import itertools
import logging
import math
from typing import Any, Iterable

from app.aircraft.filtering import filter_of
from app.config import settings

logger = logging.getLogger(__name__)

MAX_RADIUS_NM = 250
# This wide a circle also serves the Next 60 pages of its people, and a wider answer costs no extra question.
COMFORT_NM = 190
WATCH_KM = 120.0  # an aircraft matters this far outside the alert radius: eight minutes of flight at cruise speed

_KM_PER_NM = 1.852
_EARTH_KM = 6371.0
_LIMIT_KM = MAX_RADIUS_NM * _KM_PER_NM - 6.0  # the centre is rounded, see _circle

Vector = tuple[float, float, float]


@dataclass(frozen=True, slots=True)
class Place:
    """Where one user is, and how far out aircraft matter to them."""

    latitude: float
    longitude: float
    reach_km: float
    vector: Vector


@dataclass(slots=True)
class Area:
    key: str
    users: list[dict[str, Any]]
    latitude: float
    longitude: float
    radius_nm: int
    incomplete: bool = field(default=True, compare=False)  # somebody is here whom the last picture does not cover


def to_vector(latitude: float, longitude: float) -> Vector:
    p, l = math.radians(latitude), math.radians(longitude)
    return math.cos(p) * math.cos(l), math.cos(p) * math.sin(l), math.sin(p)


def _apart_km(a: Vector, b: Vector) -> float:
    return _EARTH_KM * math.acos(max(-1.0, min(1.0, a[0] * b[0] + a[1] * b[1] + a[2] * b[2])))


def place_of(user: dict[str, Any]) -> Place:
    location = user["location"]
    latitude, longitude = float(location["latitude"]), float(location["longitude"])
    radius = filter_of(user).widest_radius_km(float(location.get("radius_km", settings.default_radius_km)))
    if not (abs(latitude) <= 90.0 and abs(longitude) <= 180.0 and 0.0 <= radius < math.inf):
        raise ValueError("no such place")
    return Place(latitude, longitude, radius + WATCH_KM, to_vector(latitude, longitude))


def _towards(a: Vector, b: Vector, km: float) -> Vector:
    """The point that many kilometres from a on the way to b."""
    apart = _apart_km(a, b)
    if apart < 1e-6:
        return a
    part = min(1.0, km / apart)
    x, y, z = (a[i] + part * (b[i] - a[i]) for i in range(3))
    length = math.sqrt(x * x + y * y + z * z) or 1.0
    return x / length, y / length, z / length


def _enclosing(places: Iterable[Place]) -> tuple[Vector, float]:
    """The smallest circle around all places with their reach, or nearly. Works across the date line and at the poles."""
    widest: dict[tuple[float, float], Place] = {}
    for place in places:  # many people live in the same town; the one with the widest reach stands for all
        spot = (round(place.latitude, 2), round(place.longitude, 2))
        if spot not in widest or place.reach_km > widest[spot].reach_km:
            widest[spot] = place
    spots = list(widest.values())

    def farthest(centre: Vector) -> tuple[float, Place]:
        return max(((_apart_km(centre, p.vector) + p.reach_km, p) for p in spots), key=lambda row: row[0])

    one = farthest(spots[0].vector)[1]
    other = farthest(one.vector)[1]
    # The circle around the two outermost places, then small steps towards whoever still sticks out.
    centre = _towards(one.vector, other.vector, max(0.0, (_apart_km(one.vector, other.vector) + other.reach_km - one.reach_km) / 2.0))
    best = (farthest(centre)[0], centre)
    for step in range(4, 40 if len(spots) > 2 else 4):
        km, far = farthest(centre)
        centre = _towards(centre, far.vector, km / (step + 1.0))
        best = min(best, (farthest(centre)[0], centre))
    return best[1], best[0]


@dataclass(slots=True)
class _Circle:
    latitude: float
    longitude: float
    vector: Vector
    radius_nm: int

    def covers(self, place: Place) -> bool:
        return _apart_km(self.vector, place.vector) + place.reach_km <= self.radius_nm * _KM_PER_NM


def _circle(places: list[Place]) -> _Circle | None:
    """The circle to ask for, or None when one question cannot cover all of these places."""
    centre, km = _enclosing(places)
    if km > _LIMIT_KM:
        return None
    # The centre of a circle around one person is their home, so nobody gets to see it: it moves to the nearest
    # whole degree as long as the circle still covers everybody, and never comes closer than some ten kilometres.
    exact = math.degrees(math.asin(max(-1.0, min(1.0, centre[2])))), math.degrees(math.atan2(centre[1], centre[0]))
    for grid in (1.0, 0.5, 0.1):
        latitude, longitude = (round(round(value / grid) * grid, 1) for value in exact)
        vector = to_vector(latitude, longitude)
        need_nm = math.ceil(max(_apart_km(vector, p.vector) + p.reach_km for p in places) / _KM_PER_NM)
        if need_nm <= COMFORT_NM:
            break
    return _Circle(latitude, longitude, vector, max(COMFORT_NM, need_nm)) if need_nm <= MAX_RADIUS_NM else None


class AreaMap:
    """The areas of the moment. ``update`` is called with everybody who is being watched, as often as you like."""

    def __init__(self) -> None:
        self._numbers = itertools.count(1)
        self._circles: dict[str, _Circle] = {}
        self._members: dict[str, dict[int, Place]] = {}
        self._area_of: dict[int, str] = {}
        self._unreadable: set[int] = set()
        self.places: dict[int, Place] = {}
        self.areas: dict[str, Area] = {}

    def area_of(self, user_id: int) -> str | None:
        return self._area_of.get(user_id)

    def _read_places(self, users: dict[int, dict[str, Any]]) -> dict[int, Place]:
        places = {}
        for uid, user in users.items():
            try:
                places[uid] = place_of(user)
                self._unreadable.discard(uid)
            except Exception:  # one broken profile must not stop everybody else's alerts
                if uid not in self._unreadable:
                    self._unreadable.add(uid)
                    logger.exception("user_without_a_usable_place user=%s", uid)
        return places

    def update(self, users: list[dict[str, Any]]) -> list[Area]:
        by_id = {int(user["user_id"]): user for user in users}
        self.places = places = self._read_places(by_id)
        touched = self._let_go(places)
        for uid in sorted(places.keys() - self._area_of.keys(), key=lambda uid: (places[uid].latitude, places[uid].longitude, uid)):
            touched.add(self._settle(uid, places[uid]))
        for key in sorted(touched & self._members.keys()):
            self._join_neighbours(key)
        for key, members in self._members.items():
            area, circle, people = self.areas.get(key), self._circles[key], [by_id[uid] for uid in members]
            if area is None:
                self.areas[key] = Area(key, people, circle.latitude, circle.longitude, circle.radius_nm)
                continue
            area.users = people
            if (area.latitude, area.longitude, area.radius_nm) != (circle.latitude, circle.longitude, circle.radius_nm):
                area.latitude, area.longitude, area.radius_nm, area.incomplete = circle.latitude, circle.longitude, circle.radius_nm, True
        for key in self.areas.keys() - self._members.keys():
            del self.areas[key]
        return list(self.areas.values())

    def _let_go(self, places: dict[int, Place]) -> set[str]:
        """Forget who has left or moved out of their circle. Returns the areas where something changed."""
        touched = set()
        for uid, key in list(self._area_of.items()):
            place, members = places.get(uid), self._members[key]
            if place is not None and (place == members[uid] or self._circles[key].covers(place)):
                members[uid] = place
                continue
            touched.add(key)
            del members[uid], self._area_of[uid]
            if not members:
                del self._members[key], self._circles[key]
        return touched

    def _settle(self, uid: int, place: Place) -> str:
        """Put one user where the circle has to change least, or into a new area."""
        near = []
        for key, circle in self._circles.items():
            if abs(circle.latitude - place.latitude) > _LIMIT_KM / 50.0:
                continue
            apart = _apart_km(circle.vector, place.vector)
            if apart + place.reach_km <= circle.radius_nm * _KM_PER_NM:
                near.append((0.0, apart, key))
            elif apart <= 2.0 * _LIMIT_KM:
                near.append((1.0, apart, key))
        for grows, _, key in sorted(near)[:8]:
            circle = _circle([*self._members[key].values(), place]) if grows else self._circles[key]
            if circle is not None:
                self._circles[key] = circle
                self._members[key][uid] = place
                self._area_of[uid] = key
                return key
        key = f"area-{next(self._numbers)}"
        circle = _circle([place])
        if circle is None:  # a reach beyond any question: ask for as much as there is
            circle = _Circle(round(place.latitude, 1), round(place.longitude, 1), place.vector, MAX_RADIUS_NM)
        self._circles[key], self._members[key], self._area_of[uid] = circle, {uid: place}, key
        return key

    def _join_neighbours(self, key: str) -> None:
        """Two areas become one as soon as one circle can cover both."""
        for other in sorted(self._members.keys() - {key}, key=lambda k: _apart_km(self._circles[k].vector, self._circles[key].vector)):
            if _apart_km(self._circles[other].vector, self._circles[key].vector) > 2.0 * _LIMIT_KM:
                return
            circle = _circle([*self._members[key].values(), *self._members[other].values()])
            if circle is None:
                continue
            keep, drop = (key, other) if len(self._members[key]) >= len(self._members[other]) else (other, key)
            self._circles[keep] = circle
            self._members[keep].update(self._members.pop(drop))
            del self._circles[drop]
            self._area_of.update(dict.fromkeys(self._members[keep], keep))
            self._join_neighbours(keep)
            return
