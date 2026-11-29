"""Private AI Ops v2 — Prediction Lab Triage, False-Unhelpful Investigator & Folder Optimizer.

Workflow:
1. Scans `prediction_lab/raw/` and `prediction_lab/unchecked/` on the data-only
   `prediction-lab-data` branch.
2. Sorts records into `trajectory_changed`, `user_unhelpful`, and routine telemetry.
3. Investigates every `user_unhelpful` report against recorded telemetry (CPA, ETA
   error, cloud cover, terrain LOS, elevation angle) to flag likely false/mistaken
   user marks (`likely_false_mark`) vs genuine software bugs (`valid_bug`).
4. Uses `ContextPreservingAIRouter` (defaulting to OpenRouter's smartest frontier
   models across all configured keys) to classify candidates into `high`, `medium`,
   and `low` priority and refine false-unhelpful investigations.
5. Optimizes `prediction_lab/`: writes actionable items into
   `prediction_lab/to_be_reviewed/{high,medium,low}/`, archives false reports into
   `prediction_lab/false_reports/`, deletes already-reviewed raw files, and updates
   `prediction_lab/ai_ops/queue.json`.
"""
from __future__ import annotations

import hashlib
import json
import logging
import pathlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from app.private_ai_ops_v63.key_router import (
    ContextPreservingAIRouter,
    ConversationCheckpoint,
    MultiProviderKeyPool,
)

logger = logging.getLogger(__name__)

UNHELPFUL_FEEDBACK_VALUES = frozenset({
    "wrong_timing_path",
    "terrain_blocked",
    "poor_visibility",
    "unsure",
    "not_helpful",
    "unhelpful",
    "false_alert",
    "missed",
})

