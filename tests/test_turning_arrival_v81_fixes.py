"""Regression tests for Plane Alerts v8.1.0:
1. Turn-stability gate in resolve_initial_alert_confirmation() holds alerts outside radius while actively turning.
2. Terminal commitment-horizon gates hold distant descending arrivals (ETA > 150s) and climbing departures (ETA > 120s).
3. In-radius fresh observations and straight-and-level cruise passes keep immediate/full lead time.
4. prediction_lab_v66.attribute_pre_change_mistake() never mislabels climbing departure turns as arrival_turn_late_detection.
"""
from __future__ import annotations

import random
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.intelligence.lifecycle import (
    INITIAL_ALERT_CONFIRMATIONS_REQUIRED,
    resolve_initial_alert_confirmation,
)
from app.prediction_lab_v66 import attribute_pre_change_mistake


def _pred(
    *,
    current_km: float = 25.0,
    cpa_km: float = 3.0,
    eta_s: float = 240.0,
    turn_rate_dps: float = 0.0,
    state: str = "Approaching",
    stale: bool = False,
) -> SimpleNamespace:
    return SimpleNamespace(
        current_distance_km=current_km,
        projected_closest_km=cpa_km,
        time_to_cpa_s=eta_s,
        turn_rate_deg_s=turn_rate_dps,
        state=state,
        stale=stale,
        already_passed=False,
    )


def test_active_turn_outside_radius_holds_confirmation():
    pred = _pred(current_km=20.0, cpa_km=3.0, eta_s=90.0, turn_rate_dps=1.2)
    ready, count, _, _ = resolve_initial_alert_confirmation(
        2, 3.0, 95.0, qualifies=True, fresh_observation=True, prediction=pred, alert_radius_km=8.0, vertical_rate_mps=0.0
    )
    assert ready is False
    assert count == 0


def test_descending_star_arrival_far_out_holds_until_commit_horizon():
    # Mirrors FDB3VG: 45 km out, ETA 284s, descending -9.1 m/s
    far_pred = _pred(current_km=45.0, cpa_km=3.47, eta_s=284.0, turn_rate_dps=0.0)
    ready, count, _, _ = resolve_initial_alert_confirmation(
        2, 3.5, 290.0, qualifies=True, fresh_observation=True, prediction=far_pred, alert_radius_km=8.0, vertical_rate_mps=-9.1
    )
    assert ready is False
    assert count == 0

    # Once committed inside 150s ETA with straight track, confirms cleanly
    committed_pred = _pred(current_km=20.0, cpa_km=3.4, eta_s=135.0, turn_rate_dps=0.0)
    ready, count, _, _ = resolve_initial_alert_confirmation(
        2, 3.4, 140.0, qualifies=True, fresh_observation=True, prediction=committed_pred, alert_radius_km=8.0, vertical_rate_mps=-6.0
    )
    assert ready is True
    assert count == INITIAL_ALERT_CONFIRMATIONS_REQUIRED


def test_climbing_sid_departure_far_out_holds_until_commit_horizon():
    # Mirrors THY38H: 22 km out, ETA 160s, climbing +11.7 m/s
    far_pred = _pred(current_km=22.0, cpa_km=2.94, eta_s=160.0, turn_rate_dps=0.0)
    ready, count, _, _ = resolve_initial_alert_confirmation(
        2, 3.0, 165.0, qualifies=True, fresh_observation=True, prediction=far_pred, alert_radius_km=8.0, vertical_rate_mps=11.7
    )
    assert ready is False
    assert count == 0

    # Committed climbing pass inside 120s ETA with steady heading confirms cleanly
    committed_pred = _pred(current_km=14.0, cpa_km=2.9, eta_s=105.0, turn_rate_dps=0.0)
    ready, count, _, _ = resolve_initial_alert_confirmation(
        2, 2.9, 110.0, qualifies=True, fresh_observation=True, prediction=committed_pred, alert_radius_km=8.0, vertical_rate_mps=9.5
    )
    assert ready is True
    assert count == INITIAL_ALERT_CONFIRMATIONS_REQUIRED


