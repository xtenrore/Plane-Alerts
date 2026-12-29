"""9.6.0: the icon has a short address, and nothing starts the old AI Ops by itself."""
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.v7.frontend_routes import frontend_router


def test_the_icon_is_a_picture_and_not_the_page():
    app = FastAPI()
    app.include_router(frontend_router)
    for path in ("/icon", "/favicon.ico"):
        answer = TestClient(app).get(path)
        assert answer.status_code == 200 and answer.headers["content-type"] == "image/png"
        assert answer.content.startswith(b"\x89PNG")


def test_the_server_starts_no_ai_ops_by_itself():
    main = (Path(__file__).parents[1] / "app" / "main.py").read_text(encoding="utf-8")
    assert "ai_ops_scheduler_loop" not in main and '"ai-ops"' not in main
