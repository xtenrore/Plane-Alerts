from pathlib import Path
from types import SimpleNamespace

import pytest

from app.intelligence.direct_presence_guard_v44 import _confirmed_fresh_direct_presence
from app.intelligence.lifecycle import should_cancel_active_alert
from app.intelligence.trajectory import HistorySample
from app.intelligence.trajectory_hotfix_v43 import (
    _midpoint_motion_step,
    predict_trajectory_v43,
)
from app.next_hour_shadow_v43 import _history_quality_reason


def test_low_confidence_turn_away_can_accumulate_cancellation_evidence():
    prediction = SimpleNamespace(
        stale=False,
        already_passed=False,
        state="Turning away",
        enters_alert_radius=False,
        projected_closest_km=20.0,
        distance_trend_km_s=0.006,
        turning_away=True,
        confidence_score=0.20,
    )
    assert should_cancel_active_alert(prediction, 5.0, 9.0)


def test_midpoint_step_uses_average_speed_and_heading():
    next_speed, next_heading, midpoint_speed, midpoint_heading = _midpoint_motion_step(
        100.0,
        359.0,
        acceleration_kts_s=1.0,
        turn_rate_deg_s=1.0,
        acceleration_factor=1.0,
        turn_factor=1.0,
        step_s=3.0,
    )
    assert next_speed == pytest.approx(103.0)
    assert midpoint_speed == pytest.approx(101.5)
    assert next_heading == pytest.approx(2.0)
    assert midpoint_heading == pytest.approx(0.5)


def test_midpoint_predictor_marks_observed_in_radius_receding_motion_as_passed():
    samples = [
        HistorySample(
            timestamp=100.0,
            latitude=0.035,
            longitude=0.0,
            altitude_m=3000.0,
            speed_kts=260.0,
            heading_deg=0.0,
        ),
        HistorySample(
            timestamp=110.0,
            latitude=0.045,
            longitude=0.0,
            altitude_m=3000.0,
            speed_kts=260.0,
            heading_deg=0.0,
        ),
    ]
    prediction = predict_trajectory_v43(
        samples,
        0.0,
        0.0,
        9.0,
        now=110.0,
    )
    assert prediction.current_distance_km < 9.0
    assert prediction.already_passed
    assert prediction.state == "Passed"


def test_midpoint_predictor_keeps_fresh_approaching_in_radius_presence_authoritative():
    samples = [
        HistorySample(
            timestamp=100.0,
            latitude=0.055,
            longitude=0.0,
            altitude_m=3000.0,
            speed_kts=260.0,
            heading_deg=180.0,
        ),
        HistorySample(
            timestamp=110.0,
            latitude=0.045,
            longitude=0.0,
            altitude_m=3000.0,
            speed_kts=260.0,
            heading_deg=180.0,
        ),
    ]
    prediction = predict_trajectory_v43(
        samples,
        0.0,
        0.0,
        9.0,
        now=110.0,
    )
    assert prediction.current_distance_km < 9.0
    assert prediction.enters_alert_radius
    assert not prediction.already_passed
    assert prediction.state == "Passing nearby"
    assert prediction.radius_entry_s == 0.0


def test_direct_presence_requires_two_fresh_independent_positions_and_approach():
    samples = [
        HistorySample(timestamp=90.0, latitude=0.085, longitude=0.0, position_age_s=0.0),
        HistorySample(timestamp=100.0, latitude=0.070, longitude=0.0, position_age_s=0.0),
    ]
    uncertain = SimpleNamespace(time_to_cpa_s=None, projected_closest_km=7.8)
    assert _confirmed_fresh_direct_presence(
        samples,
        user_lat=0.0,
        user_lon=0.0,
        alert_radius_km=9.0,
        now=100.0,
        prediction=uncertain,
    )


def test_direct_presence_rejects_single_stale_duplicate_or_moving_away_evidence():
    uncertain = SimpleNamespace(time_to_cpa_s=None, projected_closest_km=3.0)
    single = [HistorySample(timestamp=100.0, latitude=0.070, longitude=0.0)]
    assert not _confirmed_fresh_direct_presence(
        single,
        user_lat=0.0,
        user_lon=0.0,
        alert_radius_km=9.0,
        now=100.0,
        prediction=uncertain,
    )

    stale = [
        HistorySample(timestamp=70.0, latitude=0.085, longitude=0.0, position_age_s=30.0),
        HistorySample(timestamp=75.0, latitude=0.070, longitude=0.0, position_age_s=25.0),
    ]
    assert not _confirmed_fresh_direct_presence(
        stale,
        user_lat=0.0,
        user_lon=0.0,
        alert_radius_km=9.0,
        now=100.0,
        prediction=uncertain,
    )

    duplicate = [
        HistorySample(timestamp=95.0, latitude=0.070, longitude=0.0),
        HistorySample(timestamp=100.0, latitude=0.070, longitude=0.0),
    ]
    assert not _confirmed_fresh_direct_presence(
        duplicate,
        user_lat=0.0,
        user_lon=0.0,
        alert_radius_km=9.0,
        now=100.0,
        prediction=uncertain,
    )

    moving_away = [
        HistorySample(timestamp=95.0, latitude=0.050, longitude=0.0),
        HistorySample(timestamp=100.0, latitude=0.070, longitude=0.0),
    ]
    assert not _confirmed_fresh_direct_presence(
        moving_away,
        user_lat=0.0,
        user_lon=0.0,
        alert_radius_km=9.0,
        now=100.0,
        prediction=uncertain,
    )


def test_next_hour_shadow_rejects_single_day_and_ambiguous_history():
    assert _history_quality_reason(1, 0.0) == "insufficient_history_days"
    assert _history_quality_reason(2, 1900.0) == "ambiguous_or_multimodal_time_history"
    assert _history_quality_reason(2, 900.0) == ""


def test_worker_installs_direct_presence_and_route_recording_before_monitor_imports():
    worker_init = Path("app/worker/__init__.py").read_text()
    assert "install_direct_presence_guard_v44()" in worker_init
    assert "install_route_observe_guard_v44()" in worker_init