TRAJECTORY_CHANGE_MARKERS = (
    "trajectory_changed",
    "eta_drift",
    "cpa_shift",
    "cancelled",
    "suppressed_receding",
    "wrong_timing_path",
    "path_shift",
    "course_change",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _safe_float(val: Any) -> float | None:
    try:
        return None if val is None else float(val)
    except (TypeError, ValueError):
        return None


def classify_record_kind(record: dict[str, Any]) -> str:
    """Sort a raw Prediction Lab record into `user_unhelpful`, `trajectory_changed`, or `routine`."""
    fb = str(
        record.get("user_feedback")
        or record.get("feedback")
        or (record.get("feedback_payload") or {}).get("category")
        or ""
    ).strip().lower()
    if fb in UNHELPFUL_FEEDBACK_VALUES:
        return "user_unhelpful"

    blob = json.dumps(
        {
            "event_type": record.get("event_type"),
            "decision": record.get("decision"),
            "reason": record.get("reason") or record.get("suppression_reason"),
            "triage_class": record.get("triage_class"),
            "trajectory_changed": record.get("trajectory_changed"),
        },
        default=str,
    ).lower()
    if record.get("trajectory_changed") is True or any(m in blob for m in TRAJECTORY_CHANGE_MARKERS):
        return "trajectory_changed"

    eta_err = _safe_float(record.get("eta_error_s"))
    if eta_err is not None and abs(eta_err) >= 45.0:
        return "trajectory_changed"

    return "routine"


def investigate_unhelpful_report(record: dict[str, Any]) -> dict[str, Any]:
    """Deterministically investigate whether a user 'unhelpful' mark is a real bug or likely false mark."""
    fb = str(
        record.get("user_feedback")
        or record.get("feedback")
        or (record.get("feedback_payload") or {}).get("category")
        or "unsure"
    ).strip().lower()
    free_text = str(
        record.get("feedback_note")
        or (record.get("feedback_payload") or {}).get("note")
        or ""
    ).strip()

    cpa_km = _safe_float(record.get("cpa_km") or record.get("projected_closest_km"))
    radius_km = _safe_float(record.get("radius_km") or record.get("alert_radius_km")) or 15.0
    eta_err_s = _safe_float(record.get("eta_error_s"))
    cloud_pct = _safe_float(record.get("cloud_cover_pct"))
    terrain_status = str(record.get("terrain_los_status") or "").strip().lower()
    elev_deg = _safe_float(record.get("elevation_deg") or record.get("max_elevation_deg"))

    evidence: list[str] = []
    if cpa_km is not None:
        evidence.append(f"CPA={cpa_km:.2f}km (radius={radius_km:.1f}km)")
    if eta_err_s is not None:
        evidence.append(f"ETA_err={eta_err_s:+.1f}s")
    if cloud_pct is not None:
        evidence.append(f"cloud={cloud_pct:.0f}%")
    if terrain_status:
        evidence.append(f"terrain_los={terrain_status}")
    if elev_deg is not None:
        evidence.append(f"elev={elev_deg:.1f}deg")

    # Strong evidence of a FALSE user unhelpful mark:
    # 1. Plane passed accurately within radius & ETA error <= 25s & clear terrain & high elevation,
    #    yet user marked wrong_timing_path / not_helpful without contradictory note.
    if (
        fb in ("wrong_timing_path", "not_helpful", "unhelpful")
        and cpa_km is not None
        and cpa_km <= radius_km * 0.85
        and eta_err_s is not None
        and abs(eta_err_s) <= 25.0
        and terrain_status in ("", "clear", "visible")
        and (elev_deg is None or elev_deg >= 8.0)
        and not free_text
    ):
        return {
            "verdict": "likely_false_mark",
            "confidence": 0.82,
            "reason": "Telemetry confirms accurate in-radius pass with <=25s ETA error and clear LOS; likely observer missed the pass or clicked unhelpful accidentally.",
            "evidence": evidence,
        }

    # 2. User marked poor_visibility when cloud cover was already >= 85% (weather condition, not prediction bug)
    if fb == "poor_visibility" and cloud_pct is not None and cloud_pct >= 85.0 and (eta_err_s is None or abs(eta_err_s) <= 35.0):
        return {
            "verdict": "likely_false_mark",
            "confidence": 0.78,
            "reason": "Heavy overcast (>=85% cloud cover) explains poor visual sighting; trajectory prediction itself was not broken.",
            "evidence": evidence,
        }

    # Strong evidence of a REAL bug:
    if fb == "terrain_blocked" and terrain_status != "blocked":
        return {
            "verdict": "valid_bug",
            "confidence": 0.90,
            "reason": "User reported terrain obstruction while terrain LOS engine did not flag blocked.",
            "evidence": evidence,
        }
    if eta_err_s is not None and abs(eta_err_s) >= 45.0:
        return {
            "verdict": "valid_bug",
            "confidence": 0.88,
            "reason": f"Large ETA error ({eta_err_s:+.1f}s) confirms genuine timing/trajectory defect.",
            "evidence": evidence,
        }
    if cpa_km is not None and cpa_km > radius_km * 1.15:
        return {
            "verdict": "valid_bug",
            "confidence": 0.88,
            "reason": f"Observed CPA ({cpa_km:.2f}km) exceeded alert radius ({radius_km:.1f}km).",
            "evidence": evidence,
        }
    if fb == "unsure":
        return {
            "verdict": "needs_investigation",
            "confidence": 0.70,
            "reason": f"User marked Unsure{': ' + free_text if free_text else ''}; requires deep inspection for hidden edge case or false detection.",
            "evidence": evidence,
        }

    return {
        "verdict": "valid_bug",
        "confidence": 0.72,
        "reason": f"User marked '{fb}' with non-trivial telemetry anomaly; queued for fix verification.",
        "evidence": evidence,
    }


def _candidate_fingerprint(kind: str, record: dict[str, Any]) -> str:
    fb = str(record.get("user_feedback") or record.get("feedback") or "").strip().lower()
    reason = str(record.get("reason") or record.get("suppression_reason") or record.get("triage_class") or "").strip().lower()
    ac_type = str(record.get("aircraft_type") or record.get("type") or "UNK").strip().upper()
    raw = f"{kind}|{fb}|{reason}|{ac_type}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _deterministic_priority(kind: str, count: int, investigation: dict[str, Any] | None) -> str:
    if investigation and investigation.get("verdict") == "likely_false_mark":
        return "low"
    if kind == "user_unhelpful" and investigation and investigation.get("verdict") in ("valid_bug", "needs_investigation"):
        if count >= 2 or investigation.get("confidence", 0) >= 0.85:
            return "high"
        return "medium"
    if kind == "trajectory_changed":
        return "high" if count >= 2 else "medium"
    return "low"


def _iter_raw_records(root: pathlib.Path) -> tuple[list[tuple[pathlib.Path, dict[str, Any]]], list[pathlib.Path]]:
    records: list[tuple[pathlib.Path, dict[str, Any]]] = []
    source_files: list[pathlib.Path] = []
    for sub in ("raw", "unchecked"):
        folder = root / sub
        if not folder.exists():
            continue
        for path in sorted(folder.rglob("*")):
            if not path.is_file() or path.name.startswith("."):
                continue
            if path.suffix not in (".json", ".ndjson"):
                continue
            source_files.append(path)
            try:
                text = path.read_text(encoding="utf-8")
                if path.suffix == ".json":
                    obj = json.loads(text)
                    if isinstance(obj, dict):
                        records.append((path, obj))
                else:
                    for line in text.splitlines():
                        line = line.strip()
                        if not line:
                            continue
                        obj = json.loads(line)
                        if isinstance(obj, dict):
                            records.append((path, obj))
            except Exception as exc:
                logger.warning("triage_skip_unreadable file=%s err=%s", path, type(exc).__name__)
    return records, source_files


def _extract_json_object(text: str) -> dict[str, Any] | None:
    cleaned = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, re.S)
    if fence:
        cleaned = fence.group(1)
    try:
        obj = json.loads(cleaned)
        return obj if isinstance(obj, dict) else None
    except Exception:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end > start:
            try:
                obj = json.loads(cleaned[start : end + 1])
                return obj if isinstance(obj, dict) else None
            except Exception:
                return None
    return None


