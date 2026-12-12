"""Auto-Route Free-Tier Pool: availability-based routing across every API key/provider."""
from __future__ import annotations

import asyncio
import json
import pathlib
import time
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.admin import ai_ops_routes_v63 as routes_mod
from app.config import settings
from app.private_ai_ops_v63.key_router import (
    AUTO_FREE_PROVIDER,
    FREE_TIER_MODELS_BY_PROVIDER,
    FREE_TIER_PROVIDER_PRIORITY,
    AllProviderKeysExhaustedError,
    ContextPreservingAIRouter,
    ConversationCheckpoint,
    MultiProviderKeyPool,
    reset_shared_key_pool,
)
from app.private_ai_ops_v63.settings_store import load_ai_ops_settings
from app.version import VERSION

PAID_ONLY_MODELS = {
    "gemini-4-neon",
    "gemini-4-carbon",
    "anthropic/claude-fable-5.2",
    "anthropic/claude-opus-5.5",
    "openai/gpt-6.2-astra",
    "glm-5.3",
}


def _blob() -> str:
    lines = []
    for i in range(1, 3):
        lines.append(f"GEMINI_API_KEY_{i}=gem_key_{i}")
    for i in range(1, 3):
        lines.append(f"OPENROUTER_API_KEY_{i}=or_key_{i}")
    lines.append("GROQ_API_KEY_1=groq_key_1")
    return "\n".join(lines)


def test_free_tier_catalog_never_uses_paid_only_models() -> None:
    assert VERSION == "6.8.0"  # no community release
    assert FREE_TIER_MODELS_BY_PROVIDER["gemini"][0] == "gemini-4-hydrogen"
    assert FREE_TIER_MODELS_BY_PROVIDER["groq"][0] == "openai/gpt-oss-120b"
    assert FREE_TIER_MODELS_BY_PROVIDER["zai"] == ["glm-4.7-flash"]
    assert set(FREE_TIER_PROVIDER_PRIORITY) == set(FREE_TIER_MODELS_BY_PROVIDER)
    for provider, models in FREE_TIER_MODELS_BY_PROVIDER.items():
        assert models, provider
        for m in models:
            assert m not in PAID_ONLY_MODELS
            assert not m.startswith("google/gemini-4-") and not m.startswith("anthropic/")
    for m in FREE_TIER_MODELS_BY_PROVIDER["openrouter"]:
        assert m.endswith(":free") or m == "openrouter/free"


def test_route_plan_reflects_live_key_availability() -> None:
    pool = MultiProviderKeyPool.from_env(environ={}, all_keys_blob=_blob())
    plan = pool.free_tier_route_plan()
    assert [e["provider"] for e in plan] == ["gemini", "openrouter", "groq"]
    # Cool every Gemini key -> Gemini drops to the back, OpenRouter becomes first
    for c in pool._creds["gemini"]:
        c.cooldown_until = time.time() + 600
    plan = pool.free_tier_route_plan()
    assert plan[0]["provider"] == "openrouter"
    assert plan[-1]["provider"] == "gemini" and plan[-1]["active_keys"] == 0
    summary = pool.health_summary()
    assert summary["total_active_keys"] == 3
    assert summary["providers"]["gemini"]["free_tier_model"] == "gemini-4-hydrogen"
    assert "gem_key_1" not in json.dumps(summary)
    assert pool.count(AUTO_FREE_PROVIDER) == 5


