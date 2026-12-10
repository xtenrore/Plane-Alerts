"""Plane Alerts v6.3.0 — Private AI Ops v2 comprehensive unit & security tests."""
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

from app.admin.ai_ops_routes_v63 import SESSION_COOKIE_NAME, router as ai_ops_router
from app.config import settings
from app.private_ai_ops_v63.key_router import (
    AllProviderKeysExhaustedError,
    ContextPreservingAIRouter,
    ConversationCheckpoint,
    MultiProviderKeyPool,
    RECOMMENDED_MODELS_BY_PROVIDER,
)
from app.private_ai_ops_v63.replay_simulator import (
    ReplayScenario,
    run_full_replay_verification,
    validate_realistic_aircraft_state,
)
from app.private_ai_ops_v63.task_runner import (
    create_daily_github_backup,
    execute_assigned_task,
    find_resumable_tasks,
)
from app.private_ai_ops_v63.triage_engine import (
    classify_record_kind,
    investigate_unhelpful_report,
    run_triage_and_optimize,
)
from app.version import PREDICTION_VERSION, VERSION


def _sample_all_keys_blob() -> str:
    lines = ["# Cloudflare"]
    for i in range(1, 3):
        lines.append(f"CLOUDFLARE_ACCOUNT_ID_{i}=cf_acct_{i}")
        lines.append(f"CLOUDFLARE_API_KEY_{i}=cf_key_{i}")
    for i in range(1, 9):
        lines.append(f"GEMINI_API_KEY_{i}=gem_key_{i}")
    for i in range(1, 6):
        lines.append(f"GROQ_API_KEY_{i}=groq_key_{i}")
    for i in range(1, 10):
        lines.append(f"MISTRAL_API_KEY_{i}=mis_key_{i}")
    for i in range(1, 30):
        lines.append(f"OPENROUTER_API_KEY_{i}=or_key_{i}")
    lines.append("ZAI_API_KEY_1=zai_key_1")
    lines.append("COHERE_API_KEY_1=coh_key_1")
    return "\n".join(lines)


def test_v63_version_pin_and_all_keys_parsing() -> None:
    assert VERSION == "6.6.0"
    assert PREDICTION_VERSION == "5.3-3d-proximity-age-aware"

    pool = MultiProviderKeyPool.from_env(environ={}, all_keys_blob=_sample_all_keys_blob())
    assert pool.count("openrouter") == 29
    assert pool.count("mistral") == 9
    assert pool.count("gemini") == 8
    assert pool.count("groq") == 5
    assert pool.count("cloudflare") == 2
    assert pool.count("zai") == 1
    assert pool.count("cohere") == 1
    assert pool.total_keys() == 55

    # Cloudflare keys paired with exact account IDs
    cf = pool.credentials("cloudflare")
    assert cf[0].account_id == "cf_acct_1"
    assert cf[1].account_id == "cf_acct_2"

    # Health summary must NEVER expose any raw key value
    summary_json = json.dumps(pool.health_summary())
    assert "or_key_1" not in summary_json
    assert "gem_key_1" not in summary_json
    assert "cf_key_1" not in summary_json
    assert RECOMMENDED_MODELS_BY_PROVIDER["openrouter"][0]["id"] != "openrouter/free"


