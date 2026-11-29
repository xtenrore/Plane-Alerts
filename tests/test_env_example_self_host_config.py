"""Regression tests for loading `.env.example` directly in community self-hosting."""
from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.doctor_v49 import static_checks

ROOT = Path(__file__).resolve().parents[1]


def test_env_example_loads_cleanly_and_preserves_canonical_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """Copying `.env.example` to `.env` must never fail numeric parsing or blank out URLs."""
    monkeypatch.setenv("DATABASE_BACKEND", "sqlite")
    cfg = Settings(_env_file=str(ROOT / ".env.example"), telegram_bot_token="123456:test-token")

    assert cfg.poll_interval_seconds == 5
    assert cfg.default_radius_km == 15.0
    assert cfg.cooldown_minutes == 30
    assert cfg.local_adsb_timeout_seconds == 0.8
    assert cfg.local_adsb_max_position_age_seconds == 12.0
    assert cfg.adsb_lol_base_url == "https://api.adsb.lol/v2"
    assert cfg.airplanes_live_base_url == "https://api.airplanes.live/v2"
    assert cfg.open_meteo_forecast_url == "https://api.open-meteo.com/v1/forecast"
    assert cfg.open_meteo_elevation_url == "https://api.open-meteo.com/v1/elevation"
    assert cfg.plane_diagnostics_v6_enabled is True
    assert cfg.plane_diagnostics_v6_max_records == 2048
    assert cfg.admin_telegram_id is None
    assert cfg.local_adsb_url == ""

    checks = static_checks(cfg)
    assert not any(c.status == "fail" for c in checks)


def test_invalid_non_blank_env_values_still_raise_validation_error() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, poll_interval_seconds="not-an-int")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        Settings(_env_file=None, default_radius_km="9999")  # type: ignore[arg-type]