@dataclass
class TriageSummary:
    scanned_files: int = 0
    scanned_records: int = 0
    trajectory_changed_count: int = 0
    user_unhelpful_count: int = 0
    actionable_candidates: int = 0
    false_unhelpful_count: int = 0
    deleted_raw_files: int = 0
    ai_provider_used: str = "deterministic"
    ai_model_used: str = ""
    queue_path: str = ""
    candidates: list[dict[str, Any]] = field(default_factory=list)


async def run_triage_and_optimize(
    prediction_lab_root: pathlib.Path,
    *,
    pool: MultiProviderKeyPool | None = None,
    provider: str = "openrouter",
    model: str = "",
    use_ai: bool = True,
    delete_reviewed_raw: bool = True,
) -> TriageSummary:
    """Sort trajectory_changed & user_unhelpful data, triage via smartest AI, and optimize folders."""
    summary = TriageSummary()
    records, source_files = _iter_raw_records(prediction_lab_root)
    summary.scanned_files = len(source_files)
    summary.scanned_records = len(records)

    grouped: dict[str, dict[str, Any]] = {}
    for src_path, rec in records:
        kind = classify_record_kind(rec)
        if kind == "trajectory_changed":
            summary.trajectory_changed_count += 1
        elif kind == "user_unhelpful":
            summary.user_unhelpful_count += 1
        else:
            continue

        fp = _candidate_fingerprint(kind, rec)
        cand_id = f"PL-{fp}"
        investigation = investigate_unhelpful_report(rec) if kind == "user_unhelpful" else None
        entry = grouped.get(cand_id)
        if entry is None:
            grouped[cand_id] = {
                "id": cand_id,
                "fingerprint": fp,
                "kind": kind,
                "occurrences": 1,
                "priority": _deterministic_priority(kind, 1, investigation),
                "status": "waiting",
                "false_unhelpful_check": investigation,
                "title": _build_title(kind, rec),
                "sample_record": _sanitize_sample(rec),
                "created_at": _utc_now_iso(),
                "updated_at": _utc_now_iso(),
                "source_files": [str(src_path.relative_to(prediction_lab_root))],
                "root_cause_hypothesis": "",
                "suspected_files": [],
                "repo_path": "",
            }
        else:
            entry["occurrences"] += 1
            entry["priority"] = _deterministic_priority(kind, entry["occurrences"], entry["false_unhelpful_check"])
            rel = str(src_path.relative_to(prediction_lab_root))
            if rel not in entry["source_files"] and len(entry["source_files"]) < 10:
                entry["source_files"].append(rel)

    candidates = list(grouped.values())

    # Optional AI enrichment & prioritization via ContextPreservingAIRouter
    if use_ai and candidates and pool is not None and pool.count(provider) > 0:
        router = ContextPreservingAIRouter(pool)
        chosen_model = model or pool.default_model(provider)
        digest = [
            {
                "id": c["id"],
                "kind": c["kind"],
                "occurrences": c["occurrences"],
                "title": c["title"],
                "deterministic_priority": c["priority"],
                "false_unhelpful_check": c["false_unhelpful_check"],
                "sample": c["sample_record"],
            }
            for c in candidates[:30]
        ]
        prompt = (
            "You are Plane Alerts Private AI Ops v2 Triage Engine. "
            "Review these sorted `trajectory_changed` and `user_unhelpful` candidates. "
            "For each candidate ID, return JSON with key `triaged` mapping id -> "
            "{priority: 'high'|'medium'|'low', false_unhelpful_verdict: 'valid_bug'|'likely_false_mark'|'needs_investigation'|'n/a', "
            "root_cause_hypothesis: string, suspected_files: [string]}. "
            "Critically verify whether user_unhelpful marks might be falsely marked by the user.\n\n"
            + json.dumps(digest, ensure_ascii=False)
        )
        try:
            ckpt = ConversationCheckpoint(provider=provider, model=chosen_model)
            reply, ckpt = await router.complete_turn(
                ckpt,
                prompt,
                system_prompt="Return strictly valid JSON only.",
                temperature=0.1,
                max_tokens=3000,
            )
            parsed = _extract_json_object(reply)
            triaged_map = (parsed or {}).get("triaged") if isinstance(parsed, dict) else None
            if isinstance(triaged_map, dict):
                summary.ai_provider_used = (
                    f"{provider}:{ckpt.routed_provider}" if ckpt.routed_provider and ckpt.routed_provider != provider else provider
                )
                summary.ai_model_used = ckpt.routed_model or chosen_model
                for c in candidates:
                    ai_item = triaged_map.get(c["id"])
                    if not isinstance(ai_item, dict):
                        continue
                    prio = str(ai_item.get("priority") or "").lower().strip()
                    if prio in ("high", "medium", "low"):
                        c["priority"] = prio
                    verdict = str(ai_item.get("false_unhelpful_verdict") or "").lower().strip()
                    if verdict in ("valid_bug", "likely_false_mark", "needs_investigation") and c["kind"] == "user_unhelpful":
                        c["false_unhelpful_check"] = {
                            **(c.get("false_unhelpful_check") or {}),
                            "verdict": verdict,
                            "ai_reviewed": True,
                        }
                    c["root_cause_hypothesis"] = str(ai_item.get("root_cause_hypothesis") or "").strip()[:500]
                    files = ai_item.get("suspected_files")
                    if isinstance(files, list):
                        c["suspected_files"] = [str(f) for f in files[:8]]
        except Exception as exc:
            logger.warning("triage_ai_enrichment_fallback err=%s", type(exc).__name__)

    # Write optimized folders: to_be_reviewed/{high,medium,low}/ and false_reports/
    to_review_root = prediction_lab_root / "to_be_reviewed"
    false_root = prediction_lab_root / "false_reports"
    ai_ops_root = prediction_lab_root / "ai_ops"
    for p in ("high", "medium", "low"):
        (to_review_root / p).mkdir(parents=True, exist_ok=True)
    false_root.mkdir(parents=True, exist_ok=True)
    ai_ops_root.mkdir(parents=True, exist_ok=True)
    (prediction_lab_root / "fixed").mkdir(parents=True, exist_ok=True)

    # Load existing queue to preserve assigned / paused_rate_limit / fixed / manual states
    queue_file = ai_ops_root / "queue.json"
    existing_by_id: dict[str, dict[str, Any]] = {}
    if queue_file.exists():
        try:
            old_q = json.loads(queue_file.read_text(encoding="utf-8"))
            for item in old_q.get("candidates") or []:
                if isinstance(item, dict) and item.get("id"):
                    existing_by_id[str(item["id"])] = item
        except Exception:
            pass

    for c in candidates:
        is_false = (
            c["kind"] == "user_unhelpful"
            and (c.get("false_unhelpful_check") or {}).get("verdict") == "likely_false_mark"
        )
        if is_false:
            c["status"] = "false_unhelpful"
            dest = false_root / f"{c['id']}.json"
            c["repo_path"] = f"prediction_lab/false_reports/{c['id']}.json"
            dest.write_text(json.dumps(c, indent=2, sort_keys=True), encoding="utf-8")
            summary.false_unhelpful_count += 1
        else:
            prio = c["priority"] if c["priority"] in ("high", "medium", "low") else "medium"
            dest = to_review_root / prio / f"{c['id']}.json"
            c["repo_path"] = f"prediction_lab/to_be_reviewed/{prio}/{c['id']}.json"
            # Preserve active workflow status if already assigned/fixed/manual
            prev = existing_by_id.get(c["id"])
            if prev and prev.get("status") in ("assigned", "running", "paused_rate_limit", "verifying_replay", "fixed", "manual"):
                c["status"] = prev["status"]
                c["occurrences"] = max(c["occurrences"], int(prev.get("occurrences") or 1))
                for k in ("assigned_provider", "assigned_model", "pr_url", "replay_report", "resume_after_utc"):
                    if k in prev:
                        c[k] = prev[k]
            dest.write_text(json.dumps(c, indent=2, sort_keys=True), encoding="utf-8")
            summary.actionable_candidates += 1
        existing_by_id[c["id"]] = c

    # Delete unnecessary already-reviewed raw files after persisting summaries
    if delete_reviewed_raw and source_files:
        for path in source_files:
            try:
                path.unlink(missing_ok=True)
                summary.deleted_raw_files += 1
            except Exception:
                pass

    merged_list = sorted(
        existing_by_id.values(),
        key=lambda x: (
            {"high": 0, "medium": 1, "low": 2}.get(str(x.get("priority")), 3),
            -int(x.get("occurrences") or 0),
            str(x.get("id")),
        ),
    )

    counts = {
        "total_candidates": len(merged_list),
        "waiting_to_be_fixed": sum(1 for x in merged_list if x.get("status") == "waiting"),
        "in_progress": sum(1 for x in merged_list if x.get("status") in ("assigned", "running", "verifying_replay")),
        "paused_rate_limit": sum(1 for x in merged_list if x.get("status") == "paused_rate_limit"),
        "fixed": sum(1 for x in merged_list if x.get("status") == "fixed"),
        "false_unhelpful": sum(1 for x in merged_list if x.get("status") == "false_unhelpful"),
        "manual": sum(1 for x in merged_list if x.get("status") == "manual"),
    }

    queue_payload = {
        "schema": "plane-alerts-private-ai-ops-queue-v2",
        "version": "6.3.0",
        "updated_at": _utc_now_iso(),
        "last_triage": {
            "scanned_files": summary.scanned_files,
            "scanned_records": summary.scanned_records,
            "deleted_raw_files": summary.deleted_raw_files,
            "ai_provider": summary.ai_provider_used,
            "ai_model": summary.ai_model_used,
        },
        "counts": counts,
        "candidates": merged_list,
    }
    queue_file.write_text(json.dumps(queue_payload, indent=2, sort_keys=True), encoding="utf-8")
    summary.queue_path = str(queue_file)
    summary.candidates = merged_list
    return summary


