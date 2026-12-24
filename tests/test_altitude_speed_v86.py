"""Arrival times must allow for aircraft slowing down on the way down."""
from __future__ import annotations

import pytest

from app.intelligence import midpoint_scale_v53
from app.intelligence.trajectory import KNOTS_TO_KM_S, HistorySample, haversine_km, project_point, speed_after_altitude_change

PLACES = [(51.4706, -0.4619), (-33.9461, 151.1772), (40.6398, -73.7789)]


def test_speed_follows_the_standard_atmosphere():
    assert speed_after_altitude_change(400.0, 5000.0, 5000.0) == pytest.approx(400.0)
    # 280 kt indicated is about 437 kt true at 30,000 ft and 326 kt at 10,000 ft (compressibility aside).
    assert speed_after_altitude_change(280.0, 0.0, 3048.0) == pytest.approx(326.0, abs=2.0)
    assert speed_after_altitude_change(speed_after_altitude_change(300.0, 0.0, 9000.0), 9000.0, 0.0) == pytest.approx(300.0)


def _samples(place, vertical_rate):
    out = []
    for i in range(8):
        lat, lon = project_point(place[0], place[1], 420.0 * KNOTS_TO_KM_S * 5 * i, 70.0)
        out.append(HistorySample(1000.0 + 5 * i, lat, lon, 7000.0 + vertical_rate * 5 * i, 420.0, 70.0, vertical_rate, 0.5))
    return out


@pytest.mark.parametrize("place", PLACES)
def test_the_projection_shortens_descents_and_lengthens_climbs(place):
    distance = {}
    for rate in (-9.0, 0.0, 9.0):
        path = midpoint_scale_v53.shared_midpoint_motion(
            _samples(place, rate), speed_kts=420.0, heading_deg=70.0, acceleration_kts_s=0.0, turn_rate_deg_s=0.0, max_horizon_s=420
        )
        distance[rate] = haversine_km(path[0].latitude, path[0].longitude, path[-1].latitude, path[-1].longitude)
    assert distance[0.0] == pytest.approx(420.0 * KNOTS_TO_KM_S * 420, rel=0.001)
    assert distance[-9.0] < 0.95 * distance[0.0] < distance[0.0] < distance[9.0]


@pytest.mark.parametrize("place", PLACES)
def test_unknown_altitude_changes_nothing(place):
    samples = [HistorySample(s.timestamp, s.latitude, s.longitude, None, 420.0, 70.0, -9.0, 0.5) for s in _samples(place, 0.0)]
    path = midpoint_scale_v53.shared_midpoint_motion(
        samples, speed_kts=420.0, heading_deg=70.0, acceleration_kts_s=0.0, turn_rate_deg_s=0.0, max_horizon_s=300
    )
    assert haversine_km(path[0].latitude, path[0].longitude, path[-1].latitude, path[-1].longitude) == pytest.approx(420.0 * KNOTS_TO_KM_S * 300, rel=0.001)
