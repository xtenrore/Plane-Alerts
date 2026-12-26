from __future__ import annotations

import inspect

from app.bot import next60
from app.bot.replay_history import circular_time_center, history_confidence


def test_history_clock_handles_midnight_wrap():
    values = [23 * 3600 + 55 * 60, 5 * 60, 10 * 60]
    center = circular_time_center(values)[0]
    assert center < 30 * 60 or center > 23 * 3600


def test_history_confidence_never_promotes_30_to_60_minute_shadow():
    assert history_confidence(5, 120.0, 12 * 60, [3.0], 15.0) in {"High", "Medium"}
    assert history_confidence(20, 10.0, 31 * 60, [3.0], 15.0) == "Low"
    assert history_confidence(100, 1.0, 59 * 60, [3.0], 15.0) == "Low"


def test_next60_reads_neither_the_prediction_lab_nor_the_retired_route_collection():
    source = inspect.getsource(next60)
    assert '"prediction_lab_audit"' not in source
    assert "flight_route_samples" not in source
    assert "30–60 min history entries remain shadow forecasts" in source


def test_next60_history_evidence_marks_missing_future_coverage_inconclusive():
    source = inspect.getsource(next60)
    assert '"missing_coverage_policy": "inconclusive"' in source
    assert '"outcome_resolution": "inconclusive_until_observed"' in source
    assert '"shadow_only": True' in source