def test_zero_context_loss_key_rotation_and_exhaustion_checkpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    blob = "OPENROUTER_API_KEY_1=or_one\nOPENROUTER_API_KEY_2=or_two\n"
    pool = MultiProviderKeyPool.from_env(environ={}, all_keys_blob=blob)
    router = ContextPreservingAIRouter(pool)

    seen_auth: list[str] = []
    seen_msgs: list[list[dict[str, str]]] = []

    async def fake_post(self: httpx.AsyncClient, url: str, headers=None, json=None, **kwargs):
        auth = (headers or {}).get("Authorization", "")
        seen_auth.append(auth)
        seen_msgs.append(list((json or {}).get("messages") or []))
        req = httpx.Request("POST", url)
        if "or_one" in auth:
            return httpx.Response(429, headers={"Retry-After": "90"}, text="rate limited", request=req)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "Turn reply preserved"}}]},
            request=req,
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

    ckpt = ConversationCheckpoint(
        provider="openrouter",
        model="anthropic/claude-fable-5.2",
        messages=[{"role": "user", "content": "Prior context message"}],
    )
    reply, ckpt = asyncio.run(router.complete_turn(ckpt, "Next step please"))

    assert reply == "Turn reply preserved"
    assert len(seen_auth) == 2
    assert "or_one" in seen_auth[0] and "or_two" in seen_auth[1]
    # Exact same canonical context was replayed to key #2 (zero context lost!)
    assert seen_msgs[0] == seen_msgs[1]
    assert ckpt.last_key_label == "OPENROUTER_API_KEY_2"

    # Now simulate ALL keys rate-limited -> raises AllProviderKeysExhaustedError with checkpoint
    async def all_429(self: httpx.AsyncClient, url: str, headers=None, json=None, **kwargs):
        return httpx.Response(429, headers={"Retry-After": "120"}, text="rate limited", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", all_429)
    with pytest.raises(AllProviderKeysExhaustedError) as exc_info:
        asyncio.run(router.complete_turn(ckpt, "Another turn"))
    assert exc_info.value.provider == "openrouter"
    assert exc_info.value.resume_after_epoch > time.time()
    assert len(exc_info.value.checkpoint.messages) >= 3


def test_triage_sorts_investigates_false_unhelpful_and_optimizes_folders(tmp_path: pathlib.Path) -> None:
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir(parents=True)

    # 1. Real trajectory_changed bug
    (raw_dir / "traj1.json").write_text(json.dumps({
        "case_id": "C1",
        "event_id": "E1",
        "trajectory_changed": True,
        "eta_error_s": 78.0,
        "aircraft_type": "B738",
        "callsign": "THY101",
    }), encoding="utf-8")

    # 2. Likely FALSE unhelpful mark (accurate pass within CPA & <=25s ETA error, clear LOS)
    (raw_dir / "false_unhelpful.json").write_text(json.dumps({
        "case_id": "C2",
        "event_id": "E2",
        "user_feedback": "wrong_timing_path",
        "cpa_km": 3.2,
        "radius_km": 15.0,
        "eta_error_s": 8.0,
        "terrain_los_status": "clear",
        "elevation_deg": 24.0,
        "aircraft_type": "A320",
        "callsign": "DLH202",
    }), encoding="utf-8")

    # 3. Valid unhelpful bug (terrain blocked not caught)
    (raw_dir / "valid_unhelpful.json").write_text(json.dumps({
        "case_id": "C3",
        "event_id": "E3",
        "user_feedback": "terrain_blocked",
        "terrain_los_status": "clear",
        "aircraft_type": "GLEX",
        "callsign": "BKI301",
    }), encoding="utf-8")

    assert classify_record_kind({"user_feedback": "unsure"}) == "user_unhelpful"
    assert investigate_unhelpful_report({
        "user_feedback": "wrong_timing_path",
        "cpa_km": 2.5,
        "radius_km": 15.0,
        "eta_error_s": 5.0,
        "terrain_los_status": "clear",
        "elevation_deg": 30.0,
    })["verdict"] == "likely_false_mark"

    summary = asyncio.run(run_triage_and_optimize(tmp_path, use_ai=False, delete_reviewed_raw=True))
    assert summary.scanned_files == 3
    assert summary.actionable_candidates == 2
    assert summary.false_unhelpful_count == 1
    assert summary.deleted_raw_files == 3
    assert list(raw_dir.glob("*.json")) == []
    assert len(list((tmp_path / "false_reports").glob("*.json"))) == 1
    assert len(list((tmp_path / "to_be_reviewed").rglob("PL-*.json"))) == 2
    assert (tmp_path / "ai_ops" / "queue.json").exists()


def test_replay_simulator_enforces_realistic_aviation_bounds_and_parallel_random_locations() -> None:
    # Broken 1,000 ft (305m) cruise jet must be clamped to >= 460m AGL (~1,500 ft)
    ok, _, clamped = validate_realistic_aircraft_state(
        scenario_kind="pass_geometry",
        altitude_agl_m=200.0,
        ground_speed_kts=80.0,
        vertical_rate_mps=0.0,
    )
    assert ok is True
    assert clamped["altitude_agl_m"] >= 460.0
    assert clamped["ground_speed_kts"] >= 150.0

    # Terrain LOS blocked scenario must pass exact x3 AND 5 randomized parallel locations
    sc = ReplayScenario(
        scenario_kind="terrain_los",
        expected_notify=False,
        initial_distance_km=10.0,
        altitude_agl_m=480.0,
        ground_speed_kts=210.0,
        ridge_distance_km=4.5,
        ridge_height_agl_m=420.0,
    )
    rep = run_full_replay_verification(sc, exact_repeats=3, randomized_trials=5)
    assert rep.all_passed is True
    assert len(rep.exact_runs) == 3
    assert len(rep.randomized_trials) == 5
    # Must test 5 distinct real-world cities
    assert len({t["location"] for t in rep.randomized_trials}) == 5


def test_task_runner_pauses_on_rate_limit_auto_resumes_and_creates_daily_backup(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir(parents=True)
    (raw_dir / "t1.json").write_text(json.dumps({
        "case_id": "C10",
        "event_id": "E10",
        "user_feedback": "terrain_blocked",
        "terrain_los_status": "clear",
        "aircraft_type": "A320",
    }), encoding="utf-8")
    triage = asyncio.run(run_triage_and_optimize(tmp_path, use_ai=False))
    task_id = triage.candidates[0]["id"]

    pool = MultiProviderKeyPool.from_env(environ={}, all_keys_blob="OPENROUTER_API_KEY_1=or_k1\n")

    # First run: rate-limited -> pauses cleanly with resume_after_epoch
    async def rate_limited_post(self: httpx.AsyncClient, url: str, **kwargs):
        return httpx.Response(429, headers={"Retry-After": "10"}, text="rate limited", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", rate_limited_post)
    paused = asyncio.run(execute_assigned_task(tmp_path, task_id=task_id, pool=pool, provider="openrouter"))
    assert paused["status"] == "paused_rate_limit"
    assert paused["resume_after_epoch"] > 0

    # Once reset epoch passes, find_resumable_tasks returns it
    ready = find_resumable_tasks(tmp_path, now_epoch=paused["resume_after_epoch"] + 5)
    assert len(ready) == 1 and ready[0]["task_id"] == task_id

    # Reset cooldowns on fresh pool & return valid AI responses -> completes + double-check + replay!
    async def ok_post(self: httpx.AsyncClient, url: str, **kwargs):
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps({"approved": True, "confidence": 0.95, "root_cause": "verified"})}}]},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", ok_post)
    # Fast-forward task checkpoint cooldowns as if reset window elapsed
    task_file = tmp_path / "ai_ops" / "tasks" / f"{task_id}.json"
    td = json.loads(task_file.read_text(encoding="utf-8"))
    td["checkpoint"]["key_cooldowns"] = {}
    task_file.write_text(json.dumps(td), encoding="utf-8")

    fresh_pool = MultiProviderKeyPool.from_env(environ={}, all_keys_blob="OPENROUTER_API_KEY_1=or_k1\n")
    done = asyncio.run(execute_assigned_task(tmp_path, task_id=task_id, pool=fresh_pool, provider="openrouter"))
    assert done["status"] == "fixed"
    assert done["replay_report"]["all_passed"] is True
    assert (tmp_path / "fixed" / f"{task_id}.json").exists()

    snap = create_daily_github_backup(tmp_path, pool=fresh_pool)
    assert snap.exists()
    snap_text = snap.read_text(encoding="utf-8")
    assert "or_k1" not in snap_text