def _build_title(kind: str, rec: dict[str, Any]) -> str:
    ac = str(rec.get("callsign") or rec.get("aircraft_type") or rec.get("icao24") or "Aircraft").strip()
    fb = str(rec.get("user_feedback") or rec.get("feedback") or "").strip()
    reason = str(rec.get("reason") or rec.get("suppression_reason") or "").strip()
    if kind == "user_unhelpful":
        return f"Unhelpful ({fb or 'reported'}): {ac}"
    return f"Trajectory shift ({reason or 'ETA/CPA drift'}): {ac}"


def _sanitize_sample(rec: dict[str, Any]) -> dict[str, Any]:
    """Strip any secret-like or exact-coordinate PII fields from stored sample."""
    allowed = (
        "case_id", "event_id", "event_type", "decision", "reason", "suppression_reason",
        "user_feedback", "feedback", "feedback_note", "aircraft_type", "callsign",
        "altitude_m", "ground_speed_kts", "heading_deg", "vertical_rate_mps",
        "cpa_km", "projected_closest_km", "radius_km", "eta_s", "eta_error_s",
        "cloud_cover_pct", "terrain_los_status", "elevation_deg", "triage_class",
        "scenario", "expected_outcome",
    )
    return {k: rec[k] for k in allowed if k in rec}
