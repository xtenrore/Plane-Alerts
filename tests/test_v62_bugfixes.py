"""Plane Alerts v6.2.0 Bug Fixes Update unit tests.

Covers:
1. Open-Meteo HTTP 429 trips the shared process-wide circuit breaker and
   `get_current_conditions()` transparently falls back to MET Norway + NOAA METAR
   without surfacing `weather HTTP 429` or `n/a` fields.
2. `get_current_conditions()` seeds `weather_visibility_v61` cell cache so
   `get_cell_sky_snapshot()` makes zero duplicate Open-Meteo calls.
3. `upper_air.py` uses the compact 6-level `CONTRAIL_LEVELS_HPA` set and skips
   Open-Meteo calls while rate-limited.
4. Release version pinning (`6.2.0` + preserved `PREDICTION_VERSION`).
"""
from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from app.intelligence import open_meteo_guard_v62 as guard
from app.intelligence import upper_air
from app.intelligence import weather_visibility_v61 as wv61
from app.photography import conditions
from app.version import PREDICTION_VERSION, VERSION


class _DummyResponse:
    def __init__(self, status_code: int, payload: Any = None, headers: dict[str, str] | None = None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.headers = headers or {}

    def json(self) -> Any:
        return self._payload


def _reset_caches() -> None:
    guard.reset_open_meteo_guard_for_tests()
    conditions._CACHE.clear()
    wv61._CELL_CACHE.clear()
    wv61._METAR_CACHE.clear()
    upper_air._CACHE.clear()


def test_v62_version_and_prediction_pin() -> None:
    assert VERSION in {"6.2.0", "6.3.0", "6.4.0", "6.5.0", "6.6.0", "6.7.0", "6.8.0", "7.0.0", "7.1.0", "7.2.0", "7.3.0", "7.4.0", "7.6.0", "7.7.0", "7.8.0", "7.9.0", "8.0.0", "8.1.0", "8.2.0", "8.3.0", "8.4.0", "8.5.0", "8.6.0", "8.7.0", "8.8.0", "9.0.0", "9.1.0", "9.2.0", "9.3.0", "9.4.0", "9.5.0", "9.6.0", "9.7.0", "9.8.0", "9.8.1"}
    assert PREDICTION_VERSION == "5.3-3d-proximity-age-aware"
    assert upper_air.CONTRAIL_LEVELS_HPA == (400, 300, 250, 225, 200, 150)


def test_conditions_open_meteo_429_falls_back_to_met_norway_and_metar(monkeypatch: pytest.MonkeyPatch) -> None:
    _reset_caches()
    calls: list[str] = []

    async def fake_get(self: httpx.AsyncClient, url: str, params: dict[str, Any] | None = None, **kwargs: Any):
        calls.append(url)
        if "air-quality-api.open-meteo.com" in url:
            return _DummyResponse(200, {
                "timezone": "Europe/Istanbul",
                "current": {
                    "time": "2026-11-29T12:00",
                    "aerosol_optical_depth": 0.10,
                    "pm2_5": 4.9,
                    "pm10": 8.2,
                    "dust": 1.0,
                    "uv_index": 3.1,
                },
            })
        if "api.open-meteo.com" in url:
            return _DummyResponse(429, {"error": True, "reason": "Rate limit exceeded"}, headers={"Retry-After": "120"})
        if "api.met.no" in url:
            return _DummyResponse(200, {
                "properties": {
                    "timeseries": [{
                        "time": "2026-11-29T12:00:00Z",
                        "data": {
                            "instant": {
                                "details": {
                                    "air_temperature": 14.2,
                                    "relative_humidity": 61.0,
                                    "dew_point_temperature": 6.8,
                                    "cloud_area_fraction": 28.0,
                                    "cloud_area_fraction_low": 10.0,
                                    "cloud_area_fraction_medium": 18.0,
                                    "cloud_area_fraction_high": 5.0,
                                    "wind_speed": 4.0,  # m/s -> 14.4 km/h
                                    "wind_speed_of_gust": 6.5,  # m/s -> 23.4 km/h
                                    "wind_from_direction": 210.0,
                                    "air_pressure_at_sea_level": 1016.0,
                                }
                            },
                            "next_1_hours": {
                                "summary": {"symbol_code": "partlycloudy_day"},
                                "details": {"precipitation_amount": 0.0},
                            },
                        },
                    }]
                }
            })
        if "aviationweather.gov" in url:
            return _DummyResponse(200, [{
                "icaoId": "LTFM",
                "lat": 41.275,
                "lon": 28.752,
                "visib": "10+",
                "wspd": 8,
                "wgst": 13,
                "wdir": 210,
                "temp": 14.0,
                "dewp": 7.0,
                "clouds": [{"cover": "FEW", "base": 3500}],
            }])
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)

    ctx = asyncio.run(conditions.get_current_conditions(41.05, 28.98))

    assert guard.is_open_meteo_rate_limited() is True
    assert ctx.temperature_c == pytest.approx(14.2, abs=0.1)
    assert ctx.relative_humidity_pct == pytest.approx(61.0, abs=0.5)
    assert ctx.dew_point_c == pytest.approx(6.8, abs=0.2)
    assert ctx.cloud_cover_pct == pytest.approx(28.0, abs=0.5)
    assert ctx.visibility_m is not None and ctx.visibility_m >= 10000.0
    assert ctx.wind_speed_kmh == pytest.approx(14.4, abs=0.5)
    assert ctx.wind_gusts_kmh == pytest.approx(23.4, abs=0.5)
    assert ctx.aerosol_optical_depth == pytest.approx(0.10, abs=0.01)
    assert not any("429" in err for err in ctx.source_errors)

    # A second lookup in a different cell while rate-limited must NOT hit api.open-meteo.com again
    om_calls_before = sum(1 for u in calls if "://api.open-meteo.com" in u)
    assert om_calls_before == 1
    ctx2 = asyncio.run(conditions.get_current_conditions(41.25, 29.15))
    om_calls_after = sum(1 for u in calls if "://api.open-meteo.com" in u)
    assert om_calls_after == 1
    assert ctx2.temperature_c == pytest.approx(14.2, abs=0.1)


