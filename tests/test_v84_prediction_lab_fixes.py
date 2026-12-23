"""Regression tests for Plane Alerts v8.4.0 Prediction Lab verified fixes."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.bot.next60 import _tracker_url, render_next60_native
from app.intelligence.lifecycle import (
    INITIAL_ALERT_CLIMBING_COMMIT_ETA_S,
    INITIAL_ALERT_DESCENDING_COMMIT_ETA_S,
)
from app.prediction_lab_audit import audit_work


def test_next60_tracker_url_suppresses_callsign_only_shadow_links():
    # Historical / seasonal / route_oracle_cadence without ICAO24 must NOT emit a
    # global ?find_callsign= link that can jump a Turkey observer to a US flight.
    for source in ("history", "seasonal_pattern", "route_oracle_cadence"):
        assert _tracker_url({"callsign": "THY123", "source": source}) is None

    # Any row with a valid 6-hex ICAO24 keeps an exact adsb.fi link.
    url_icao = _tracker_url({"callsign": "THY123", "aircraft_icao24": "4ba9f5", "source": "history"})
    assert url_icao == "https://globe.adsb.fi/?icao=4ba9f5"

    # Live/departure/arrival/route_oracle rows may link by callsign if ICAO24 is absent.
    for source in ("live", "departure", "arrival", "route_oracle"):
        url_live = _tracker_url({"callsign": "THY123", "source": source})
        assert url_live == "https://globe.adsb.fi/?find_callsign=THY123"

    # Native renderer omits the adsb.fi button for shadow rows without ICAO24.
    now = datetime.now(timezone.utc)
    _, markup = render_next60_native(now, [{
        "callsign": "THY123",
        "aircraft_type": "B738",
        "predicted_cpa_at": now + timedelta(minutes=20),
        "predicted_closest_km": 4.2,
        "confidence": "Low",
        "source": "seasonal_pattern",
        "historical_days": 4,
    }])
    assert markup is not None
    buttons = [btn for row in markup.inline_keyboard for btn in row]
    assert not any((btn.url or "").startswith("https://globe.adsb.fi") for btn in buttons)


def test_prediction_lab_audit_timeout_hardened():
    assert audit_work.timeout >= 10.0


def test_terminal_commitment_horizons_preserve_v81_lead_time():
    assert INITIAL_ALERT_DESCENDING_COMMIT_ETA_S == 150.0
    assert INITIAL_ALERT_CLIMBING_COMMIT_ETA_S == 120.0
