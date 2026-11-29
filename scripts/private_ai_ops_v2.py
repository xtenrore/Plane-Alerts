#!/usr/bin/env python3
"""Plane Alerts v6.3 — Private AI Ops v2 CLI entrypoint (used by GitHub Actions).

Subcommands:
  triage   --lab-root <dir> [--provider openrouter] [--model <id>] [--no-ai]
  run-task --lab-root <dir> --task-id <PL-...> [--provider openrouter] [--model <id>] [--run-pytest]
  resume   --lab-root <dir> [--run-pytest]
  backup   --lab-root <dir>
"""
from __future__ import annotations

import argparse
import asyncio
import json
import pathlib
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.private_ai_ops_v63.key_router import MultiProviderKeyPool
from app.private_ai_ops_v63.task_runner import (
    create_daily_github_backup,
    execute_assigned_task,
    find_resumable_tasks,
)
from app.private_ai_ops_v63.triage_engine import run_triage_and_optimize


def main() -> int:
    parser = argparse.ArgumentParser(description="Plane Alerts Private AI Ops v2")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_triage = sub.add_parser("triage", help="Sort trajectory_changed & user_unhelpful data and optimize folders")
    p_triage.add_argument("--lab-root", required=True)
    p_triage.add_argument("--provider", default="openrouter")
    p_triage.add_argument("--model", default="")
    p_triage.add_argument("--no-ai", action="store_true")

    p_task = sub.add_parser("run-task", help="Execute an assigned fix task autonomously")
    p_task.add_argument("--lab-root", required=True)
    p_task.add_argument("--task-id", required=True)
    p_task.add_argument("--provider", default="openrouter")
    p_task.add_argument("--model", default="")
    p_task.add_argument("--run-pytest", action="store_true")

    p_resume = sub.add_parser("resume", help="Auto-resume paused rate-limited tasks whose reset window elapsed")
    p_resume.add_argument("--lab-root", required=True)
    p_resume.add_argument("--run-pytest", action="store_true")

    p_backup = sub.add_parser("backup", help="Create portable daily GitHub backup snapshot")
    p_backup.add_argument("--lab-root", required=True)

    args = parser.parse_args()
    lab_root = pathlib.Path(args.lab_root).resolve()
    pool = MultiProviderKeyPool.from_env()

    if args.cmd == "triage":
        res = asyncio.run(
            run_triage_and_optimize(
                lab_root,
                pool=pool,
                provider=args.provider,
                model=args.model,
                use_ai=not args.no_ai,
            )
        )
        print(json.dumps({
            "scanned_files": res.scanned_files,
            "scanned_records": res.scanned_records,
            "trajectory_changed": res.trajectory_changed_count,
            "user_unhelpful": res.user_unhelpful_count,
            "actionable_candidates": res.actionable_candidates,
            "false_unhelpful": res.false_unhelpful_count,
            "deleted_raw_files": res.deleted_raw_files,
            "ai_provider": res.ai_provider_used,
            "ai_model": res.ai_model_used,
        }, indent=2))
        return 0

    if args.cmd == "run-task":
        res = asyncio.run(
            execute_assigned_task(
                lab_root,
                task_id=args.task_id,
                pool=pool,
                provider=args.provider,
                model=args.model,
                repo_root=REPO_ROOT,
                run_pytest=args.run_pytest,
            )
        )
        print(json.dumps({
            "task_id": res.get("task_id"),
            "status": res.get("status"),
            "step": res.get("step"),
            "resume_after_utc": res.get("resume_after_utc"),
            "replay_all_passed": (res.get("replay_report") or {}).get("all_passed"),
        }, indent=2))
        return 0

    if args.cmd == "resume":
        ready = find_resumable_tasks(lab_root)
        results = []
        for task in ready:
            r = asyncio.run(
                execute_assigned_task(
                    lab_root,
                    task_id=str(task["task_id"]),
                    pool=pool,
                    provider=str(task.get("provider") or "openrouter"),
                    model=str(task.get("model") or ""),
                    repo_root=REPO_ROOT,
                    run_pytest=args.run_pytest,
                )
            )
            results.append({"task_id": r.get("task_id"), "status": r.get("status")})
        print(json.dumps({"resumed_count": len(results), "results": results}, indent=2))
        return 0

    if args.cmd == "backup":
        snap = create_daily_github_backup(lab_root, pool=pool)
        print(json.dumps({"backup_path": str(snap)}, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