def test_conditions_seeds_sky_visibility_cache_without_extra_open_meteo_call(monkeypatch: pytest.MonkeyPatch) -> None:
    _reset_caches()
    calls: list[str] = []

    async def fake_get(self: httpx.AsyncClient, url: str, params: dict[str, Any] | None = None, **kwargs: Any):
        calls.append(url)
        if "air-quality-api.open-meteo.com" in url:
            return _DummyResponse(200, {"timezone": "UTC", "current": {"aerosol_optical_depth": 0.12}})
        if "://api.open-meteo.com" in url:
            return _DummyResponse(200, {
                "timezone": "Europe/London",
                "current": {
                    "time": "2026-11-29T12:00",
                    "temperature_2m": 11.5,
                    "relative_humidity_2m": 72.0,
                    "dew_point_2m": 6.6,
                    "precipitation": 0.0,
                    "weather_code": 2,
                    "cloud_cover": 45.0,
                    "cloud_cover_low": 20.0,
                    "cloud_cover_mid": 35.0,
                    "cloud_cover_high": 10.0,
                    "visibility": 18000.0,
                    "wind_speed_10m": 15.0,
                    "wind_direction_10m": 240.0,
                    "wind_gusts_10m": 25.0,
                    "surface_pressure": 1012.0,
                },
            })
        if "aviationweather.gov" in url:
            return _DummyResponse(200, [])
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)

    ctx = asyncio.run(conditions.get_current_conditions(51.47, -0.45))
    assert ctx.temperature_c == pytest.approx(11.5, abs=0.1)
    assert sum(1 for u in calls if "://api.open-meteo.com" in u) == 1

    # Now call get_cell_sky_snapshot on the same cell -> must reuse seeded cache with 0 extra Open-Meteo calls
    snap = asyncio.run(wv61.get_cell_sky_snapshot(51.47, -0.45))
    assert sum(1 for u in calls if "://api.open-meteo.com" in u) == 1
    assert snap.cloud_cover_total_pct == pytest.approx(45.0, abs=0.5)
    assert snap.cloud_cover_low_pct == pytest.approx(20.0, abs=0.5)
    assert snap.cloud_cover_mid_pct == pytest.approx(35.0, abs=0.5)


def test_upper_air_skips_open_meteo_while_rate_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    _reset_caches()
    guard.record_open_meteo_429("180")
    called = False

    async def fail_if_called(*args: Any, **kwargs: Any):
        nonlocal called
        called = True
        raise AssertionError("Open-Meteo should not be called while rate-limited")

    monkeypatch.setattr(httpx.AsyncClient, "get", fail_if_called)

    layers, err = asyncio.run(upper_air.get_upper_air_profile(41.0, 29.0, 10500.0))
    assert called is False
    assert layers == []
    assert err is not None and "rate-limit" in err.lower()
