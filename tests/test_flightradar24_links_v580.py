from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.bot.flight_links import FLIGHTRADAR24_DATA_URL, adsb_fi_url, flightradar24_url
from app.bot.messages import aircraft_alert_message
from app.bot.next60 import render_next60_native
from app.photography.keyboards import notification_actions_keyboard


def test_icao_builds_direct_adsb_fi_globe_url() -> None:
    assert adsb_fi_url(callsign="BKI301", icao24="C083BD") == "https://globe.adsb.fi/?icao=c083bd"
    assert adsb_fi_url(callsign="4BB0E6", icao24="4bb0e6") == "https://globe.adsb.fi/?icao=4bb0e6"
    assert adsb_fi_url(icao24="4bb0e6") == "https://globe.adsb.fi/?icao=4bb0e6"


def test_callsign_only_falls_back_to_adsb_fi_callsign_search() -> None:
    assert adsb_fi_url(callsign=" thy 2se ", icao24="") == "https://globe.adsb.fi/?find_callsign=THY2SE"
    assert adsb_fi_url(callsign="", icao24="not-hex") is None
    # Legacy helper still works if directly referenced
    assert flightradar24_url(icao24="4bb0e6") == FLIGHTRADAR24_DATA_URL


def test_notification_keyboard_uses_adsb_fi_icao_deep_link() -> None:
    keyboard = notification_actions_keyboard("n-1", "4bb0e6", "BKI301")
    button = keyboard.inline_keyboard[0][0]
    assert button.text == "Open in adsb.fi"
    assert button.url == "https://globe.adsb.fi/?icao=4bb0e6"
    assert "flightradar24" not in button.url


def test_legacy_aircraft_message_uses_adsb_fi() -> None:
    text = aircraft_alert_message(
        aircraft_type="GLEX",
        callsign="BKI301",
        distance_km=6.4,
        altitude_m=1645.0,
        velocity_ms=120.0,
        heading=270.0,
        icao24="4bb0e6",
        origin_country="Türkiye",
    )
    assert 'href="https://globe.adsb.fi/?icao=4bb0e6"' in text
    assert "Track on adsb.fi" in text
    assert "Flightradar24" not in text


def test_next60_buttons_use_adsb_fi_and_keep_more_info() -> None:
    now = datetime(2026, 9, 26, 12, 0, tzinfo=timezone.utc)
    docs = [{
        "callsign": "THY2SE",
        "aircraft_icao24": "4bb0e6",
        "aircraft_type": "A359",
        "predicted_cpa_at": now + timedelta(minutes=12),
        "predicted_closest_km": 4.2,
        "confidence": "High",
        "stage": "prepare",
        "source": "live",
    }]
    _, keyboard = render_next60_native(now, docs)
    assert keyboard is not None
    row = keyboard.inline_keyboard[0]
    assert row[0].text == "adsb.fi · THY2SE"
    assert row[0].url == "https://globe.adsb.fi/?icao=4bb0e6"
    assert row[1].text == "More Info · THY2SE"
    assert row[1].callback_data == "n60_more:THY2SE"
    assert "flightradar24" not in row[0].url
