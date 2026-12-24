from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from app.intelligence import pass_sky
from app.intelligence.weather_visibility_v61 import CellSkySnapshot, CloudLayerCeiling, MetarObservation

LONDON = (51.5, -0.1)


def utc(*a: int) -> datetime:
    return datetime(*a, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("place", "when", "light", "dark"),
    [
        (LONDON, utc(2026, 6, 21, 12), "Daylight", False),
        (LONDON, utc(2026, 12, 21, 16, 5), "After sunset", False),
        (LONDON, utc(2026, 12, 21, 20), "After sunset", True),
        (LONDON, utc(2026, 12, 21, 5), "Before sunrise", True),
        (LONDON, utc(2026, 12, 21, 7, 50), "Before sunrise", False),
        ((-33.9, 151.2), utc(2026, 12, 21, 1), "Daylight", False),
        ((35.7, 139.7), utc(2026, 12, 21, 12), "After sunset", True),
    ],
)
def test_light_follows_the_sun_at_the_place(place, when, light, dark):
    assert pass_sky.light_at(*place, when) == (light, dark)


@pytest.mark.parametrize(
    ("sky", "altitude_ft", "text"),
    [
        (CellSkySnapshot(), 9000, ""),
        (CellSkySnapshot(weather_code=61, cloud_cover_total_pct=100), 9000, "Rain"),
        (CellSkySnapshot(weather_code=95), 9000, "Thunderstorm"),
        (CellSkySnapshot(weather_code=73), 9000, "Snow"),
        (CellSkySnapshot(weather_code=0, cloud_cover_total_pct=0, cloud_cover_low_pct=0), 9000, "Clear sky"),
        (CellSkySnapshot(weather_code=3, cloud_cover_total_pct=100, cloud_cover_low_pct=100), 20000, "Cloudy"),
        (
            CellSkySnapshot(
                weather_code=3,
                cloud_cover_total_pct=100,
                metar=MetarObservation("EGLL", clouds=[CloudLayerCeiling("OVC", 12000, 0.96)], lowest_ceiling_ft=12000),
            ),
            4000,
            "Cloudy, but it flies below the clouds",
        ),
    ],
)
def test_weather_in_words(sky, altitude_ft, text):
    assert pass_sky.weather_text(sky, latitude=51.5, longitude=-0.1, altitude_ft=altitude_ft) == text


def test_current_weather_is_only_used_for_passes_close_to_now(monkeypatch):
    calls = []

    async def snapshot(lat, lon):
        calls.append((lat, lon))
        return CellSkySnapshot(weather_code=61)

    monkeypatch.setattr(pass_sky, "get_cell_sky_snapshot", snapshot)
    now = utc(2026, 12, 21, 20)

    def ask(minutes):
        return asyncio.run(pass_sky.describe_pass_sky(*LONDON, now + timedelta(minutes=minutes), now=now))

    assert ask(5) == {"light": "After sunset", "dark": True, "weather": "Rain"}
    assert ask(55)["weather"] == "Rain" and ask(-10)["weather"] == "Rain"
    assert len(calls) == 3
    assert ask(-60 * 24)["weather"] == "" and ask(180)["weather"] == ""
    assert len(calls) == 3
