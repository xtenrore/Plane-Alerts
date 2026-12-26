from __future__ import annotations

import time

from app.admin.auth import make_delegated_admin_token, verify_delegated_admin_token
from app.config import settings
from app.worker import v36


def test_delegated_admin_token_is_signed_and_tamper_resistant(monkeypatch):
    monkeypatch.setattr(settings, "admin_password", "unit-test-admin-secret")
    token = make_delegated_admin_token(123456)
    assert token.startswith("123456.")
    assert verify_delegated_admin_token(token) == 123456
    assert verify_delegated_admin_token(token + "x") is None
    assert verify_delegated_admin_token("654321." + token.split(".", 1)[1]) is None


def test_user_control_defaults_match_five_second_base(monkeypatch):
    monkeypatch.setattr(settings, "poll_interval_seconds", 5)
    control = v36._control({"user_id": 1})
    assert control == {
        "priority_enabled": False,
        "delay_seconds": 5.0,
        "notifications_enabled": True,
    }


def test_delay_is_bounded_and_priority_sorts_first(monkeypatch):
    slow = {"user_id": 2, "admin_control": {"delay_seconds": 999}}
    priority = {"user_id": 3, "admin_control": {"priority_enabled": True, "delay_seconds": 15}}
    normal = {"user_id": 1, "admin_control": {"delay_seconds": 5}}
    waiting = {1: 20.0, 2: 10.0, 3: 30.0}
    monkeypatch.setattr(v36, "_people", {uid: v36.Person(waiting_since=since) for uid, since in waiting.items()})

    assert v36._control(slow)["delay_seconds"] == 120.0
    ordered = sorted([slow, normal, priority], key=v36._rank)
    assert [user["user_id"] for user in ordered] == [3, 2, 1], "priority users first, then whoever has waited longest"


def test_per_user_delay_defers_only_that_user(monkeypatch):
    monkeypatch.setattr(v36, "_last_user_processed_mono", {})
    user = {"user_id": 42, "admin_control": {"delay_seconds": 20}}
    now = time.monotonic()
    v36._last_user_processed_mono[42] = now - 10
    assert v36._is_due(user, now) is False
    assert v36._is_due(user, now + 11) is True


def test_somebody_about_to_get_an_alert_goes_before_everybody_who_only_waits(monkeypatch):
    confirming = v36.Person(waiting_since=50.0, stakes={"4ca8e1": v36.Stake(False, 15.0, 0.0, 0.0)})
    announced = v36.Person(waiting_since=5.0, stakes={"4ca8e1": v36.Stake(True, 15.0, 0.0, 0.0)})
    monkeypatch.setattr(v36, "_people", {1: announced, 2: confirming})
    assert [user["user_id"] for user in sorted([{"user_id": 1}, {"user_id": 2}], key=v36._rank)] == [2, 1]


def test_processing_delay_is_measured_from_evaluation_start_not_completion(monkeypatch):
    monkeypatch.setattr(v36, "_last_user_processed_mono", {})
    user = {"user_id": 42, "admin_control": {"delay_seconds": 5}}

    # Regression: an 11-second provider cycle used to store completion=111,
    # making the user wait until 116. The five-second cadence is anchored to
    # the start of the evaluation, so at completion the user is already due again.
    v36._last_user_processed_mono[42] = 100.0
    assert v36._is_due(user, 111.0) is True