def test_ai_ops_dashboard_secure_httponly_cookie_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "admin_password", "super-secret-gh-pass")
    monkeypatch.setenv("ALL_KEYS", _sample_all_keys_blob())

    app = FastAPI()
    app.include_router(ai_ops_router)
    client = TestClient(app)

    # HTML must NEVER contain the password or store it in localStorage/sessionStorage
    page = client.get("/ai-ops")
    assert page.status_code == 200
    assert "super-secret-gh-pass" not in page.text
    assert "localStorage" not in page.text
    assert "sessionStorage" not in page.text
    assert "tabler" in page.text.lower()

    # Unauthenticated overview must fail closed with 401
    assert client.get("/ai-ops/api/overview").status_code == 401

    # Wrong password rejected
    assert client.post("/ai-ops/api/login", json={"password": "wrong"}).status_code == 401

    # Valid password sets HttpOnly SameSite=strict cookie and unlocks endpoints
    login = client.post("/ai-ops/api/login", json={"password": "super-secret-gh-pass"})
    assert login.status_code == 200
    set_cookie = login.headers.get("set-cookie", "").lower()
    assert SESSION_COOKIE_NAME in set_cookie
    assert "httponly" in set_cookie
    assert "samesite=strict" in set_cookie
    assert "super-secret-gh-pass" not in set_cookie

    overview = client.get("/ai-ops/api/overview")
    assert overview.status_code == 200
    body = overview.json()
    assert body["provider_pool"]["total_keys"] == 55
    assert "or_key_1" not in json.dumps(body)

    manifest = client.get("/ai-ops/api/transfer-manifest")
    assert manifest.status_code == 200
    assert manifest.json()["provider_key_counts"]["openrouter"] == 29
    assert "or_key_1" not in manifest.text