def test_auto_free_fails_over_across_providers_with_zero_context_loss(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = MultiProviderKeyPool.from_env(environ={}, all_keys_blob=_blob())
    router = ContextPreservingAIRouter(pool)
    calls: list[dict[str, Any]] = []

    async def fake_post(self: httpx.AsyncClient, url: str, headers=None, json=None, **kwargs):
        req = httpx.Request("POST", url)
        headers = headers or {}
        if "generativelanguage" in url:
            # Gemini: every key rate-limited
            calls.append({"provider": "gemini", "contents": json.get("contents")})
            return httpx.Response(429, headers={"Retry-After": "300"}, text="quota", request=req)
        model = (json or {}).get("model")
        calls.append({"provider": "openrouter" if "openrouter" in url else "groq", "model": model, "messages": list(json.get("messages") or [])})
        if "openrouter" in url and model == FREE_TIER_MODELS_BY_PROVIDER["openrouter"][0]:
            # Top free model retired -> must fall through to the next free model (key stays healthy)
            return httpx.Response(404, text="model not found", request=req)
        return httpx.Response(200, json={"choices": [{"message": {"content": f"ok from {model}"}}]}, request=req)

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

    ckpt = ConversationCheckpoint(
        provider=AUTO_FREE_PROVIDER,
        model="auto",
        messages=[{"role": "user", "content": "earlier context"}, {"role": "assistant", "content": "earlier reply"}],
    )
    reply, ckpt = asyncio.run(router.complete_turn(ckpt, "next step", system_prompt="JSON only"))

    second_or_model = FREE_TIER_MODELS_BY_PROVIDER["openrouter"][1]
    assert reply == f"ok from {second_or_model}"
    assert ckpt.provider == AUTO_FREE_PROVIDER
    assert ckpt.routed_provider == "openrouter" and ckpt.routed_model == second_or_model
    assert ckpt.route_history[-1].endswith(f"openrouter/{second_or_model}")
    # Both gemini keys tried & cooled, then openrouter
    assert [c["provider"] for c in calls[:2]] == ["gemini", "gemini"]
    assert all(c.cooldown_until > time.time() for c in pool._creds["gemini"])
    # OpenRouter keys were NOT cooled by the model-level 404
    assert all(c.cooldown_until == 0.0 for c in pool._creds["openrouter"])
    # Exact same canonical messages replayed to every OpenAI-compatible hop
    or_msgs = [c["messages"] for c in calls if c["provider"] == "openrouter"]
    assert len(or_msgs) == 2 and or_msgs[0] == or_msgs[1]
    assert or_msgs[0][1]["content"] == "earlier context" and or_msgs[0][-1]["content"] == "next step"
    assert ckpt.messages[-1] == {"role": "assistant", "content": reply}

    # Serialization keeps routing info for resume
    restored = ConversationCheckpoint.from_dict(ckpt.to_dict())
    assert restored.routed_provider == "openrouter" and restored.route_history == ckpt.route_history


def test_auto_free_raises_with_earliest_reset_when_every_key_everywhere_is_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = MultiProviderKeyPool.from_env(environ={}, all_keys_blob=_blob())
    router = ContextPreservingAIRouter(pool)

    async def all_429(self: httpx.AsyncClient, url: str, headers=None, json=None, **kwargs):
        return httpx.Response(429, headers={"Retry-After": "120"}, text="limited", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", all_429)
    ckpt = ConversationCheckpoint(provider=AUTO_FREE_PROVIDER, model="auto")
    with pytest.raises(AllProviderKeysExhaustedError) as exc_info:
        asyncio.run(router.complete_turn(ckpt, "hello"))
    err = exc_info.value
    assert err.provider == AUTO_FREE_PROVIDER
    assert time.time() < err.resume_after_epoch <= time.time() + 130
    assert err.checkpoint.messages[-1]["content"] == "hello"
    assert len(err.checkpoint.key_cooldowns) == 5
    assert pool.free_tier_route_plan()[0]["active_keys"] == 0


def test_auto_route_toggle_persists_and_dispatches_waiting_tasks(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_shared_key_pool()
    routes_mod._AUTO_ROUTE_LAST_ATTEMPT.clear()
    routes_mod._BG_TASKS.clear()
    monkeypatch.setattr(settings, "admin_password", "auto-route-pass")
    monkeypatch.setenv("PREDICTION_LAB_ROOT", str(tmp_path))
    monkeypatch.setenv("ALL_KEYS", _blob())
    for k in ("AI_OPS_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
        monkeypatch.delenv(k, raising=False)

    queue = {
        "counts": {},
        "candidates": [
            {"id": "iss-high", "status": "waiting", "priority_score": 90, "title": "High"},
            {"id": "iss-mid", "status": "waiting", "priority_score": 60, "title": "Mid"},
            {"id": "iss-low", "status": "waiting", "priority_score": 20, "title": "Low"},
            {"id": "iss-done", "status": "fixed", "priority_score": 95, "title": "Done"},
        ],
    }

    async def fake_queue():
        return queue, "test"

    spawned: list[tuple[str, Any]] = []

    def fake_spawn(key: str, coro):
        frame_locals = coro.cr_frame.f_locals if coro.cr_frame else {}
        spawned.append((key, frame_locals.get("provider")))
        coro.close()
        routes_mod._BG_TASKS[key] = {"job_key": key, "status": "running"}
        return routes_mod._BG_TASKS[key]

    monkeypatch.setattr(routes_mod, "_fetch_merged_queue", fake_queue)
    monkeypatch.setattr(routes_mod, "_spawn_railway_background_job", fake_spawn)

    app = FastAPI()
    app.include_router(routes_mod.router)
    client = TestClient(app)
    # Requires auth
    assert client.post("/ai-ops/api/auto-route", json={"enabled": True}).status_code == 401
    assert client.post("/ai-ops/api/login", json={"password": "auto-route-pass"}).status_code == 200

    resp = client.post("/ai-ops/api/auto-route", json={"enabled": True, "max_concurrency": 2})
    assert resp.status_code == 200
    body = resp.json()
    assert body["enabled"] is True
    assert body["tick"]["dispatched"] == ["iss-high", "iss-mid"]  # highest /100 first, capped at 2
    assert all(p == AUTO_FREE_PROVIDER for _, p in spawned)
    cfg = load_ai_ops_settings(tmp_path)
    assert cfg["auto_route_enabled"] is True and cfg["auto_route_max_concurrency"] == 2
    assert "dispatched" in cfg["auto_route_last_status"]

    # Overview exposes state, no secrets
    ov = client.get("/ai-ops/api/overview").json()
    assert ov["auto_route"]["enabled"] is True
    assert sorted(ov["auto_route"]["running_tasks"]) == ["iss-high", "iss-mid"]
    assert "gem_key_1" not in json.dumps(ov)

    # Next scheduler tick: at capacity -> nothing new
    tick = asyncio.run(routes_mod.run_auto_route_tick(tmp_path))
    assert tick["reason"] == "at_capacity" and tick["dispatched"] == []

    # A job finishes -> next tick picks up the remaining waiting task
    routes_mod._BG_TASKS["autoroute-iss-high"]["status"] = "completed"
    queue["candidates"][0]["status"] = "fixed"
    tick = asyncio.run(routes_mod.run_auto_route_tick(tmp_path))
    assert tick["dispatched"] == ["iss-low"]

    # Assign modal accepts the AUTO option
    assign = client.post("/ai-ops/api/assign", json={"task_id": "iss-low", "provider": "auto_free", "model": ""})
    assert assign.status_code == 200
    assert assign.json()["provider"] == AUTO_FREE_PROVIDER and assign.json()["model"] == "auto"

    # Turning OFF persists and stops dispatching
    off = client.post("/ai-ops/api/auto-route", json={"enabled": False})
    assert off.status_code == 200 and off.json()["enabled"] is False
    assert load_ai_ops_settings(tmp_path)["auto_route_enabled"] is False
    assert asyncio.run(routes_mod.run_auto_route_tick(tmp_path))["reason"] == "disabled"
    reset_shared_key_pool()


def test_auto_route_waits_when_all_keys_cooling(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    routes_mod._BG_TASKS.clear()
    routes_mod._AUTO_ROUTE_LAST_ATTEMPT.clear()
    monkeypatch.setenv("PREDICTION_LAB_ROOT", str(tmp_path))
    pool = MultiProviderKeyPool.from_env(environ={}, all_keys_blob=_blob())
    for items in pool._creds.values():
        for c in items:
            c.cooldown_until = time.time() + 900

    async def fake_queue():
        raise AssertionError("queue should not be fetched when nothing is available")

    monkeypatch.setattr(routes_mod, "_fetch_merged_queue", fake_queue)
    tick = asyncio.run(routes_mod.run_auto_route_tick(tmp_path, force=True, pool=pool))
    assert tick["reason"] == "all_keys_cooling"
    assert tick["resume_after_epoch"] > time.time()


def test_dashboard_has_auto_route_button_and_auto_option() -> None:
    html = (pathlib.Path(routes_mod.__file__).parent / "static" / "ai_ops.html").read_text(encoding="utf-8")
    assert 'id="autoRouteBtn"' in html and "toggleAutoRoute()" in html
    assert "/ai-ops/api/auto-route" in html
    assert 'const AUTO_FREE = "auto_free"' in html
    assert "auto-route-pass" not in html
    assert "localStorage" not in html and "sessionStorage" not in html