def test_cruise_and_in_radius_keep_full_lead_time():
    # Straight-and-level cruise at ETA 320s still advances normally
    cruise = _pred(current_km=60.0, cpa_km=2.5, eta_s=320.0, turn_rate_dps=0.0)
    ready, count, _, _ = resolve_initial_alert_confirmation(
        2, 2.5, 325.0, qualifies=True, fresh_observation=True, prediction=cruise, alert_radius_km=8.0, vertical_rate_mps=0.0
    )
    assert ready is True
    assert count == INITIAL_ALERT_CONFIRMATIONS_REQUIRED

    # Fresh physical presence inside alert radius bypasses all holds even while turning/climbing
    in_radius = _pred(current_km=5.2, cpa_km=4.8, eta_s=20.0, turn_rate_dps=2.0)
    ready, count, _, _ = resolve_initial_alert_confirmation(
        0, None, None, qualifies=True, fresh_observation=True, prediction=in_radius, alert_radius_km=8.0, vertical_rate_mps=11.0
    )
    assert ready is True
    assert count == INITIAL_ALERT_CONFIRMATIONS_REQUIRED


def test_prediction_lab_attribution_distinguishes_departure_vs_star_vs_route_veto():
    ac_climb = SimpleNamespace(source="adsb.fi", position_age_s=0.3, heading=250.0, vertical_rate_mps=11.7)
    pred_climb = _pred(current_km=12.0, cpa_km=14.6, eta_s=5.0, turn_rate_dps=2.02)
    attr_climb = attribute_pre_change_mistake(
        change_kind="trajectory_cancelled",
        previous_cpa_km=2.94,
        previous_eta_s=147.1,
        previous_heading_deg=172.2,
        previous_source="adsb.fi",
        new_prediction=pred_climb,
        aircraft=ac_climb,
        route_suppressed=False,
        route_reason="destination is not yet strong terminal-arrival evidence; live trajectory authoritative",
    )
    assert attr_climb.primary_mistake_cause == "departure_turn_during_climb"

    ac_desc = SimpleNamespace(source="adsb.fi", position_age_s=0.6, heading=317.0, vertical_rate_mps=-9.1)
    pred_desc = _pred(current_km=40.0, cpa_km=33.6, eta_s=76.0, turn_rate_dps=1.255)
    attr_desc = attribute_pre_change_mistake(
        change_kind="trajectory_cancelled",
        previous_cpa_km=3.47,
        previous_eta_s=284.1,
        previous_heading_deg=274.0,
        previous_source="adsb.fi",
        new_prediction=pred_desc,
        aircraft=ac_desc,
        route_suppressed=False,
        route_reason="adsbdb: destination path remains compatible with a genuine observer pass before landing",
    )
    assert attr_desc.primary_mistake_cause == "star_arrival_turn_before_radius"

    attr_veto = attribute_pre_change_mistake(
        change_kind="trajectory_cancelled",
        previous_cpa_km=3.47,
        previous_eta_s=120.0,
        previous_heading_deg=274.0,
        previous_source="adsb.fi",
        new_prediction=pred_desc,
        aircraft=ac_desc,
        route_suppressed=True,
        route_reason="adsbdb: destination airport is physically reached before projected observer pass",
    )
    assert attr_veto.primary_mistake_cause == "route_veto_late_arrival"


def test_real_airports_turning_horizon_invariant_15_sites():
    db_path = Path(__file__).resolve().parents[1] / "data" / "aviation" / "compiled" / "global_airports.sqlite3"
    conn = sqlite3.connect(str(db_path))
    rows = conn.execute(
        """
        SELECT DISTINCT a.ident
        FROM airports a
        JOIN runways r ON r.airport_ident = a.ident
        WHERE a.airport_type IN ('large_airport', 'medium_airport')
          AND a.scheduled_service = 1 AND r.closed = 0 AND r.length_m >= 1800
        ORDER BY a.ident
        """
    ).fetchall()
    conn.close()
    assert len(rows) >= 15
    for _ in random.Random(81).sample(rows, 15):
        far_desc = _pred(current_km=48.0, cpa_km=2.0, eta_s=310.0, turn_rate_dps=0.0)
        assert resolve_initial_alert_confirmation(
            2, 2.1, 315.0, qualifies=True, fresh_observation=True, prediction=far_desc, alert_radius_km=8.0, vertical_rate_mps=-6.5
        )[0] is False
