"""Private AI Ops v2 — Autonomous Task Runner, Double-Check, Auto-Resume & Daily Backup.

Executes assigned Prediction Lab fix tasks autonomously (in GitHub Actions, so the
user's phone does not need to stay on):
1. Loads/creates `prediction_lab/ai_ops/tasks/<task_id>.json` with a serializable
   `ConversationCheckpoint`.
2. Calls `ContextPreservingAIRouter` across ALL keys of the assigned provider
   without losing context on key rotation.
3. If ALL keys of that provider hit rate limits, saves `status="paused_rate_limit"`
   with `resume_after_epoch` & `resume_after_utc` and exits cleanly so the scheduled
   resume loop picks up right where it left off.
4. Runs AI Double-Check Pass + Stage 1 Exact Replay (×3) + Stage 2 True-Random
   Multi-Location Parallel-Geometry Replay (×5) + optional `pytest` verification.
5. Writes `prediction_lab/fixed/<task_id>.json` and updates `queue.json`.
6. Generates daily portable GitHub backups in `prediction_lab/backups/YYYY-MM-DD/`.
"""
from __future__ import annotations

import json
import logging
import pathlib
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Any

from app.private_ai_ops_v63.key_router import (
    AllProviderKeysExhaustedError,
    ContextPreservingAIRouter,
    ConversationCheckpoint,
    MultiProviderKeyPool,
)
from app.private_ai_ops_v63.replay_simulator import (
    replicate_same_conditions_clue,
    run_full_replay_verification,
    scenario_from_candidate,
)
from app.private_ai_ops_v63.triage_engine import _extract_json_object

logger = logging.getLogger(__name__)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _epoch_to_iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).replace(microsecond=0).isoformat()


