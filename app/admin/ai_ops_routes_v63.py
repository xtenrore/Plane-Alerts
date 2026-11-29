"""Plane Alerts v6.4 — Private AI Ops v2 Web Dashboard, Live /100 Triage Merge & Zero-Failure Execution.

- Serves `/ai-ops` (Tabler human-made UI) and `/ai-ops/api/*`.
- Automatically merges Main Admin's live Prediction Lab `/100` priority queue
  (`app.prediction_lab_triage_v61.build_triage_queue`) with GitHub `prediction-lab-data`
  so all issues with their `XX / 100` rating appear immediately without clicking Start Triage.
- Admin auth uses `ADMIN_PASSWORD` strictly on the backend via `hmac.compare_digest`
  and issues an `HttpOnly; SameSite=Strict` HMAC-signed cookie (never stored in frontend).
- Fixes GitHub API calls (`X-GitHub-Api-Version: 2022-11-28`, exact error messages,
  `/ai-ops/api/test-github` diagnostics) AND automatically runs tasks/triage/backups in a
  persistent Railway background `asyncio.Task` using Railway's `ALL_KEYS` whenever GitHub
  Actions dispatch is unavailable or for live Railway `iss-...` issues.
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
from app.prediction_lab_triage_v61 import build_triage_queue
from app.private_ai_ops_v63 import DATA_BRANCH_NAME, PRIVATE_AI_OPS_VERSION
from app.private_ai_ops_v63.key_router import (
    AUTO_FREE_MODEL,
    AUTO_FREE_PROVIDER,
    DEFAULT_PROVIDER_ORDER,
    FREE_TIER_MODELS_BY_PROVIDER,
    FREE_TIER_PROVIDER_PRIORITY,
    MultiProviderKeyPool,
    RECOMMENDED_MODELS_BY_PROVIDER,
    get_shared_key_pool,
    is_auto_free_provider,
)
from app.private_ai_ops_v63.settings_store import (
    get_effective_github_token,
    load_ai_ops_settings,
    public_ai_ops_settings,
    save_ai_ops_settings,
    should_trigger_auto_triage,
    sync_schedule_to_github,
)
from app.private_ai_ops_v63.task_runner import (
    create_daily_github_backup,
    execute_assigned_task,
    find_resumable_tasks,
)
from app.private_ai_ops_v63.triage_engine import run_triage_and_optimize
from app.version import VERSION

logger = logging.getLogger(__name__)
router = APIRouter(tags=["private-ai-ops-v2"])

SESSION_COOKIE_NAME = "plane_ai_ops_session"
SESSION_TTL_SECONDS = 86400  # 24 hours
_AI_OPS_HTML_PATH = pathlib.Path(__file__).resolve().parent / "static" / "ai_ops.html"
_DEFAULT_REPO = os.environ.get("GITHUB_REPOSITORY", "xtenrore/Plane-Alerts").strip() or "xtenrore/Plane-Alerts"
_GITHUB_API_VERSION = "2022-11-28"
_BG_TASKS: dict[str, dict[str, Any]] = {}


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


def _gh_headers(token: str, *, accept: str = "application/vnd.github+json") -> dict[str, str]:
    headers = {
        "Accept": accept,
        "User-Agent": f"PlaneAlerts-AIOps/{VERSION}",
        "X-GitHub-Api-Version": _GITHUB_API_VERSION,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _extract_gh_error(resp: httpx.Response) -> str:
    try:
        data = resp.json()
        if isinstance(data, dict) and data.get("message"):
            return str(data["message"])
    except Exception:
        pass
    return (resp.text or "")[:200] or f"HTTP {resp.status_code}"


def _triage_band_to_priority(band: str, score: int) -> str:
    b = (band or "").upper()
    if b in ("P0_CRITICAL", "P1_HIGH") or score >= 70:
        return "high"
    if b == "P2_MEDIUM" or score >= 40:
        return "medium"
    return "low"


def _live_issue_to_candidate(issue: dict[str, Any]) -> dict[str, Any]:
    """Convert a live Main Admin `build_triage_queue` issue (with /100 score) to an AI Ops candidate."""
    score = int(issue.get("priority_score") or 0)
    band = str(issue.get("priority_band") or "P2_MEDIUM")
    raw_status = str(issue.get("status") or "open").lower()
    mapped_status = "fixed" if raw_status == "solved" else ("false_unhelpful" if raw_status == "wont_fix" else "waiting")
    fb = str(issue.get("feedback_reason") or "").strip().lower()
    kind = "user_unhelpful" if fb else "trajectory_changed"
    snap = dict(issue.get("latest_snapshot") or {})
    if fb and "user_feedback" not in snap:
        snap["user_feedback"] = fb
    if issue.get("reason_code") and "reason" not in snap:
        snap["reason"] = issue.get("reason_code")
    notes = list(issue.get("user_notes") or [])
    if notes and "feedback_note" not in snap:
        snap["feedback_note"] = notes[0]

    return {
        "id": str(issue.get("issue_id") or ""),
        "fingerprint": str(issue.get("fingerprint") or ""),
        "kind": kind,
        "priority": _triage_band_to_priority(band, score),
        "priority_score": score,
        "priority_band": band,
        "priority_label": str(issue.get("priority_label") or ""),
        "priority_reasons": list(issue.get("priority_reasons") or []),
        "occurrences": int(issue.get("occurrence_count") or 1),
        "status": mapped_status,
        "title": str(issue.get("title") or issue.get("issue_id") or "Prediction Lab Issue"),
        "problem_class": str(issue.get("problem_class") or ""),
        "reason_code": str(issue.get("reason_code") or ""),
        "user_notes": notes,
        "sample_case_ids": list(issue.get("sample_case_ids") or []),
        "sample_record": snap,
        "source": "live_prediction_lab",
        "updated_at": str(issue.get("last_seen_at") or ""),
        "repo_path": "",
    }


def _load_local_ai_ops_tasks(root: pathlib.Path) -> dict[str, dict[str, Any]]:
    tasks_dir = root / "ai_ops" / "tasks"
    out: dict[str, dict[str, Any]] = {}
    if not tasks_dir.exists():
        return out
    for p in tasks_dir.glob("*.json"):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict) and d.get("task_id"):
                out[str(d["task_id"])] = d
        except Exception:
            continue
    return out


async def _fetch_merged_queue() -> tuple[dict[str, Any], str]:
    """Merge live Main Admin `/100` Prediction Lab triage queue + local AI Ops state + GitHub queue."""
    sources: list[str] = []
    by_id: dict[str, dict[str, Any]] = {}

    # 1. Live Main Admin /100 Prediction Lab triage queue (immediately available, no Start Triage needed!)
    try:
        live_q = await asyncio.to_thread(build_triage_queue, include_closed=True)
        for issue in live_q.get("issues") or []:
            if isinstance(issue, dict) and issue.get("issue_id"):
                cand = _live_issue_to_candidate(issue)
                by_id[cand["id"]] = cand
        if live_q.get("issues"):
            sources.append(f"live_triage({len(live_q['issues'])})")
    except Exception as exc:
        logger.debug("ai_ops_live_triage_merge_skipped err=%s", type(exc).__name__)

    # 2. Local `/data/prediction_lab/ai_ops/queue.json` & task checkpoints
    local_root = _local_lab_root()
    local_q_file = local_root / "ai_ops" / "queue.json"
    if local_q_file.exists():
        try:
            local_q = json.loads(local_q_file.read_text(encoding="utf-8"))
            for item in local_q.get("candidates") or []:
                if isinstance(item, dict) and item.get("id"):
                    cid = str(item["id"])
                    if cid in by_id:
                        by_id[cid].update({k: v for k, v in item.items() if v not in (None, "")})
                    else:
                        by_id[cid] = dict(item)
            sources.append("local_ai_ops")
        except Exception:
            pass

    for tid, task in _load_local_ai_ops_tasks(local_root).items():
        if tid in by_id:
            by_id[tid].update({
                "status": task.get("status") or by_id[tid].get("status"),
                "assigned_provider": task.get("provider"),
                "assigned_model": task.get("model"),
                "same_condition_side_clue": task.get("same_condition_side_clue"),
                "legit_review": task.get("legit_review"),
                "double_check": task.get("double_check"),
                "replay_report": task.get("replay_report"),
                "resume_after_utc": task.get("resume_after_utc"),
            })

    # 3. GitHub `prediction-lab-data` `queue.json`
    tok = _github_token()
    url = f"https://api.github.com/repos/{_DEFAULT_REPO}/contents/prediction_lab/ai_ops/queue.json?ref={DATA_BRANCH_NAME}"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(8.0)) as client:
            resp = await client.get(url, headers=_gh_headers(tok, accept="application/vnd.github.raw+json"))
            if resp.status_code == 200:
                gh_q = resp.json()
                if isinstance(gh_q, dict):
                    for item in gh_q.get("candidates") or []:
                        if isinstance(item, dict) and item.get("id"):
                            cid = str(item["id"])
                            if cid not in by_id:
                                by_id[cid] = dict(item)
                            else:
                                if not by_id[cid].get("repo_path") and item.get("repo_path"):
                                    by_id[cid]["repo_path"] = item["repo_path"]
                    sources.append(f"github:{DATA_BRANCH_NAME}")
    except Exception as exc:
        logger.debug("ai_ops_github_queue_fetch_fallback err=%s", type(exc).__name__)

    # Sort highest /100 rating first, then priority band, then occurrences
    merged = sorted(
        by_id.values(),
        key=lambda x: (
            -int(x.get("priority_score") or (85 if x.get("priority") == "high" else (55 if x.get("priority") == "medium" else 25))),
            -int(x.get("occurrences") or 1),
            str(x.get("id") or ""),
        ),
    )

    counts = {
        "total_candidates": len(merged),
        "waiting_to_be_fixed": sum(1 for x in merged if x.get("status") == "waiting"),
        "in_progress": sum(1 for x in merged if x.get("status") in ("assigned", "running", "verifying_replay")),
        "paused_rate_limit": sum(1 for x in merged if x.get("status") == "paused_rate_limit"),
        "fixed": sum(1 for x in merged if x.get("status") == "fixed"),
        "false_unhelpful": sum(1 for x in merged if x.get("status") == "false_unhelpful"),
        "manual": sum(1 for x in merged if x.get("status") == "manual"),
    }
    return {
        "schema": "plane-alerts-private-ai-ops-queue-v2",
        "version": VERSION,
        "updated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "counts": counts,
        "candidates": merged,
    }, (" + ".join(sources) if sources else "empty")


async def _dispatch_github_workflow(inputs: dict[str, str]) -> dict[str, Any]:
    tok = _github_token()
    if not tok:
        return {
            "dispatched": False,
            "mode": "token_missing",
            "message": "No GitHub API token configured.",
        }
    url = f"https://api.github.com/repos/{_DEFAULT_REPO}/actions/workflows/private-ai-ops-v2.yml/dispatches"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0)) as client:
            resp = await client.post(url, headers=_gh_headers(tok), json={"ref": "main", "inputs": inputs})
        if resp.status_code in (201, 204):
            return {
                "dispatched": True,
                "mode": "github_actions",
                "message": "Dispatched to GitHub Actions (runs autonomously — you can close your phone).",
                "actions_url": f"https://github.com/{_DEFAULT_REPO}/actions/workflows/private-ai-ops-v2.yml",
            }
        err_msg = _extract_gh_error(resp)
        return {
            "dispatched": False,
            "mode": "dispatch_error",
            "status_code": resp.status_code,
            "message": f"GitHub Actions HTTP {resp.status_code}: {err_msg}",
        }
    except Exception as exc:
        return {
            "dispatched": False,
            "mode": "dispatch_exception",
            "message": f"GitHub request failed ({type(exc).__name__})",
        }


def _spawn_railway_background_job(job_key: str, coro) -> dict[str, Any]:
    """Run an AI Ops job asynchronously inside Railway so buttons ALWAYS work even if GitHub dispatch fails."""
    _BG_TASKS[job_key] = {
        "job_key": job_key,
        "status": "running",
        "started_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "finished_at": "",
        "detail": "",
    }

    async def _runner() -> None:
        try:
            detail = await coro
            _BG_TASKS[job_key]["status"] = "completed"
            _BG_TASKS[job_key]["detail"] = str(detail or "Completed")
        except Exception as exc:
            logger.exception("ai_ops_railway_bg_job_failed job=%s", job_key)
            _BG_TASKS[job_key]["status"] = "failed"
            _BG_TASKS[job_key]["detail"] = f"{type(exc).__name__}: {exc}"
        finally:
            _BG_TASKS[job_key]["finished_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()

    asyncio.create_task(_runner())
    return _BG_TASKS[job_key]


async def run_auto_triage_scheduler_tick(lab_root: pathlib.Path | None = None) -> bool:
    """Single tick for daily auto-triage (default 00:00 GMT+3); uses GitHub Actions or Railway fallback."""
    root = lab_root or _local_lab_root()
    cfg = load_ai_ops_settings(root)
    due, local_date = should_trigger_auto_triage(cfg)
    if not due:
        return False
    provider = _normalize_provider(str(cfg.get("auto_triage_provider") or "openrouter"))
    model = str(cfg.get("auto_triage_model") or "")
    if provider == AUTO_FREE_PROVIDER:
        model = AUTO_FREE_MODEL
    res = await _dispatch_github_workflow(
        {"mode": "triage", "task_id": "", "provider": provider, "model": model}
    )
    if not res.get("dispatched"):
        pool = get_shared_key_pool()
        _spawn_railway_background_job(
            f"auto-triage-{local_date}",
            run_triage_and_optimize(root, pool=pool, provider=provider, model=model, use_ai=True),
        )
        status_msg = f"running_on_railway ({provider}/{model})"
    else:
        status_msg = f"dispatched_github ({provider}/{model})"
    save_ai_ops_settings(
        {"last_auto_triage_date": local_date, "last_auto_triage_status": status_msg},
        lab_root=root,
    )
    logger.info("ai_ops_daily_auto_triage date=%s status=%s", local_date, status_msg)
    return True


def _normalize_provider(raw: str, default: str = "openrouter") -> str:
    prov = (raw or default).lower().strip()
    if is_auto_free_provider(prov):
        return AUTO_FREE_PROVIDER
    return prov


AUTO_ROUTE_JOB_PREFIX = "autoroute-"
AUTO_ROUTE_RETRY_COOLDOWN_S = 1800.0
_AUTO_ROUTE_LAST_ATTEMPT: dict[str, float] = {}
_AUTO_ROUTE_ELIGIBLE_STATUSES = frozenset({"waiting", "assigned"})


def _running_auto_route_jobs() -> list[str]:
    return [
        k[len(AUTO_ROUTE_JOB_PREFIX):]
        for k, v in _BG_TASKS.items()
        if k.startswith(AUTO_ROUTE_JOB_PREFIX) and v.get("status") == "running"
    ]


async def run_auto_route_tick(
    lab_root: pathlib.Path | None = None,
    *,
    force: bool = False,
    pool: MultiProviderKeyPool | None = None,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Dispatch waiting / resumable tasks across currently-available free-tier keys.

    - Only runs when `auto_route_enabled` is ON (or `force=True`).
    - Capacity = min(configured max concurrency, providers that currently have a
      non-cooling key) minus already-running Auto-Route jobs, so we never pile more
      work onto the pool than the free tiers can serve right now.
    - Every task runs with provider=`auto_free` so each AI turn picks whichever
      provider/key is available at that moment (zero context loss on failover).
    - Paused tasks are picked up again automatically once any key resets.
    """
    root = lab_root or _local_lab_root()
    cfg = load_ai_ops_settings(root)
    if not force and not bool(cfg.get("auto_route_enabled")):
        return {"ran": False, "reason": "disabled", "dispatched": []}

    now = time.time() if now_epoch is None else float(now_epoch)
    pool = pool or get_shared_key_pool()
    plan = pool.free_tier_route_plan(now)
    ready_providers = [e for e in plan if e["active_keys"] > 0]
    running = set(_running_auto_route_jobs())
    max_conc = max(1, min(6, int(cfg.get("auto_route_max_concurrency") or 3)))
    capacity = max(0, min(max_conc, len(ready_providers)) - len(running))

    status: dict[str, Any] = {
        "ran": True,
        "dispatched": [],
        "running": sorted(running),
        "ready_providers": [e["provider"] for e in ready_providers],
        "active_keys": sum(e["active_keys"] for e in plan),
        "total_keys": pool.total_keys(),
        "capacity": capacity,
    }

    if pool.total_keys() == 0:
        status["reason"] = "no_api_keys"
    elif not ready_providers:
        status["reason"] = "all_keys_cooling"
        status["resume_after_epoch"] = int(pool.earliest_reset_epoch(now))
    elif capacity <= 0:
        status["reason"] = "at_capacity"
    else:
        picks: list[tuple[str, dict[str, Any] | None]] = []
        # 1) Paused tasks whose reset time has passed (they keep their exact checkpoint)
        for t in find_resumable_tasks(root, now_epoch=now):
            tid = str(t.get("task_id") or "")
            if tid and tid not in running:
                picks.append((tid, t.get("candidate") if isinstance(t.get("candidate"), dict) else None))
        # 2) Waiting candidates, highest /100 rating first (queue already sorted)
        queue, _ = await _fetch_merged_queue()
        for c in queue.get("candidates") or []:
            tid = str(c.get("id") or "")
            if not tid or tid in running or str(c.get("status") or "") not in _AUTO_ROUTE_ELIGIBLE_STATUSES:
                continue
            picks.append((tid, c))

        seen: set[str] = set()
        for tid, cand in picks:
            if len(status["dispatched"]) >= capacity:
                break
            if tid in seen:
                continue
            seen.add(tid)
            last = _AUTO_ROUTE_LAST_ATTEMPT.get(tid, 0.0)
            if last and now - last < AUTO_ROUTE_RETRY_COOLDOWN_S:
                continue
            _AUTO_ROUTE_LAST_ATTEMPT[tid] = now
            _spawn_railway_background_job(
                f"{AUTO_ROUTE_JOB_PREFIX}{tid}",
                execute_assigned_task(
                    root,
                    task_id=tid,
                    pool=pool,
                    provider=AUTO_FREE_PROVIDER,
                    model=AUTO_FREE_MODEL,
                    candidate_override=cand or {"id": tid, "title": tid, "kind": "trajectory_changed"},
                ),
            )
            status["dispatched"].append(tid)
        status["reason"] = "dispatched" if status["dispatched"] else "nothing_waiting"

    summary = (
        f"{status['reason']}: dispatched={len(status['dispatched'])} running={len(running)} "
        f"active_keys={status['active_keys']}/{status['total_keys']} "
        f"providers={','.join(status['ready_providers']) or '-'}"
    )
    try:
        save_ai_ops_settings(
            {
                "auto_route_last_tick": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
                "auto_route_last_status": summary,
            },
            lab_root=root,
        )
    except Exception:
        pass
    if status["dispatched"]:
        logger.info("ai_ops_auto_route %s", summary)
    return status


