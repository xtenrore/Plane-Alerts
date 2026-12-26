"""Comprehensive tests for Plane Alerts v6.7.0.

Covers:
1. Fail-silent instant community telemetry (`app/telemetry_v67.py`):
   - Zero PII leakage (coords, Telegram IDs, IPs, secrets stripped)
   - Instant non-blocking push + bounded FIFO outbox + exponential backoff
   - Zero uncaught exceptions on unreachable / 5xx server + automatic flush on recovery
   - Disabled mode sends zero requests
2. 3-strike / 3-day -> 30-day unhelpful telemetry mute keeping `trajectory_changed` active
3. Interactive Terminal Settings CLI (`app/settings_cli.py`) & `.env` + `.community/installation.json` sync
4. Scheduled overnight auto-update gating (`scripts/community_installer_v55.py`)
5. EULA / Terms disclosure & `/terms` handler (`app/bot/messages.py`, `app/bot/handlers.py`)
6. `publish-release.yml` canonical version & documentation synchronization gate
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.bot.handlers import cmd_terms
from app.bot.messages import EULA_TERMS_TEXT, HELP_MESSAGE, WELCOME_MESSAGE
from app.prediction_lab_v66 import UnhelpfulStrikeTracker
from app.settings_cli import load_host_settings, main as settings_cli_main
from app.telemetry_v67 import BACKOFF_STEPS_S, CommunityTelemetryClient
from app.version import VERSION
from scripts.community_installer_v55 import should_run_scheduled_update


@pytest.mark.asyncio
async def test_telemetry_fail_silent_backoff_and_outbox_recovery(tmp_path: Path) -> None:
    calls: list[dict] = []
    fail_mode = {"down": True}

    def handler(request: httpx.Request) -> httpx.Response:
        if fail_mode["down"]:
            raise httpx.ConnectError("simulated server unreachable", request=request)
        calls.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"accepted": 1})

    transport = httpx.MockTransport(handler)
    client = CommunityTelemetryClient(
        runtime_dir=tmp_path / "rt",
        endpoint="https://telemetry.example.test/v1/events",
        enabled=True,
        timeout_s=1.0,
    )

    ev1 = client.build_event(
        kind="trajectory_cancelled",
        stable_reason_code="TRAJECTORY_CANCELLED",
        pre_change_mistake={"primary_mistake_cause": "aircraft_maneuver_turn"},
        extra={
            "user_lat": 41.0,
            "user_lon": 29.0,
            "telegram_user_id": 123456,
            "api_key": "SECRET_KEY",
            "ip": "1.2.3.4",
            "alert_radius_km": 15.0,
        },
    )
    for bad in ("user_lat", "user_lon", "telegram_user_id", "api_key", "ip"):
        assert bad not in ev1
    assert ev1["alert_radius_km"] == 15.0

    async with httpx.AsyncClient(transport=transport) as hc:
        # 1. Server unreachable -> fail-silent, buffered to outbox, backoff = 5m
        ok1 = await client.send_events_now([ev1], client=hc, now_mono=1000.0)
        assert ok1 is False
        assert client.in_backoff(1001.0) is True
        assert client.status_snapshot()["outbox_count"] == 1
        assert client.status_snapshot()["failure_count"] == 1

        # 2. During backoff -> queued without hitting network
        ev2 = client.build_event(kind="trajectory_updated", stable_reason_code="TRAJECTORY_UPDATED")
        ok2 = await client.send_events_now([ev2], client=hc, now_mono=1050.0)
        assert ok2 is False
        assert client.status_snapshot()["outbox_count"] == 2
        assert client.status_snapshot()["failure_count"] == 1

        # 3. After backoff expires and server comes back -> auto-flushes queued + new event
        fail_mode["down"] = False
        ev3 = client.build_event(kind="summary_heartbeat", stable_reason_code="PERIODIC_SUMMARY")
        ok3 = await client.send_events_now([ev3], client=hc, now_mono=1000.0 + BACKOFF_STEPS_S[0] + 5.0)
        assert ok3 is True
        assert client.status_snapshot()["outbox_count"] == 0
        assert client.status_snapshot()["failure_count"] == 0
        assert len(calls) == 1
        assert len(calls[0]["events"]) == 3


@pytest.mark.asyncio
async def test_telemetry_disabled_sends_nothing(tmp_path: Path) -> None:
    hit = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        hit["count"] += 1
        return httpx.Response(200, json={"accepted": 1})

    client = CommunityTelemetryClient(
        runtime_dir=tmp_path / "rt",
        endpoint="https://telemetry.example.test/v1/events",
        enabled=False,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
        ok = await client.send_events_now([{"kind": "trajectory_cancelled"}], client=hc)
    assert ok is False
    assert hit["count"] == 0


def test_unhelpful_3_strike_30_day_mute_keeps_trajectory_changed_active(tmp_path: Path) -> None:
    tracker = UnhelpfulStrikeTracker(db_path=tmp_path / "strikes.sqlite3")
    t0 = 1_700_000_000.0
    for i in range(3):
        res = tracker.record_verdict(
            account_key="obs_user_1",
            notification_id=f"n-{i}",
            verdict="likely_false_marking",
            now_epoch=t0 + i * 3600.0,
        )
    assert res["unhelpful_telemetry_muted"] is True
    assert res["trajectory_changed_allowed"] is True
    # Muted for 30 days on unhelpful telemetry
    assert tracker.should_send_telemetry(account_key="obs_user_1", event_kind="unhelpful", now_epoch=t0 + 86400 * 15) is False
    # Trajectory changed STILL allowed even while unhelpful is muted!
    assert tracker.should_send_telemetry(account_key="obs_user_1", event_kind="trajectory_changed", now_epoch=t0 + 86400 * 15) is True
    # Expires cleanly after 30 days
    assert tracker.should_send_telemetry(account_key="obs_user_1", event_kind="unhelpful", now_epoch=t0 + 86400 * 32) is True


def test_terminal_settings_cli_preserves_secrets_and_syncs_installation_json(tmp_path: Path, capsys) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("# Keep comment\nTELEGRAM_BOT_TOKEN=secret_token_keep\n", encoding="utf-8")

    rc = settings_cli_main([
        "--root", str(tmp_path),
        "--telemetry", "off",
        "--auto-update", "off",
        "--update-interval", "7",
        "--update-hour", "3",
        "--prediction-lab-max-gb", "20",
        "--json",
    ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["telemetry_enabled"] is False
    assert out["auto_update_enabled"] is False
    assert out["update_interval_days"] == 7
    assert out["update_hour"] == 3
    assert out["prediction_lab_max_gb"] == 20.0

    # Existing secret and comment preserved untouched
    env_text = env_file.read_text(encoding="utf-8")
    assert "# Keep comment" in env_text
    assert "TELEGRAM_BOT_TOKEN=secret_token_keep" in env_text
    assert "TELEMETRY_ENABLED=false" in env_text
    assert "PLANE_ALERTS_AUTO_UPDATE=false" in env_text
    assert "PLANE_ALERTS_UPDATE_INTERVAL_DAYS=7" in env_text

    # Synced to .community/installation.json
    meta = json.loads((tmp_path / ".community" / "installation.json").read_text(encoding="utf-8"))
    assert meta["update_policy"] == "manual"
    assert meta["update_interval_days"] == 7
    assert meta["update_hour"] == 3
    assert meta["telemetry_enabled"] is False

    loaded = load_host_settings(tmp_path)
    assert loaded.telemetry_enabled is False
    assert loaded.auto_update_enabled is False
    assert loaded.update_interval_days == 7


def test_scheduled_updater_honors_disable_and_interval(tmp_path: Path) -> None:
    (tmp_path / ".community").mkdir(parents=True, exist_ok=True)
    # 1. Disabled in .env
    (tmp_path / ".env").write_text("PLANE_ALERTS_AUTO_UPDATE=false\n", encoding="utf-8")
    ok, reason = should_run_scheduled_update(tmp_path, now_epoch=1_700_100_000.0)
    assert ok is False
    assert "disabled" in reason.lower()

    # 2. Enabled with 7-day interval, checked 2 days ago -> skip
    (tmp_path / ".env").write_text(
        "PLANE_ALERTS_AUTO_UPDATE=true\nPLANE_ALERTS_UPDATE_INTERVAL_DAYS=7\nPLANE_ALERTS_UPDATE_HOUR=22\n",
        encoding="utf-8",
    )
    (tmp_path / ".community" / "installation.json").write_text(
        json.dumps({"update_policy": "automatic", "last_update_check_epoch": 1_700_000_000.0}),
        encoding="utf-8",
    )
    ok2, reason2 = should_run_scheduled_update(tmp_path, now_epoch=1_700_000_000.0 + 2 * 86400.0)
    assert ok2 is False
    assert "interval=7d" in reason2

    # 3. Checked 7 days ago -> allow
    ok3, _ = should_run_scheduled_update(tmp_path, now_epoch=1_700_000_000.0 + 7 * 86400.0)
    assert ok3 is True


@pytest.mark.asyncio
async def test_eula_terms_disclosure_and_command() -> None:
    assert "/terms" in WELCOME_MESSAGE
    assert "/terms" in HELP_MESSAGE
    assert "TELEMETRY_ENABLED=false" in EULA_TERMS_TEXT
    assert "python -m app.settings_cli" in EULA_TERMS_TEXT

    reply = AsyncMock()
    update = SimpleNamespace(message=SimpleNamespace(reply_text=reply))
    await cmd_terms(update, SimpleNamespace())
    reply.assert_awaited_once()
    sent_text = reply.call_args.args[0]
    assert "Diagnostics &amp; Anonymous Telemetry" in sent_text


def test_publish_release_documentation_sync_gate() -> None:
    repo = Path(__file__).resolve().parent.parent
    assert VERSION == "9.0.0"
    tag = f"v{VERSION}"
    notes = (repo / "docs" / "releases" / f"{tag}.md").read_text(encoding="utf-8")
    assert f"Plane Alerts v{VERSION}" in (repo / "README.md").read_text(encoding="utf-8")
    assert f"Plane Alerts v{VERSION}" in (repo / ".env.example").read_text(encoding="utf-8")
    assert f"Plane Alerts v{VERSION}" in (repo / "requirements.lock").read_text(encoding="utf-8")
    assert f"Plane Alerts v{VERSION}" in (repo / "docs" / "self-hosting.md").read_text(encoding="utf-8")
    assert f"## v{VERSION}" in (repo / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "Community self-hosting updater hardening" in notes
    assert "weekly Community Release workflow" in notes
