"""Did a recorded flight end on a runway, or somewhere in the air?

A recording stops for two reasons. The flight landed: then it did not come any further. Or nobody received it any
more, or the day was over and the rest is in the next file: then nobody knows how it went on, and it must not count
as a flight that "stayed away".
"""
from __future__ import annotations

import math

from .anomaly_detector import airport_grid
from .geo_math import abs_angle_diff_deg, bearing_deg, haversine_km

_REACH_KM = 20.0
_ON_THE_FIELD_KM = 8.0  # from the middle of an airport to the far end of its runways
_OVER_THE_FENCE_KM = 4.0
_COURSE_DEG = 40.0
_CLIMBING_MPS = 1.5


def landing_place(
    latitude: float, longitude: float, altitude_m: float | None, course_deg: float | None, climb_mps: float | None = None,
    *, on_ground: bool = False,
) -> tuple[float, float] | None:
    """Where the flight touched down that was last seen here, or None when it ended in the air.

    Last seen on the final approach counts as landed: not above a normal glide path to a runway nearby, flying towards
    it and not climbing.
    """
    if on_ground:
        return latitude, longitude
    if climb_mps is not None and climb_mps >= _CLIMBING_MPS:
        return None
    grid = airport_grid()
    row, column = math.floor(latitude * 2.0), math.floor(longitude * 2.0)
    wide = _REACH_KM / (111.0 * max(0.05, math.cos(math.radians(latitude))))
    best: tuple[float, tuple[float, float]] | None = None
    for d_row in (-1, 0, 1):
        for d_column in range(-1 - int(wide * 2.0), 2 + int(wide * 2.0)):
            for _, lat, lon, elevation_ft, _ in grid.get((row + d_row, column + d_column), ()):
                if abs(lat - latitude) > 0.19 or abs(lon - longitude) > wide:
                    continue
                km = haversine_km(latitude, longitude, lat, lon)
                if km > _REACH_KM or (best is not None and km >= best[0]):
                    continue
                if altitude_m is None:  # no height at all is what a transponder sends on the ground
                    if km <= _ON_THE_FIELD_KM:
                        best = km, (latitude, longitude)
                    continue
                if altitude_m - elevation_ft * 0.3048 > 200.0 + 65.0 * km:  # a normal approach descends 52 m per km
                    continue
                if km > _OVER_THE_FENCE_KM and (
                    course_deg is None or abs_angle_diff_deg(course_deg, bearing_deg(latitude, longitude, lat, lon)) > _COURSE_DEG
                ):
                    continue
                best = km, (lat, lon)
    return best[1] if best else None