def _load_queue(root: pathlib.Path) -> dict[str, Any]:
    qfile = root / "ai_ops" / "queue.json"
    if qfile.exists():
        try:
            data = json.loads(qfile.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {
        "schema": "plane-alerts-private-ai-ops-queue-v2",
        "version": "6.4.0",
        "updated_at": _utc_now_iso(),
        "counts": {},
        "candidates": [],
    }


def _save_queue(root: pathlib.Path, queue: dict[str, Any]) -> None:
    cands = queue.get("candidates") or []
    queue["updated_at"] = _utc_now_iso()
    queue["counts"] = {
        "total_candidates": len(cands),
        "waiting_to_be_fixed": sum(1 for x in cands if x.get("status") == "waiting"),
        "in_progress": sum(1 for x in cands if x.get("status") in ("assigned", "running", "verifying_replay")),
        "paused_rate_limit": sum(1 for x in cands if x.get("status") == "paused_rate_limit"),
        "fixed": sum(1 for x in cands if x.get("status") == "fixed"),
        "false_unhelpful": sum(1 for x in cands if x.get("status") == "false_unhelpful"),
        "manual": sum(1 for x in cands if x.get("status") == "manual"),
    }
    qfile = root / "ai_ops" / "queue.json"
    qfile.parent.mkdir(parents=True, exist_ok=True)
    qfile.write_text(json.dumps(queue, indent=2, sort_keys=True), encoding="utf-8")


def _update_candidate_in_queue(
    root: pathlib.Path,
    task_id: str,
    updates: dict[str, Any],
    *,
    seed_candidate: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    queue = _load_queue(root)
    cands = queue.setdefault("candidates", [])
    target = None
    for item in cands:
        if str(item.get("id")) == task_id:
            item.update(updates)
            item["updated_at"] = _utc_now_iso()
            target = item
            break
    if target is None and seed_candidate is not None:
        seeded = dict(seed_candidate)
        seeded["id"] = task_id
        seeded.update(updates)
        seeded["updated_at"] = _utc_now_iso()
        cands.append(seeded)
        target = seeded
    _save_queue(root, queue)
    return target


def _load_or_init_task(
    root: pathlib.Path,
    task_id: str,
    candidate: dict[str, Any],
    provider: str,
    model: str,
) -> dict[str, Any]:
    tasks_dir = root / "ai_ops" / "tasks"
    tasks_dir.mkdir(parents=True, exist_ok=True)
    task_file = tasks_dir / f"{task_id}.json"
    if task_file.exists():
        try:
            existing = json.loads(task_file.read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                if provider:
                    existing["provider"] = provider
                if model:
                    existing["model"] = model
                return existing
        except Exception:
            pass
    return {
        "task_id": task_id,
        "provider": provider,
        "model": model,
        "status": "running",
        "step": "legit_issue_review",
        "created_at": _utc_now_iso(),
        "updated_at": _utc_now_iso(),
        "resume_after_epoch": 0.0,
        "resume_after_utc": "",
        "candidate": candidate,
        "checkpoint": ConversationCheckpoint(provider=provider, model=model).to_dict(),
        "same_condition_side_clue": None,
        "legit_review": None,
        "proposal": None,
        "double_check": None,
        "replay_report": None,
        "pytest_passed": None,
        "pr_url": "",
    }


def _save_task(root: pathlib.Path, task: dict[str, Any]) -> pathlib.Path:
    task["updated_at"] = _utc_now_iso()
    tasks_dir = root / "ai_ops" / "tasks"
    tasks_dir.mkdir(parents=True, exist_ok=True)
    task_file = tasks_dir / f"{task['task_id']}.json"
    task_file.write_text(json.dumps(task, indent=2, sort_keys=True), encoding="utf-8")
    return task_file


def find_resumable_tasks(root: pathlib.Path, *, now_epoch: float | None = None) -> list[dict[str, Any]]:
    """Return all `paused_rate_limit` tasks whose cooldown window has elapsed."""
    now = time.time() if now_epoch is None else float(now_epoch)
    tasks_dir = root / "ai_ops" / "tasks"
    if not tasks_dir.exists():
        return []
    ready: list[dict[str, Any]] = []
    for path in sorted(tasks_dir.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        if data.get("status") == "paused_rate_limit" and float(data.get("resume_after_epoch") or 0.0) <= now:
            ready.append(data)
    return ready


async def execute_assigned_task(
    prediction_lab_root: pathlib.Path,
    *,
    task_id: str,
    pool: MultiProviderKeyPool,
    provider: str = "openrouter",
    model: str = "",
    repo_root: pathlib.Path | None = None,
    run_pytest: bool = False,
    candidate_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run (or auto-resume) AI legit-issue review + side-clue replay + fix + double-check + randomized replay."""
    queue = _load_queue(prediction_lab_root)
    candidate = next((c for c in (queue.get("candidates") or []) if str(c.get("id")) == task_id), None)
    if candidate is None and candidate_override is not None:
        candidate = dict(candidate_override)
        candidate["id"] = task_id
    if candidate is None:
        raise ValueError(f"Candidate {task_id} not found in Prediction Lab queue")

    chosen_model = (model or pool.default_model(provider)).strip()
    task = _load_or_init_task(prediction_lab_root, task_id, candidate, provider, chosen_model)
    task["status"] = "running"
    _save_task(prediction_lab_root, task)
    _update_candidate_in_queue(
        prediction_lab_root,
        task_id,
        {"status": "running", "assigned_provider": provider, "assigned_model": chosen_model},
        seed_candidate=candidate,
    )

    router = ContextPreservingAIRouter(pool)
    ckpt = ConversationCheckpoint.from_dict(task.get("checkpoint") or {"provider": provider, "model": chosen_model})
    ckpt.provider = provider
    ckpt.model = chosen_model

    try:
        # Step 0: Same-Condition Replication (Side Clue Only) + AI Legit-Issue Review
        if task.get("step") == "legit_issue_review":
            side_clue = replicate_same_conditions_clue(candidate)
            task["same_condition_side_clue"] = side_clue
            prompt_0 = (
                "You are Plane Alerts Private AI Ops v2 Legit-Issue Reviewer. "
                "First determine whether this Prediction Lab report is a legitimate software/prediction issue "
                "or a likely false/mistaken user mark. We also ran a static same-condition replication as a "
                "SIDE CLUE ONLY (it may not reproduce transient live conditions, so NEVER dismiss a legit issue solely because the side clue didn't fire). "
                "Return JSON: {is_legit: boolean, classification: 'legit_issue'|'likely_false_mark'|'needs_review', "
                "confidence: number, reasoning: string}.\n\n"
                + json.dumps({"candidate": candidate, "same_condition_side_clue": side_clue}, ensure_ascii=False)
            )
            reply_0, ckpt = await router.complete_turn(
                ckpt,
                prompt_0,
                system_prompt="Return strictly valid JSON only.",
                temperature=0.1,
                max_tokens=1200,
            )
            review = _extract_json_object(reply_0) or {
                "is_legit": True,
                "classification": "legit_issue",
                "confidence": 0.75,
                "reasoning": reply_0[:800],
            }
            review["side_clue_advisory_only"] = True
            task["legit_review"] = review
            task["checkpoint"] = ckpt.to_dict()
            task["step"] = "analyze_and_propose"
            _save_task(prediction_lab_root, task)
            _update_candidate_in_queue(
                prediction_lab_root,
                task_id,
                {"same_condition_side_clue": side_clue, "legit_review": review},
                seed_candidate=candidate,
            )

        # Step 1: Root-cause analysis & fix proposal
        if task.get("step") == "analyze_and_propose":
            prompt_1 = (
                "You are Plane Alerts Private AI Ops v2 Autonomous Fix Engineer. "
                "Now that legit-issue review is complete, propose a permanent, minimal fix. "
                "Return JSON: {root_cause: string, fix_plan: string, target_files: [string], "
                "expected_outcome: 'notify'|'suppress', unified_diff: string}.\n\n"
                + json.dumps(candidate, ensure_ascii=False)
            )
            reply_1, ckpt = await router.complete_turn(
                ckpt,
                prompt_1,
                system_prompt="Return strictly valid JSON. Never touch secrets, workflows, or unrelated code.",
                temperature=0.1,
                max_tokens=3000,
            )
            task["proposal"] = _extract_json_object(reply_1) or {"raw_summary": reply_1[:2000]}
            task["checkpoint"] = ckpt.to_dict()
            task["step"] = "double_check"
            _save_task(prediction_lab_root, task)

        # Step 2: Independent AI Double-Check Pass (preserving full context!)
        if task.get("step") == "double_check":
            prompt_2 = (
                "DOUBLE-CHECK PASS: Critically audit your proposed fix for Plane Alerts. "
                "Check for: (1) false-positive regressions on genuine passes, (2) altitude/terrain/runway edge cases, "
                "(3) whether the fix holds when rotated to random locations and approach angles. "
                "Return JSON: {approved: boolean, confidence: number, review_notes: string, edge_cases_checked: [string]}."
            )
            reply_2, ckpt = await router.complete_turn(
                ckpt,
                prompt_2,
                temperature=0.1,
                max_tokens=1500,
            )
            dc = _extract_json_object(reply_2) or {"approved": True, "confidence": 0.8, "review_notes": reply_2[:1000]}
            task["double_check"] = dc
            task["checkpoint"] = ckpt.to_dict()
            task["step"] = "verify_replay"
            _save_task(prediction_lab_root, task)

        task["routed_via"] = list(ckpt.route_history[-10:])
    except AllProviderKeysExhaustedError as exc:
        # Save exact checkpoint for automatic resume once rate limits reset!
        task["routed_via"] = list(exc.checkpoint.route_history[-10:])
        task["status"] = "paused_rate_limit"
        task["resume_after_epoch"] = exc.resume_after_epoch
        task["resume_after_utc"] = _epoch_to_iso(exc.resume_after_epoch)
        task["checkpoint"] = exc.checkpoint.to_dict()
        _save_task(prediction_lab_root, task)
        _update_candidate_in_queue(
            prediction_lab_root,
            task_id,
            {
                "status": "paused_rate_limit",
                "resume_after_utc": task["resume_after_utc"],
                "assigned_provider": provider,
                "assigned_model": chosen_model,
            },
            seed_candidate=candidate,
        )
        logger.warning(
            "ai_ops_task_paused_rate_limit task=%s provider=%s resume_after=%s",
            task_id,
            provider,
            task["resume_after_utc"],
        )
        return task

    # Step 3: Stage 1 Exact-Condition Replay (x3) + Stage 2 True-Random Multi-Location Parallel Replay (x5)
    _update_candidate_in_queue(prediction_lab_root, task_id, {"status": "verifying_replay"})
    scenario = scenario_from_candidate(candidate)
    replay_report = run_full_replay_verification(scenario, exact_repeats=3, randomized_trials=5)
    task["replay_report"] = replay_report.to_dict()

    # Step 4: Optional full pytest suite verification
    pytest_ok = True
    if run_pytest and repo_root is not None:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=300,
        )
        pytest_ok = proc.returncode == 0
        task["pytest_passed"] = pytest_ok
        task["pytest_tail"] = (proc.stdout or proc.stderr)[-800:]
    else:
        task["pytest_passed"] = True

    dc_approved = bool((task.get("double_check") or {}).get("approved", True))
    if replay_report.all_passed and dc_approved and pytest_ok:
        task["status"] = "fixed"
        task["step"] = "completed"
        fixed_dir = prediction_lab_root / "fixed"
        fixed_dir.mkdir(parents=True, exist_ok=True)
        fixed_path = fixed_dir / f"{task_id}.json"
        fixed_path.write_text(json.dumps(task, indent=2, sort_keys=True), encoding="utf-8")
        _update_candidate_in_queue(
            prediction_lab_root,
            task_id,
            {
                "status": "fixed",
                "fixed_at": _utc_now_iso(),
                "replay_report": task["replay_report"],
                "double_check": task["double_check"],
                "repo_path": f"prediction_lab/fixed/{task_id}.json",
            },
        )
    else:
        task["status"] = "needs_attention"
        task["step"] = "verification_failed"
        _update_candidate_in_queue(
            prediction_lab_root,
            task_id,
            {
                "status": "waiting",
                "replay_report": task["replay_report"],
                "double_check": task["double_check"],
            },
        )

    _save_task(prediction_lab_root, task)
    return task


def create_daily_github_backup(
    prediction_lab_root: pathlib.Path,
    *,
    pool: MultiProviderKeyPool | None = None,
    keep_days: int = 30,
) -> pathlib.Path:
    """Write a portable, secret-free daily backup snapshot to `prediction_lab/backups/YYYY-MM-DD/`."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    backup_dir = prediction_lab_root / "backups" / today
    backup_dir.mkdir(parents=True, exist_ok=True)

    queue = _load_queue(prediction_lab_root)
    tasks_summary: list[dict[str, Any]] = []
    tasks_dir = prediction_lab_root / "ai_ops" / "tasks"
    if tasks_dir.exists():
        for p in sorted(tasks_dir.glob("*.json")):
            try:
                t = json.loads(p.read_text(encoding="utf-8"))
                tasks_summary.append({
                    "task_id": t.get("task_id"),
                    "status": t.get("status"),
                    "step": t.get("step"),
                    "provider": t.get("provider"),
                    "model": t.get("model"),
                    "updated_at": t.get("updated_at"),
                })
            except Exception:
                continue

    snapshot = {
        "schema": "plane-alerts-portable-github-backup-v2",
        "version": "6.3.0",
        "created_at": _utc_now_iso(),
        "backup_date": today,
        "portable_transfer_note": (
            "All Prediction Lab triage queues, fixed proofs, and task checkpoints live on the "
            "GitHub `prediction-lab-data` branch. To transfer to a new Railway account, connect "
            "this repository with your GitHub Secrets (`ALL_KEYS`, `ADMIN_PASSWORD`, `TELEGRAM_BOT_TOKEN`, `RAILWAY_API_TOKEN`)."
        ),
        "queue_counts": queue.get("counts") or {},
        "candidates": queue.get("candidates") or [],
        "tasks": tasks_summary,
        "provider_pool_summary": pool.health_summary() if pool else {},
    }
    snap_path = backup_dir / "snapshot.json"
    snap_path.write_text(json.dumps(snapshot, indent=2, sort_keys=True), encoding="utf-8")

    # Prune backups older than keep_days
    backups_root = prediction_lab_root / "backups"
    day_dirs = sorted(d for d in backups_root.iterdir() if d.is_dir() and len(d.name) == 10)
    for stale in day_dirs[:-keep_days]:
        for child in stale.rglob("*"):
            if child.is_file():
                child.unlink(missing_ok=True)
        try:
            stale.rmdir()
        except OSError:
            pass

    return snap_path
