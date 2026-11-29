"""Plane Alerts v6.3 — Private AI Ops v2 Web Dashboard & Secure Cookie Auth API.

Serves `/ai-ops` (Tabler human-made UI) and `/ai-ops/api/*`.
Admin authentication uses `ADMIN_PASSWORD` (from GitHub Secrets -> Railway env)
strictly on the backend via `hmac.compare_digest` and issues an `HttpOnly; SameSite=Strict`
HMAC-signed session cookie. The password is NEVER stored in or exposed to the frontend.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import pathlib
import time
from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from app.config import settings
from app.private_ai_ops_v63 import DATA_BRANCH_NAME, PRIVATE_AI_OPS_VERSION
from app.private_ai_ops_v63.key_router import (
    DEFAULT_PROVIDER_ORDER,
    MultiProviderKeyPool,
    RECOMMENDED_MODELS_BY_PROVIDER,
)
from app.private_ai_ops_v63.settings_store import (
    get_effective_github_token,
    load_ai_ops_settings,
    public_ai_ops_settings,
    save_ai_ops_settings,
    should_trigger_auto_triage,
    sync_schedule_to_github,
)
from app.version import VERSION

logger = logging.getLogger(__name__)
router = APIRouter(tags=["private-ai-ops-v2"])

SESSION_COOKIE_NAME = "plane_ai_ops_session"
SESSION_TTL_SECONDS = 86400  # 24 hours
_AI_OPS_HTML_PATH = pathlib.Path(__file__).resolve().parent / "static" / "ai_ops.html"
_DEFAULT_REPO = os.environ.get("GITHUB_REPOSITORY", "xtenrore/Plane-Alerts").strip() or "xtenrore/Plane-Alerts"


def _session_secret() -> str:
    return settings.admin_password.strip()


def make_ai_ops_session_cookie(ttl_s: int = SESSION_TTL_SECONDS) -> str:
    """Create a backend-signed session token (`exp.sig`) without embedding the password."""
    secret = _session_secret()
    if not secret:
        raise RuntimeError("ADMIN_PASSWORD must be configured")
    exp = str(int(time.time()) + max(60, int(ttl_s)))
    sig = hmac.new(
        secret.encode("utf-8"),
        f"plane-ai-ops-v2:{exp}".encode("utf-8"),
        hashlib.sha256,
    ).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
    return f"{exp}.{sig_b64}"


def verify_ai_ops_session_cookie(token: str) -> bool:
    secret = _session_secret()
    if not secret or not token or "." not in token:
        return False
    exp_str, supplied_sig = token.split(".", 1)
    try:
        exp = int(exp_str)
    except ValueError:
        return False
    if exp < int(time.time()):
        return False
    expected = hmac.new(
        secret.encode("utf-8"),
        f"plane-ai-ops-v2:{exp_str}".encode("utf-8"),
        hashlib.sha256,
    ).digest()
    expected_b64 = base64.urlsafe_b64encode(expected).decode("ascii").rstrip("=")
    return hmac.compare_digest(expected_b64, supplied_sig)


def _is_request_authenticated(request: Request) -> bool:
    secret = _session_secret()
    if not secret:
        return False
    cookie_val = request.cookies.get(SESSION_COOKIE_NAME, "")
    if verify_ai_ops_session_cookie(cookie_val):
        return True
    # Also allow root Basic auth for programmatic clients
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(auth.split(" ", 1)[1]).decode("utf-8")
            _, password = decoded.split(":", 1)
        except Exception:
            password = ""
        if hmac.compare_digest(password, secret):
            return True
    return False


async def require_ai_ops_admin(request: Request) -> None:
    if not _is_request_authenticated(request):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
        )


def _local_lab_root() -> pathlib.Path:
    return pathlib.Path(os.environ.get("PREDICTION_LAB_ROOT", "/data/prediction_lab"))


def _github_token() -> str:
    tok, _ = get_effective_github_token(_local_lab_root())
    return tok


async def _fetch_queue_from_github_or_local() -> tuple[dict[str, Any], str]:
    """Read `prediction_lab/ai_ops/queue.json` from GitHub `prediction-lab-data` first, falling back locally."""
    headers = {"Accept": "application/vnd.github.raw+json", "User-Agent": "PlaneAlerts-AIOps/6.3"}
    tok = _github_token()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"

    url = f"https://api.github.com/repos/{_DEFAULT_REPO}/contents/prediction_lab/ai_ops/queue.json?ref={DATA_BRANCH_NAME}"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict):
                    return data, f"github:{_DEFAULT_REPO}@{DATA_BRANCH_NAME}"
    except Exception as exc:
        logger.debug("ai_ops_github_queue_fetch_fallback err=%s", type(exc).__name__)

    local_q = _local_lab_root() / "ai_ops" / "queue.json"
    if local_q.exists():
        try:
            data = json.loads(local_q.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data, f"local:{local_q}"
        except Exception:
            pass

    return {
        "schema": "plane-alerts-private-ai-ops-queue-v2",
        "version": VERSION,
        "updated_at": "",
        "counts": {
            "total_candidates": 0,
            "waiting_to_be_fixed": 0,
            "in_progress": 0,
            "paused_rate_limit": 0,
            "fixed": 0,
            "false_unhelpful": 0,
            "manual": 0,
        },
        "candidates": [],
    }, "empty"


async def _dispatch_github_workflow(inputs: dict[str, str]) -> dict[str, Any]:
    tok = _github_token()
    if not tok:
        return {
            "dispatched": False,
            "mode": "token_required",
            "message": (
                "No GitHub API Token saved yet. Paste a fine-grained GitHub PAT (with Actions: Write + Contents: Write) "
                "in the 'GitHub API & Auto-Triage Schedule' box below and click Save Permanently."
            ),
        }
    url = f"https://api.github.com/repos/{_DEFAULT_REPO}/actions/workflows/private-ai-ops-v2.yml/dispatches"
    headers = {
        "Authorization": f"Bearer {tok}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "PlaneAlerts-AIOps/6.3",
    }
    async with httpx.AsyncClient(timeout=httpx.Timeout(15.0)) as client:
        resp = await client.post(url, headers=headers, json={"ref": "main", "inputs": inputs})
    if resp.status_code in (201, 204):
        return {
            "dispatched": True,
            "mode": "github_actions",
            "message": "Dispatched to GitHub Actions (runs autonomously — you can close your phone).",
            "actions_url": f"https://github.com/{_DEFAULT_REPO}/actions/workflows/private-ai-ops-v2.yml",
        }
    return {
        "dispatched": False,
        "mode": "dispatch_error",
        "status_code": resp.status_code,
        "message": f"GitHub Actions dispatch returned HTTP {resp.status_code}. Check that your token has Actions: Write permission.",
    }


async def run_auto_triage_scheduler_tick(lab_root: pathlib.Path | None = None) -> bool:
    """Single tick for daily auto-triage (default 00:00 GMT+3); returns True if dispatched."""
    root = lab_root or _local_lab_root()
    cfg = load_ai_ops_settings(root)
    due, local_date = should_trigger_auto_triage(cfg)
    if not due:
        return False
    provider = str(cfg.get("auto_triage_provider") or "openrouter")
    model = str(cfg.get("auto_triage_model") or "")
    res = await _dispatch_github_workflow(
        {"mode": "triage", "task_id": "", "provider": provider, "model": model}
    )
    status_msg = f"dispatched ({provider}/{model})" if res.get("dispatched") else str(res.get("message") or "skipped")
    save_ai_ops_settings(
        {"last_auto_triage_date": local_date, "last_auto_triage_status": status_msg},
        lab_root=root,
    )
    logger.info("ai_ops_daily_auto_triage date=%s dispatched=%s provider=%s model=%s", local_date, res.get("dispatched"), provider, model)
    return bool(res.get("dispatched"))


async def ai_ops_scheduler_loop() -> None:
    """Background loop checking every 60s whether the user's configured daily auto-triage time is due."""
    while True:
        try:
            await run_auto_triage_scheduler_tick()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("ai_ops_scheduler_tick_error err=%s", type(exc).__name__)
        await asyncio.sleep(60.0)


