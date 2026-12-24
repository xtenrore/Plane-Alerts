"""Phase 4 verification tests for compiled TypeScript React PWA & SPA route serving."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient


def test_v7_pwa_assets_manifest_service_worker_and_content_negotiation():
    from app.main import app

    with patch("app.main.connect_db", new_callable=AsyncMock), patch("app.main.close_db", new_callable=AsyncMock):
        with TestClient(app) as client:
            # Non-HTML health probe still gets plain "OK" (100% backward compatible!)
            health_root = client.get("/", headers={"Accept": "*/*"})
            assert health_root.status_code == 200
            assert health_root.text == "OK"

            # Browser Accept: text/html receives the v7 Scrollcraft Landing Page SPA!
            browser_root = client.get("/", headers={"Accept": "text/html,application/xhtml+xml"})
            assert browser_root.status_code == 200
            assert "<title>Plane Alerts" in browser_root.text
            assert "/assets/" in browser_root.text

            # PWA Manifest & Service Worker
            manifest = client.get("/manifest.webmanifest")
            assert manifest.status_code == 200
            m_data = manifest.json()
            assert m_data["name"] == "Plane Alerts"
            assert m_data["display"] == "standalone"

            sw = client.get("/sw.js")
            assert sw.status_code == 200
            assert "push" in sw.text and "notificationclick" in sw.text
            assert sw.headers.get("service-worker-allowed") == "/"

            # Icons & SPA routes
            assert client.get("/icons/icon-192.png").status_code == 200
            assert client.get("/icons/icon.svg").status_code == 200
            assert client.get("/icons/icon-maskable-512.png").status_code == 200
            assert client.get("/api/v1/docs", follow_redirects=False).headers["location"] == "/developers"
            for spa_path in ("/auth", "/setup", "/developers", "/app", "/summaries", "/admin-v7", "/settings/push"):
                r = client.get(spa_path)
                assert r.status_code == 200, f"SPA route {spa_path} returned {r.status_code}"
                assert '<div id="root"></div>' in r.text

            # Path traversal strictly blocked
            assert client.get("/assets/../../__init__.py").status_code in {400, 404}