async def ai_ops_scheduler_loop() -> None:
    """Background loop (every 60s): daily auto-triage + Auto-Route free-tier dispatch."""
    while True:
        try:
            await run_auto_triage_scheduler_tick()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("ai_ops_scheduler_tick_error err=%s", type(exc).__name__)
        try:
            await run_auto_route_tick()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("ai_ops_auto_route_tick_error err=%s", type(exc).__name__)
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
    auto_route_enabled: bool | None = None
    auto_route_max_concurrency: int | None = Field(default=None, ge=1, le=6)


class AutoRoutePayload(BaseModel):
    enabled: bool
    max_concurrency: int | None = Field(default=None, ge=1, le=6)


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
    queue, source = await _fetch_merged_queue()
    pool = get_shared_key_pool()
    pub_settings = public_ai_ops_settings(_local_lab_root())
    return {
        "version": VERSION,
        "ai_ops_version": PRIVATE_AI_OPS_VERSION,
        "repository": _DEFAULT_REPO,
        "data_branch": DATA_BRANCH_NAME,
        "queue_source": source,
        "github_dispatch_ready": bool(pub_settings["github_token_configured"]),
        "settings": pub_settings,
        "background_jobs": list(_BG_TASKS.values())[-10:],
        "queue": queue,
        "provider_pool": pool.health_summary(),
        "provider_order": list(DEFAULT_PROVIDER_ORDER),
        "recommended_models": RECOMMENDED_MODELS_BY_PROVIDER,
        "free_tier_models": FREE_TIER_MODELS_BY_PROVIDER,
        "free_tier_provider_priority": list(FREE_TIER_PROVIDER_PRIORITY),
        "auto_route": {
            "enabled": bool(pub_settings.get("auto_route_enabled")),
            "running_tasks": _running_auto_route_jobs(),
            "last_tick": pub_settings.get("auto_route_last_tick", ""),
            "last_status": pub_settings.get("auto_route_last_status", ""),
        },
    }