class LoginPayload(BaseModel):
    password: str = Field(..., min_length=1, max_length=256)


class AssignTaskPayload(BaseModel):
    task_id: str = Field(..., min_length=2, max_length=64)
    provider: str = Field(default="openrouter", min_length=2, max_length=32)
    model: str = Field(default="", max_length=128)


class ManualModePayload(BaseModel):
    task_id: str = Field(..., min_length=2, max_length=64)


class OpsActionPayload(BaseModel):
    action: str = Field(..., pattern="^(triage|resume|backup)$")
    provider: str = Field(default="", max_length=32)
    model: str = Field(default="", max_length=128)


class SettingsUpdatePayload(BaseModel):
    github_token: str | None = Field(default=None, max_length=512)
    clear_github_token: bool = False
    auto_triage_enabled: bool | None = None
    auto_triage_time: str | None = Field(default=None, max_length=10)
    auto_triage_tz_offset: str | None = Field(default=None, max_length=10)
    auto_triage_provider: str | None = Field(default=None, max_length=32)
    auto_triage_model: str | None = Field(default=None, max_length=128)


@router.get("/ai-ops", response_class=HTMLResponse)
async def ai_ops_dashboard_page() -> HTMLResponse:
    if not _AI_OPS_HTML_PATH.exists():
        raise HTTPException(status_code=500, detail="AI Ops dashboard template missing")
    return HTMLResponse(
        content=_AI_OPS_HTML_PATH.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/ai-ops/api/session")
async def ai_ops_session_status(request: Request) -> dict[str, Any]:
    return {
        "authenticated": _is_request_authenticated(request),
        "password_configured": bool(_session_secret()),
        "version": VERSION,
        "ai_ops_version": PRIVATE_AI_OPS_VERSION,
    }


@router.post("/ai-ops/api/login")
async def ai_ops_login(payload: LoginPayload, request: Request, response: Response) -> dict[str, Any]:
    configured = _session_secret()
    if not configured:
        raise HTTPException(status_code=503, detail="ADMIN_PASSWORD is not configured on this server")
    if not hmac.compare_digest(payload.password, configured):
        raise HTTPException(status_code=401, detail="Invalid admin password")
    token = make_ai_ops_session_cookie()
    is_https = (
        request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto", "").lower() == "https"
    )
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        secure=is_https,
        samesite="strict",
        path="/",
    )
    return {"authenticated": True, "version": VERSION}


