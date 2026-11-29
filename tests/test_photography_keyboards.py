from app.photography.keyboards import notification_actions_keyboard


def test_alert_keyboard_has_feedback_actions_without_best_camera_settings():
    kb = notification_actions_keyboard("notif123")
    assert len(kb.inline_keyboard) == 1
    assert kb.inline_keyboard[0][0].callback_data.startswith("fb:like:")
    assert kb.inline_keyboard[0][1].callback_data.startswith("fb:dis:")
    all_texts = [btn.text for row in kb.inline_keyboard for btn in row]
    assert not any("Best camera settings" in t for t in all_texts)


def test_alert_keyboard_uses_adsb_fi_direct_link_when_only_icao_is_known():
    kb = notification_actions_keyboard("notif123", "4BAA01")
    assert len(kb.inline_keyboard) == 2
    assert kb.inline_keyboard[0][0].text == "Open in adsb.fi"
    assert kb.inline_keyboard[0][0].url == "https://globe.adsb.fi/?icao=4baa01"
    assert kb.inline_keyboard[1][0].callback_data.startswith("fb:like:")
    assert kb.inline_keyboard[1][1].callback_data.startswith("fb:dis:")