@router.post("/ai-ops/api/auto-route", dependencies=[Depends(require_ai_ops_admin)])
async def ai_ops_toggle_auto_route(payload: AutoRoutePayload) -> dict[str, Any]:
    """Turn the Auto-Route Free-Tier Pool ON/OFF (persisted) and dispatch immediately when ON."""
    root = _local_lab_root()
    updates: dict[str, Any] = {"auto_route_enabled": payload.enabled}
    if payload.max_concurrency is not None:
        updates["auto_route_max_concurrency"] = payload.max_concurrency
    pub = save_ai_ops_settings(updates, lab_root=root)
    tick: dict[str, Any] = {"ran": False, "reason": "disabled", "dispatched": []}
    if payload.enabled:
        tick = await run_auto_route_tick(root)
        pub = public_ai_ops_settings(root)
    tok = _github_token()
    synced = False
    if tok:
        try:
            synced = await sync_schedule_to_github(pub, token=tok, repo=_DEFAULT_REPO)
        except Exception:
            synced = False
    pool = get_shared_key_pool()
    if payload.enabled:
        n = len(tick.get("dispatched") or [])
        msg = (
            f"Auto-Route ON — {n} task(s) dispatched now across "
            f"{tick.get('active_keys', 0)}/{tick.get('total_keys', pool.total_keys())} available free-tier keys "
            f"({', '.join(tick.get('ready_providers') or []) or 'no provider ready'}). "
            "New waiting tasks are picked up every 60s; rate-limited tasks auto-resume when keys reset."
        )
        if tick.get("reason") == "all_keys_cooling":
            msg = "Auto-Route ON — every key is cooling down right now; tasks will start automatically when the first key resets."
        elif tick.get("reason") == "no_api_keys":
            msg = "Auto-Route ON, but no API keys were found in ALL_KEYS on this server."
    else:
        msg = "Auto-Route OFF — running tasks finish, no new tasks will be auto-dispatched."
    return {"ok": True, "enabled": payload.enabled, "settings": pub, "tick": tick, "github_schedule_synced": synced, "message": msg}