@router.post("/ai-ops/api/logout")
async def ai_ops_logout(response: Response) -> dict[str, Any]:
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return {"authenticated": False}


@router.get("/ai-ops/api/overview", dependencies=[Depends(require_ai_ops_admin)])
async def ai_ops_overview() -> dict[str, Any]:
    queue, source = await _fetch_queue_from_github_or_local()
    pool = MultiProviderKeyPool.from_env()
    pub_settings = public_ai_ops_settings(_local_lab_root())
    return {
        "version": VERSION,
        "ai_ops_version": PRIVATE_AI_OPS_VERSION,
        "repository": _DEFAULT_REPO,
        "data_branch": DATA_BRANCH_NAME,
        "queue_source": source,
        "github_dispatch_ready": bool(pub_settings["github_token_configured"]),
        "settings": pub_settings,
        "queue": queue,
        "provider_pool": pool.health_summary(),
        "provider_order": list(DEFAULT_PROVIDER_ORDER),
        "recommended_models": RECOMMENDED_MODELS_BY_PROVIDER,
    }


@router.post("/ai-ops/api/settings", dependencies=[Depends(require_ai_ops_admin)])
async def ai_ops_save_settings_endpoint(payload: SettingsUpdatePayload) -> dict[str, Any]:
    updates = payload.model_dump(exclude_none=True, exclude={"github_token", "clear_github_token"})
    try:
        pub = save_ai_ops_settings(
            updates,
            github_token=payload.github_token,
            clear_github_token=payload.clear_github_token,
            lab_root=_local_lab_root(),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    tok = _github_token()
    synced = await sync_schedule_to_github(pub, token=tok, repo=_DEFAULT_REPO) if tok else False
    return {
        "ok": True,
        "settings": pub,
        "github_schedule_synced": synced,
    }


@router.post("/ai-ops/api/assign", dependencies=[Depends(require_ai_ops_admin)])
async def ai_ops_assign_task(payload: AssignTaskPayload) -> dict[str, Any]:
    provider = payload.provider.lower().strip()
    if provider not in DEFAULT_PROVIDER_ORDER:
        raise HTTPException(status_code=400, detail=f"Unsupported provider: {provider}")
    pool = MultiProviderKeyPool.from_env()
    model = payload.model.strip() or pool.default_model(provider)
    dispatch = await _dispatch_github_workflow(
        {
            "mode": "run-task",
            "task_id": payload.task_id.strip(),
            "provider": provider,
            "model": model,
        }
    )
    return {
        "ok": True,
        "task_id": payload.task_id.strip(),
        "provider": provider,
        "model": model,
        "provider_key_count": pool.count(provider),
        "dispatch": dispatch,
    }


@router.post("/ai-ops/api/manual", dependencies=[Depends(require_ai_ops_admin)])
async def ai_ops_mark_manual(payload: ManualModePayload) -> dict[str, Any]:
    return {
        "ok": True,
        "task_id": payload.task_id.strip(),
        "mode": "manual",
        "local_command": f"python scripts/private_ai_ops_v2.py run-task --lab-root prediction_lab --task-id {payload.task_id.strip()} --run-pytest",
    }


@router.post("/ai-ops/api/trigger", dependencies=[Depends(require_ai_ops_admin)])
async def ai_ops_trigger_action(payload: OpsActionPayload) -> dict[str, Any]:
    pub = public_ai_ops_settings(_local_lab_root())
    provider = (payload.provider or pub["auto_triage_provider"] or "openrouter").lower().strip()
    model = (payload.model or pub["auto_triage_model"] or "").strip()
    dispatch = await _dispatch_github_workflow(
        {
            "mode": payload.action,
            "task_id": "",
            "provider": provider,
            "model": model,
        }
    )
    return {"ok": True, "action": payload.action, "provider": provider, "model": model, "dispatch": dispatch}


@router.get("/ai-ops/api/transfer-manifest", dependencies=[Depends(require_ai_ops_admin)])
async def ai_ops_transfer_manifest() -> dict[str, Any]:
    """Secret-free portable manifest for migrating Plane Alerts to a new Railway account."""
    pool = MultiProviderKeyPool.from_env()
    queue, source = await _fetch_queue_from_github_or_local()
    return {
        "schema": "plane-alerts-account-transfer-manifest-v2",
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "version": VERSION,
        "repository": _DEFAULT_REPO,
        "data_branch": DATA_BRANCH_NAME,
        "queue_source": source,
        "queue_counts": queue.get("counts") or {},
        "required_github_secrets": [
            "ALL_KEYS",
            "ADMIN_PASSWORD",
            "TELEGRAM_BOT_TOKEN",
            "RAILWAY_API_TOKEN",
        ],
        "provider_key_counts": {
            p: info["total_keys"]
            for p, info in (pool.health_summary().get("providers") or {}).items()
        },
        "transfer_steps": [
            "1. Create a new Railway project and generate a new RAILWAY_API_TOKEN.",
            "2. Update RAILWAY_API_TOKEN in GitHub Repository Secrets.",
            "3. Push to main or run `Deploy Plane Alerts to Railway` — ALL_KEYS and ADMIN_PASSWORD sync automatically.",
            "4. All Prediction Lab data, triage queues, and daily backups remain intact on GitHub branch `prediction-lab-data`.",
        ],
    }
