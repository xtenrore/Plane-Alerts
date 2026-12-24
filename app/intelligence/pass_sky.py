"""Light and weather for one pass, in plain words for the flight details page.

The light follows from the place and the moment, so it is known for any pass.
The weather is a current observation, so it is only given for passes close to now.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from .solar_conditions import CIVIL_TWILIGHT_DEG, SUNSET_HORIZON_DEG, solar_elevation_deg
from .weather_visibility_v61 import (
    CellSkySnapshot,
    evaluate_spotting_sky_advisory,
    get_cell_sky_snapshot,
)

WEATHER_MAX_AGE = timedelta(minutes=20)
WEATHER_MAX_AHEAD = timedelta(minutes=65)

_WEATHER_TEXT = {
    "Thunderstorm": "Thunderstorm",
    "Rain": "Rain",
    "Snow": "Snow",
    "Fog": "Fog",
    "Below Ceiling": "Cloudy, but it flies below the clouds",
    "Overcast": "Cloudy",
    "Partly Cloudy": "Partly cloudy",
    "Mostly Clear": "Mostly clear",
    "Clear": "Clear sky",
}


def light_at(latitude: float, longitude: float, when: datetime) -> tuple[str, bool]:
    """Return the light in words and whether it is too dark to make out an aircraft."""
    elevation = solar_elevation_deg(latitude, longitude, when)
    if elevation >= SUNSET_HORIZON_DEG:
        return "Daylight", False
    rising = solar_elevation_deg(latitude, longitude, when + timedelta(minutes=10)) > elevation
    return ("Before sunrise" if rising else "After sunset"), elevation < CIVIL_TWILIGHT_DEG


def weather_text(
    sky: CellSkySnapshot, *, latitude: float, longitude: float, altitude_ft: float | None
) -> str:
    """Return the weather in words, or an empty string when no source answered."""
    advisory = evaluate_spotting_sky_advisory(
        sky=sky,
        aircraft_altitude_m=altitude_ft * 0.3048 if altitude_ft is not None else None,
        prediction=None,
        observer_lat=latitude,
        observer_lon=longitude,
    )
    if advisory.visibility_probability_pct is None:
        return ""
    return _WEATHER_TEXT.get(advisory.condition_label, "")


async def describe_pass_sky(
    latitude: float,
    longitude: float,
    when: datetime,
    *,
    altitude_ft: float | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    current = now or datetime.now(timezone.utc)
    light, dark = light_at(latitude, longitude, when)
    weather = ""
    if -WEATHER_MAX_AGE <= when - current <= WEATHER_MAX_AHEAD:
        weather = weather_text(
            await get_cell_sky_snapshot(latitude, longitude),
            latitude=latitude,
            longitude=longitude,
            altitude_ft=altitude_ft,
        )
    return {"light": light, "dark": dark, "weather": weather}