def test_ai_ops_persistent_github_token_and_daily_gmt3_auto_triage_schedule(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timezone
    from app.private_ai_ops_v63.settings_store import (
        get_effective_github_token,
        public_ai_ops_settings,
        save_ai_ops_settings,
        settings_file_path,
        should_trigger_auto_triage,
    )

    monkeypatch.setattr(settings, "admin_password", "super-secret-gh-pass")
    monkeypatch.setenv("PREDICTION_LAB_ROOT", str(tmp_path))

    # Default schedule is 00:00 GMT+3 (+03:00)
    pub0 = public_ai_ops_settings(tmp_path)
    assert pub0["auto_triage_enabled"] is True
    assert pub0["auto_triage_time"] == "00:00"
    assert pub0["auto_triage_tz_offset"] == "+03:00"

    # 20:59 UTC = 23:59 GMT+3 -> not due yet
    due_before, _ = should_trigger_auto_triage(pub0, now_utc=datetime(2026, 11, 29, 20, 59, tzinfo=timezone.utc))
    assert due_before is False
    # 21:00 UTC = 00:00 GMT+3 (next local day 2026-11-30) -> due!
    due_at, local_date = should_trigger_auto_triage(pub0, now_utc=datetime(2026, 11, 29, 21, 0, tzinfo=timezone.utc))
    assert due_at is True
    assert local_date == "2026-11-30"
    # After recording last_auto_triage_date, must not fire twice on the same day
    pub_ran = dict(pub0, last_auto_triage_date=local_date)
    due_again, _ = should_trigger_auto_triage(pub_ran, now_utc=datetime(2026, 11, 29, 21, 5, tzinfo=timezone.utc))
    assert due_again is False

    # Saving GitHub token encrypts it at rest and never leaks plaintext in file or API
    pub1 = save_ai_ops_settings(
        {
            "auto_triage_provider": "gemini",
            "auto_triage_model": "gemini-4-neon",
            "auto_triage_time": "00:00",
            "auto_triage_tz_offset": "+03:00",
        },
        github_token="github_pat_11ABCDEF9999SECRET",
        lab_root=tmp_path,
    )
    assert pub1["github_token_configured"] is True
    assert pub1["github_token_source"] == "dashboard_saved"
    assert "github_pat_11ABCDEF9999SECRET" not in json.dumps(pub1)
    assert "github_pat_11ABCDEF9999SECRET" not in settings_file_path(tmp_path).read_text(encoding="utf-8")

    tok, src = get_effective_github_token(tmp_path)
    assert tok == "github_pat_11ABCDEF9999SECRET"
    assert src == "dashboard_saved"

    # API endpoint requires auth, persists changes, and clears token cleanly
    app = FastAPI()
    app.include_router(ai_ops_router)
    client = TestClient(app)
    assert client.post("/ai-ops/api/settings", json={"auto_triage_provider": "groq"}).status_code == 401

    assert client.post("/ai-ops/api/login", json={"password": "super-secret-gh-pass"}).status_code == 200
    resp = client.post(
        "/ai-ops/api/settings",
        json={
            "auto_triage_provider": "mistral",
            "auto_triage_model": "mistral-large-4",
            "auto_triage_time": "01:30",
            "auto_triage_tz_offset": "+03:00",
            "clear_github_token": True,
        },
    )
    assert resp.status_code == 200
    s_out = resp.json()["settings"]
    assert s_out["auto_triage_provider"] == "mistral"
    assert s_out["auto_triage_model"] == "mistral-large-4"
    assert s_out["auto_triage_time"] == "01:30"
    assert s_out["github_token_configured"] is False


def test_v64_live_triage_100_rating_side_clue_and_railway_fallback(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.admin import ai_ops_routes_v63 as routes_mod
    from app.private_ai_ops_v63.replay_simulator import replicate_same_conditions_clue

    # 1. Same-condition replication is explicitly an advisory side clue
    clue = replicate_same_conditions_clue({
        "id": "iss-deadbeef01",
        "sample_record": {"user_feedback": "terrain_blocked", "terrain_los_status": "clear", "altitude_m": 500.0},
    })
    assert clue["advisory_only"] is True
    assert "side clue" in clue["note"].lower()

    # 2. Live Main Admin /100 Prediction Lab issues appear in /ai-ops/api/overview WITHOUT Start Triage
    monkeypatch.setattr(settings, "admin_password", "super-secret-gh-pass")
    monkeypatch.setenv("PREDICTION_LAB_ROOT", str(tmp_path))
    monkeypatch.setenv("ALL_KEYS", _sample_all_keys_blob())

    fake_live_queue = {
        "issues": [{
            "issue_id": "iss-aabbccdd1122",
            "fingerprint": "aabbccdd1122",
            "problem_class": "TERRAIN_VISIBILITY",
            "reason_code": "terrain_blocked",
            "feedback_reason": "terrain_blocked",
            "priority_score": 88,
            "priority_band": "P1_HIGH",
            "priority_label": "High Priority",
            "status": "open",
            "occurrence_count": 4,
            "title": "Terrain blocked pass at 4,200 ft",
            "priority_reasons": ["Repeating bug (4x)", "Terrain feedback"],
            "user_notes": ["Hill blocked view"],
            "sample_case_ids": ["C99"],
            "latest_snapshot": {"altitude_m": 500.0, "cpa_km": 4.2},
            "last_seen_at": "2026-11-29T12:00:00Z",
        }],
    }
    monkeypatch.setattr(routes_mod, "build_triage_queue", lambda include_closed=True: fake_live_queue)

    app = FastAPI()
    app.include_router(ai_ops_router)
    client = TestClient(app)
    assert client.post("/ai-ops/api/login", json={"password": "super-secret-gh-pass"}).status_code == 200

    ov = client.get("/ai-ops/api/overview")
    assert ov.status_code == 200
    cands = ov.json()["queue"]["candidates"]
    assert any(c["id"] == "iss-aabbccdd1122" and c["priority_score"] == 88 for c in cands)

    # 3. Assign AI on live iss-* succeeds via Railway background execution even with NO GitHub token
    monkeypatch.setattr(routes_mod, "_spawn_railway_background_job", lambda key, coro: (coro.close(), {"job_key": key, "status": "running"})[1])
    assign_resp = client.post(
        "/ai-ops/api/assign",
        json={"task_id": "iss-aabbccdd1122", "provider": "openrouter", "model": "anthropic/claude-fable-5.2"},
    )
    assert assign_resp.status_code == 200
    assert assign_resp.json()["dispatch"]["dispatched"] is True
    assert assign_resp.json()["dispatch"]["mode"] == "railway_background"

    # 4. Trigger triage works via Railway fallback even with NO GitHub token
    trig_resp = client.post("/ai-ops/api/trigger", json={"action": "triage"})
    assert trig_resp.status_code == 200
    assert trig_resp.json()["dispatch"]["dispatched"] is True
    assert trig_resp.json()["dispatch"]["mode"] == "railway_background"

    # 5. Test GitHub endpoint returns structured message when no token configured
    test_gh = client.post("/ai-ops/api/test-github")
    assert test_gh.status_code == 200
    assert test_gh.json()["ok"] is False


def test_private_ai_ops_workflow_yaml_valid_and_modal_popup_safe() -> None:
    import yaml

    wf_path = pathlib.Path(__file__).resolve().parent.parent / ".github" / "workflows" / "private-ai-ops-v2.yml"
    parsed = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    triggers = parsed.get("on") or parsed.get(True) or {}
    assert "workflow_dispatch" in triggers
    assert "schedule" in triggers

    html_path = pathlib.Path(__file__).resolve().parent.parent / "app" / "admin" / "static" / "ai_ops.html"
    html = html_path.read_text(encoding="utf-8")
    assert "tabler.Modal" not in html
    assert 'openModal("assignModal")' in html



