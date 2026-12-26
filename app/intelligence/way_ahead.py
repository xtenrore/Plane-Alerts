"""The way ahead of an aircraft in equal steps of time, shared by everybody who watches it.

It is worked out only as far as somebody asks, and kept as plain numbers together with what every distance needs.
Both are the results of ``trajectory.project_point``, ``speed_after_altitude_change`` and ``haversine_km`` to the last
bit. The loops are written out because they are most of the work of the alert round.
"""
from __future__ import annotations

from array import array
from collections.abc import Sequence
import math
from typing import Any, Iterable

from app.intelligence import trajectory as t

_DIAMETER_KM = 2.0 * t.EARTH_RADIUS_KM
_HIGHEST_M = 15500.0


class WayAhead:
    """``midpoint`` uses speed and heading of the middle of each step for the whole step, otherwise those of its start."""

    __slots__ = (
        "latitudes", "longitudes", "altitudes", "headings", "has_altitude", "_phi", "_cos_phi",
        "_speed", "_vertical_rate", "_turn", "_accel", "_step_s", "_most", "_midpoint",
    )

    def __init__(
        self, latest: t.HistorySample, *, speed_kts: float | None, heading_deg: float | None, vertical_rate_mps: float, turn_rate_deg_s: float,
        acceleration_kts_s: float, max_horizon_s: int, step_s: int, midpoint: bool,
    ) -> None:
        self.latitudes, self.longitudes, self.altitudes, self.headings = array("d"), array("d"), array("d"), array("d")
        self._phi, self._cos_phi = array("d"), array("d")
        self.has_altitude = latest.altitude_m is not None
        self._vertical_rate, self._turn, self._accel = vertical_rate_mps, turn_rate_deg_s, acceleration_kts_s
        self._step_s, self._midpoint = step_s, midpoint
        self._most = max_horizon_s // step_s + 1
        if speed_kts is None or heading_deg is None or speed_kts < 20:
            self._most, self._speed = 0, 0.0
            return
        self._speed = float(speed_kts)
        self.latitudes.append(latest.latitude)
        self.longitudes.append(latest.longitude)
        self.headings.append(float(heading_deg) % 360.0)
        if self.has_altitude:
            self.altitudes.append(latest.altitude_m)
        phi = math.radians(self.latitudes[0])
        self._phi.append(phi)
        self._cos_phi.append(math.cos(phi))

    def reach(self, count: int) -> int:
        """Work out the first ``count`` points if they are not there yet. Returns how many there are, at most ``count``."""
        count = min(count, self._most)
        have = len(self.latitudes)
        if have >= count:
            return count
        sin, cos, asin, atan2, radians, degrees, sqrt = math.sin, math.cos, math.asin, math.atan2, math.radians, math.degrees, math.sqrt
        step_s, turn, accel, vertical_rate, midpoint = self._step_s, self._turn, self._accel, self._vertical_rate, self._midpoint
        latitudes, longitudes, altitudes, headings, phis, cosines = [], [], [], [], [], []
        latitude, longitude, heading, speed = self.latitudes[-1], self.longitudes[-1], self.headings[-1], self._speed
        phi, cos_phi = self._phi[-1], self._cos_phi[-1]
        altitude = self.altitudes[-1] if self.has_altitude else None
        changes_height = altitude is not None and (vertical_rate != 0.0 or altitude > _HIGHEST_M)
        density = t._relative_air_density(altitude) if changes_height else 0.0
        b_known = d_known = math.nan
        for k in range(have, count):
            before = (k - 1) * step_s
            move_speed, move_heading = speed, heading
            if accel and before < t._ACCEL_DECAY_S:
                faster = max(20.0, speed + accel * (1.0 - before / t._ACCEL_DECAY_S) * step_s)
                move_speed = (speed + faster) / 2.0 if midpoint else faster
                speed = faster
            if turn and before < t._TURN_DECAY_S:
                next_heading = (heading + turn * (1.0 - before / t._TURN_DECAY_S) * step_s) % 360.0
                if midpoint:
                    move_heading = (heading + 0.5 * t._angle_delta(next_heading, heading)) % 360.0
                heading = next_heading

            distance_km = move_speed * t.KNOTS_TO_KM_S * step_s
            if move_heading != b_known:
                b_known, b = move_heading, radians(move_heading)
                sin_b, cos_b = sin(b), cos(b)
            if distance_km != d_known:
                d_known, d = distance_km, distance_km / t.EARTH_RADIUS_KM
                sin_d, cos_d = sin(d), cos(d)
            sin_phi = sin(phi)
            sin_p2 = sin_phi * cos_d + cos_phi * sin_d * cos_b
            p2 = asin(sin_p2 if -1.0 <= sin_p2 <= 1.0 else max(-1.0, min(1.0, sin_p2)))
            longitude = (degrees(radians(longitude) + atan2(sin_b * sin_d * cos_phi, cos_d - sin_phi * sin(p2))) + 540.0) % 360.0 - 180.0
            latitude = degrees(p2)
            phi = radians(latitude)
            cos_phi = cos(phi)

            if changes_height:
                higher = altitude + vertical_rate * max(0.0, 1.0 - before / t._VR_DECAY_S) * step_s
                if vertical_rate < 0:
                    higher = higher if higher > 0.0 else 0.0
                elif higher > _HIGHEST_M:
                    higher = _HIGHEST_M
                if higher != altitude:
                    there = (1.0 - 2.25577e-5 * (higher if 0.0 <= higher <= 11000.0 else t._clamp(higher, 0.0, 11000.0))) ** 4.2559
                    speed = max(20.0, speed * sqrt(density / there))
                    altitude, density = higher, there
            latitudes.append(latitude)
            longitudes.append(longitude)
            headings.append(heading)
            phis.append(phi)
            cosines.append(cos_phi)
            altitudes.append(altitude)
        self.latitudes.extend(latitudes)
        self.longitudes.extend(longitudes)
        self.headings.extend(headings)
        self._phi.extend(phis)
        self._cos_phi.extend(cosines)
        if altitude is not None:
            self.altitudes.extend(altitudes)
        self._speed = speed
        return count

    def distances_km(self, latitude: float, longitude: float, count: int) -> list[float]:
        """How far the first ``count`` points are from a place."""
        count = self.reach(count)
        phi, sin, sqrt, atan2, radians = math.radians(latitude), math.sin, math.sqrt, math.atan2, math.radians
        cos_phi = math.cos(phi)
        return [
            _DIAMETER_KM * atan2(sqrt(a), sqrt(1.0 - a if a <= 1.0 else 0.0))
            for phi_1, cos_phi_1, longitude_1 in zip(self._phi[:count], self._cos_phi[:count], self.longitudes[:count])
            for a in (sin((phi - phi_1) / 2) ** 2 + cos_phi_1 * cos_phi * sin(radians(longitude - longitude_1) / 2) ** 2,)
        ]


class PathAhead(Sequence):
    """The path of a forecast: points in time order, made when somebody looks at them. For most aircraft nobody does."""

    __slots__ = ("_columns", "_first", "_points")

    def __init__(self, columns: Iterable[Sequence[Any]], first: t.ProjectedPoint | None = None) -> None:
        """``columns`` hold the fields of ``ProjectedPoint`` in their order, ``first`` comes before them."""
        self._columns, self._first = tuple(columns), first
        self._points: list[t.ProjectedPoint] | None = None

    def _all(self) -> list[t.ProjectedPoint]:
        if self._points is None:
            points = list(map(t.ProjectedPoint, *self._columns))
            self._points = points if self._first is None else [self._first, *points]
            self._columns = ()
        return self._points

    def __len__(self) -> int:
        return len(self._columns[0]) + (self._first is not None) if self._points is None else len(self._points)

    def __getitem__(self, index: Any) -> Any:
        return self._all()[index]

    def __iter__(self) -> Any:
        return iter(self._all())

    def __eq__(self, other: object) -> bool:
        return isinstance(other, (list, PathAhead)) and self._all() == list(other)

    def __repr__(self) -> str:
        return repr(self._all())