@router.post("/ai-ops/api/test-github", dependencies=[Depends(require_ai_ops_admin)])
async def ai_ops_test_github() -> dict[str, Any]:
    """Diagnose exact GitHub token permissions for repo, workflow, and prediction-lab-data branch."""
    tok = _github_token()
    if not tok:
        return {"ok": False, "message": "No GitHub API token saved. Paste a token and click Save Permanently first."}
    checks: dict[str, Any] = {}
    async with httpx.AsyncClient(timeout=httpx.Timeout(12.0)) as client:
        for name, url in (
            ("repo", f"https://api.github.com/repos/{_DEFAULT_REPO}"),
            ("workflow", f"https://api.github.com/repos/{_DEFAULT_REPO}/actions/workflows/private-ai-ops-v2.yml"),
            ("data_branch", f"https://api.github.com/repos/{_DEFAULT_REPO}/branches/{DATA_BRANCH_NAME}"),
        ):
            try:
                r = await client.get(url, headers=_gh_headers(tok))
                checks[name] = {
                    "ok": r.status_code == 200,
                    "status_code": r.status_code,
                    "detail": "OK" if r.status_code == 200 else _extract_gh_error(r),
                }
            except Exception as exc:
                checks[name] = {"ok": False, "status_code": 0, "detail": type(exc).__name__}
    all_ok = all(c["ok"] for c in checks.values())
    return {
        "ok": all_ok,
        "repository": _DEFAULT_REPO,
        "checks": checks,
        "message": (
            "GitHub API connection verified (repo + workflow + prediction-lab-data all accessible)."
            if all_ok
            else "One or more GitHub checks failed — see details (note: Railway background execution still works automatically!)."
        ),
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
    provider = _normalize_provider(payload.provider)
    if provider not in DEFAULT_PROVIDER_ORDER and provider != AUTO_FREE_PROVIDER:
        raise HTTPException(status_code=400, detail=f"Unsupported provider: {provider}")
    pool = get_shared_key_pool()
    model = AUTO_FREE_MODEL if provider == AUTO_FREE_PROVIDER else (payload.model.strip() or pool.default_model(provider))
    task_id = payload.task_id.strip()

    queue, _ = await _fetch_merged_queue()
    candidate = next((c for c in (queue.get("candidates") or []) if str(c.get("id")) == task_id), None)

    # For GitHub-branch PL-* tasks, try GitHub Actions first; for live Railway iss-* or if GH dispatch fails,
    # execute directly in a persistent Railway background task using ALL_KEYS (zero failures!).
    dispatch: dict[str, Any] = {"dispatched": False, "mode": "railway_background"}
    # Auto-Route runs on Railway so the shared live key-availability pool is used.
    if not task_id.startswith("iss-") and provider != AUTO_FREE_PROVIDER:
        dispatch = await _dispatch_github_workflow(
            {"mode": "run-task", "task_id": task_id, "provider": provider, "model": model}
        )

    if not dispatch.get("dispatched"):
        root = _local_lab_root()
        job = _spawn_railway_background_job(
            f"assign-{task_id}",
            execute_assigned_task(
                root,
                task_id=task_id,
                pool=pool,
                provider=provider,
                model=model,
                candidate_override=candidate or {"id": task_id, "title": task_id, "kind": "trajectory_changed"},
            ),
        )
        gh_note = f" (GitHub Actions fallback: {dispatch.get('message')})" if dispatch.get("message") else ""
        dispatch = {
            "dispatched": True,
            "mode": "railway_background",
            "job": job,
            "message": (
                f"Started autonomous AI Legit-Issue Review + Side-Clue Replay + Fix + Double-Check + "
                f"5x Randomized Replay on Railway using {provider}/{model} ({pool.count(provider)} keys). "
                f"You can close your phone — refresh later to see the result.{gh_note}"
            ),
        }

    return {
        "ok": True,
        "task_id": task_id,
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
    provider = _normalize_provider(payload.provider or pub["auto_triage_provider"] or "openrouter")
    model = (payload.model or pub["auto_triage_model"] or "").strip()
    if provider == AUTO_FREE_PROVIDER:
        model = AUTO_FREE_MODEL
    dispatch = await _dispatch_github_workflow(
        {
            "mode": payload.action,
            "task_id": "",
            "provider": provider,
            "model": model,
        }
    )
    if not dispatch.get("dispatched"):
        root = _local_lab_root()
        pool = get_shared_key_pool()
        if payload.action == "triage":
            coro = run_triage_and_optimize(root, pool=pool, provider=provider, model=model, use_ai=True)
        elif payload.action == "resume":
            async def _resume_all():
                ready = find_resumable_tasks(root)
                for t in ready:
                    await execute_assigned_task(root, task_id=str(t["task_id"]), pool=pool, provider=str(t.get("provider") or provider), model=str(t.get("model") or model))
                return f"resumed={len(ready)}"
            coro = _resume_all()
        else:
            coro = asyncio.to_thread(create_daily_github_backup, root, pool=pool)
        job = _spawn_railway_background_job(f"ops-{payload.action}-{int(time.time())}", coro)
        gh_note = f" (GitHub fallback: {dispatch.get('message')})" if dispatch.get("message") else ""
        dispatch = {
            "dispatched": True,
            "mode": "railway_background",
            "job": job,
            "message": f"Running '{payload.action}' autonomously on Railway ({provider}/{model}).{gh_note}",
        }
    return {"ok": True, "action": payload.action, "provider": provider, "model": model, "dispatch": dispatch}


@router.get("/ai-ops/api/transfer-manifest", dependencies=[Depends(require_ai_ops_admin)])
async def ai_ops_transfer_manifest() -> dict[str, Any]:
    """Secret-free portable manifest for migrating Plane Alerts to a new Railway account."""
    pool = get_shared_key_pool()
    queue, source = await _fetch_merged_queue()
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
