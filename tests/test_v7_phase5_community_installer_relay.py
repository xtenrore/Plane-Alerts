"""Phase 5 tests: 0.0.0.0 Community GUI/Terminal Installer, Setup Info API & Live Outbound Relay Client."""
from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
import subprocess
import sys

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.config import Settings
from app.doctor_v55 import static_checks
from app.v7.db import v7_db
from app.v7.relay_client import CommunityRelayClient, cloud_http_to_relay_ws_url, detect_lan_ip
from app.v7.router import router as v7_router
from app.v7.security import CSRF_COOKIE_NAME, auth_rate_limiter, secret_vault

ROOT = Path(__file__).resolve().parents[1]
INSTALLER_PATH = ROOT / "scripts" / "community_installer_v55.py"


def _load_installer():
    spec = importlib.util.spec_from_file_location("community_installer_v55_p5", INSTALLER_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_community_installer_v7_self_test_banner_and_secret_redaction(capsys):
    res = subprocess.run([sys.executable, str(INSTALLER_PATH), "--self-test"], capture_output=True, text=True)
    assert res.returncode == 0 and "COMMUNITY_INSTALLER_SELF_TEST=ok" in res.stdout

    inst = _load_installer()
    url = inst.print_lan_gui_banner(port=8000, exposure_mode="lan_plus_cloud")
    out = capsys.readouterr().out
    assert "0.0.0.0:8000" in out
    assert "Static DHCP IP" in out
    assert url.endswith(":8000/setup")
    assert inst.redact_value("V7_NODE_TOKEN", "pa_node_abc") == "***"
    assert inst.redact_value("V7_MASTER_KEY", "master_xyz") == "***"
    assert inst.redact_value("RESEND_API_KEY", "re_live_123") == "***"


def test_doctor_allows_v7_native_push_without_legacy_telegram_token(monkeypatch):
    monkeypatch.setenv("DATABASE_BACKEND", "sqlite")
    monkeypatch.setenv("PLANE_ALERTS_COMMUNITY_SELF_HOST", "true")
    cfg = Settings(_env_file=None, telegram_bot_token="")
    checks = static_checks(cfg)
    tg = next(c for c in checks if c.name == "telegram-config")
    assert tg.status == "ok"
    assert "v7 native Web Push" in tg.detail


def test_setup_info_and_exposure_api(tmp_path, monkeypatch):
    v7_path = tmp_path / "v7_p5.db"
    monkeypatch.setenv("V7_SQLITE_PATH", str(v7_path))
    v7_db.reconfigure(v7_path)
    secret_vault.reset_cache()
    auth_rate_limiter.clear()
    v7_db.initialize()

    app = FastAPI()
    app.include_router(v7_router)
    client = TestClient(app)

    try:
        info = client.get("/api/v7/setup/info")
        assert info.status_code == 200
        data = info.json()
        assert data["bind_host"] == "0.0.0.0"
        assert data["needs_initial_owner_setup"] is True
        assert "Static DHCP IP" in data["static_ip_recommendation"]

        b = client.post(
            "/api/v7/auth/bootstrap-owner",
            json={"email": "owner@xtenrore.com", "username": "xtenrore", "password": "OwnerPassword!2026"},
        )
        assert b.status_code == 201
        csrf = {"X-CSRF-Token": client.cookies.get(CSRF_COOKIE_NAME, "")}

        sw = client.post("/api/v7/setup/exposure", headers=csrf, json={"exposure_mode": "lan_plus_cloud"})
        assert sw.status_code == 200 and sw.json()["exposure_mode"] == "lan_plus_cloud"
        assert client.get("/api/v7/setup/info").json()["exposure_mode"] == "lan_plus_cloud"
    finally:
        v7_db.reconfigure(None)
        secret_vault.reset_cache()


def test_relay_client_url_conversion_and_command_handlers():
    assert cloud_http_to_relay_ws_url("https://planealerts.xtenrore.com") == "wss://planealerts.xtenrore.com/api/v7/relay/connect"
    assert cloud_http_to_relay_ws_url("http://192.168.1.145:8098/") == "ws://192.168.1.145:8098/api/v7/relay/connect"
    assert detect_lan_ip()

    rc = CommunityRelayClient(heartbeat_interval_s=30.0)
    ping_res = rc._handle_command("ping", {})
    assert ping_res["ok"] is True and ping_res["data"]["pong"] is True
    st_res = rc._handle_command("status", {})
    assert st_res["ok"] is True and "lan_url" in st_res["data"]
    bad = rc._handle_command("drop_tables", {})
    assert bad["ok"] is False
