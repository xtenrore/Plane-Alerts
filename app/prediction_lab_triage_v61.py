"""Plane Alerts v6.1 Deterministic Prediction Lab Priority & Bug Triage Engine.

100% deterministic code (zero AI dependency):
- Groups raw Prediction Lab events, live v6 diagnostic records, and user feedback
  reports by deterministic root-cause fingerprint (`iss-<16hex>`).
- Automatically promotes **repeating bugs** and **uncertain-reason issues**
  (including `"Unsure"` user reports & custom free-text notes, unknown reason
  codes, and regressions of previously solved fingerprints) to **High / Critical
  Priority** (`P1` / `P0`).
- Persists lightweight review/solve workflow state in `state/triage_state_v61.json`
  and renders sorted Markdown queues (`QUEUE.md`) and JSON views for `/admin`.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

DEFAULT_ROOT = "/data/prediction_lab"
TRIAGE_SCHEMA = "plane-alerts-triage-v6.1"
VALID_TRIAGE_STATUSES = ("open", "reviewed", "solved", "wont_fix")

_state_lock = threading.Lock()


@dataclass(slots=True)
class TriageIssue:
    issue_id: str
    fingerprint: str
    problem_class: str
    reason_code: str
    stage: str
    feedback_reason: str
    altitude_band: str
    priority_score: int
    priority_band: str   # P0_CRITICAL, P1_HIGH, P2_MEDIUM, P3_LOW
    priority_label: str  # Critical, High Priority, Medium, Low
    status: str          # open, reviewed, solved, wont_fix
    is_regression: bool
    is_uncertain: bool
    is_repeating: bool
    occurrence_count: int
    recent_7d_count: int
    distinct_observers: int
    distinct_aircraft: int
    first_seen_at: str
    last_seen_at: str
    title: str
    priority_reasons: list[str] = field(default_factory=list)
    user_notes: list[str] = field(default_factory=list)
    sample_case_ids: list[str] = field(default_factory=list)
    latest_snapshot: dict[str, Any] = field(default_factory=dict)
    resolution_note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "issue_id": self.issue_id,
            "fingerprint": self.fingerprint,
            "problem_class": self.problem_class,
            "reason_code": self.reason_code,
            "stage": self.stage,
            "feedback_reason": self.feedback_reason,
            "altitude_band": self.altitude_band,
            "priority_score": self.priority_score,
            "priority_band": self.priority_band,
            "priority_label": self.priority_label,
            "status": self.status,
            "is_regression": self.is_regression,
            "is_uncertain": self.is_uncertain,
            "is_repeating": self.is_repeating,
            "occurrence_count": self.occurrence_count,
            "recent_7d_count": self.recent_7d_count,
            "distinct_observers": self.distinct_observers,
            "distinct_aircraft": self.distinct_aircraft,
            "first_seen_at": self.first_seen_at,
            "last_seen_at": self.last_seen_at,
            "title": self.title,
            "priority_reasons": list(self.priority_reasons),
            "user_notes": list(self.user_notes),
            "sample_case_ids": list(self.sample_case_ids),
            "latest_snapshot": dict(self.latest_snapshot),
            "resolution_note": self.resolution_note,
        }


def root_path(root: Path | None = None) -> Path:
    if root is not None:
        return Path(root)
    raw = os.getenv("PREDICTION_LAB_ROOT", DEFAULT_ROOT).strip() or DEFAULT_ROOT
    return Path(raw)


def _state_path(root: Path | None = None) -> Path:
    return root_path(root) / "state" / "triage_state_v61.json"


def load_triage_state(root: Path | None = None) -> dict[str, dict[str, Any]]:
    path = _state_path(root)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        issues = data.get("issues") if isinstance(data, dict) else None
        return dict(issues) if isinstance(issues, dict) else {}
    except (FileNotFoundError, OSError, ValueError, TypeError):
        return {}


def update_issue_triage_status(
    issue_id: str,
    status: str,
    *,
    note: str = "",
    last_seen_at: str = "",
    root: Path | None = None,
) -> dict[str, Any]:
    norm_status = str(status or "").strip().lower()
    if norm_status not in VALID_TRIAGE_STATUSES:
        raise ValueError(f"status must be one of {VALID_TRIAGE_STATUSES}")
    path = _state_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    with _state_lock:
        existing = load_triage_state(root)
        prev = dict(existing.get(issue_id) or {})
        entry = {
            "status": norm_status,
            "note": str(note or prev.get("note") or "")[:400],
            "updated_at": now_iso,
            "solved_at": now_iso if norm_status == "solved" else prev.get("solved_at"),
            "solved_watermark_ts": last_seen_at or now_iso if norm_status == "solved" else prev.get("solved_watermark_ts"),
        }
        existing[issue_id] = entry
        payload = (
            json.dumps({"schema": TRIAGE_SCHEMA, "issues": existing}, indent=2, sort_keys=True, ensure_ascii=False)
            + "\n"
        ).encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(prefix=".triage_v61.", suffix=".tmp", dir=str(path.parent))
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    return entry


def _altitude_band(alt_ft: float | None) -> str:
    if alt_ft is None:
        return "alt_unknown"
    f = float(alt_ft)
    if f < 3000:
        return "very_low_<3kft"
    if f < 10000:
        return "low_3k_10kft"
    if f < 24000:
        return "mid_10k_24kft"
    return "cruise_24kft+"


def _parse_iso_ts(raw: Any) -> float:
    if isinstance(raw, (int, float)):
        return float(raw)
    s = str(raw or "").strip()
    if not s:
        return 0.0
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0.0


def _iso_from_ts(ts: float) -> str:
    if ts <= 0:
        return ""
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


def classify_event_for_triage(event: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize a raw Prediction Lab event or v6 diagnostic record into an actionable bug signal.

    Routine healthy alerts/suppressions without user dislike, delivery failure, coverage gap,
    outcome miss, or uncertain reason are ignored so the bug queue stays signal-only.
    """
    # Unwrap nested `diagnostic_record` from on-disk `diagnostic_v6` files so
    # cancellations, trajectory changes, and delivery failures are visible to triage!
    if isinstance(event.get("diagnostic_record"), dict):
        merged = {**event["diagnostic_record"], **event}
        event = merged
    kind = str(event.get("kind") or "diagnostic_v6")
    fb = str(event.get("feedback_v6") or event.get("user_feedback") or event.get("feedback_reason") or "").strip().lower()
    reason = str(event.get("stable_reason_code") or event.get("reason_code") or event.get("outcome") or "").strip().upper()
    decision = str(event.get("final_decision") or event.get("decision") or "").strip().lower()
    stage = str(event.get("stage") or event.get("alert_stage") or "unknown").strip().lower()
    user_note = str(event.get("user_note") or "").strip()

    snap = event.get("alert_snapshot") if isinstance(event.get("alert_snapshot"), dict) else {}
    alt_ft = snap.get("altitude_ft") if snap.get("altitude_ft") is not None else event.get("altitude_ft")
    if alt_ft is None and event.get("altitude_m") is not None:
        try:
            alt_ft = float(event["altitude_m"]) * 3.28084
        except (TypeError, ValueError):
            alt_ft = None

    # Positive feedback ("saw_it") is confirmation of success, not a bug
    if fb == "saw_it":
        return None

    problem_class = ""
    is_uncertain = False

    if fb == "unsure":
        problem_class = "USER_REPORT_UNSURE"
        is_uncertain = True
    elif fb in {"terrain_blocked", "poor_visibility", "wrong_timing_path"}:
        problem_class = f"USER_DISLIKE_{fb.upper()}"
    elif decision == "cancel" or kind in {"trajectory_changed", "trajectory_updated"} or reason in {"CANCELLED", "CANCELLED_TRAJECTORY_LEFT_RADIUS", "CANCELLED_ROUTE_SUPPRESSED"}:
        mistake_cause = str((event.get("pre_change_mistake") or {}).get("primary_mistake_cause") or "").upper()
        problem_class = f"TRAJECTORY_CHANGED_{mistake_cause}" if mistake_cause else "TRAJECTORY_CHANGED"
    elif decision == "delivery_failure" or "DELIVERY_FAILED" in reason:
        problem_class = "TELEGRAM_DELIVERY_FAILURE"
    elif decision == "unknown_coverage" or "UNKNOWN" in reason or "UNCERTAIN" in reason:
        # Exclude benign distant terrain-not-requested records unless paired with alert/feedback
        if reason in {"TERRAIN_UNKNOWN_NOT_REQUESTED", "TERRAIN_UNKNOWN_OUTSIDE_DEM_RANGE"} and not fb:
            return None
        problem_class = "UNCERTAIN_OR_MISSING_COVERAGE"
        is_uncertain = True
    elif kind in {"outcome", "shadow_evaluation"} and str(event.get("verdict") or event.get("classification") or "").lower() in {
        "false_alert",
        "missed_pass",
        "false_positive",
        "false_negative",
    }:
        problem_class = f"OUTCOME_{str(event.get('verdict') or event.get('classification')).upper()}"
    elif event.get("error") or kind == "error":
        problem_class = "RUNTIME_ERROR"
        is_uncertain = not bool(reason)
    else:
        return None

    eff_reason = reason or (fb.upper() if fb else "UNSPECIFIED_REASON")
    alt_band = _altitude_band(alt_ft)
    fp_material = f"{problem_class}|{eff_reason}|{stage}|{decision or 'na'}|{alt_band}|{fb or 'none'}"
    fp = hashlib.sha256(fp_material.encode("utf-8")).hexdigest()[:16]

    captured_ts = _parse_iso_ts(
        event.get("captured_at") or event.get("timestamp_utc") or event.get("evaluated_at") or time_now_iso()
    )
    icao = str(snap.get("aircraft_icao24") or event.get("aircraft_icao24") or event.get("icao") or "").lower().strip()
    callsign = str(snap.get("callsign") or event.get("callsign") or "").upper().strip()
    ac_type = str(snap.get("aircraft_type") or event.get("aircraft_type") or "").upper().strip()
    obs_ref = str(event.get("observer_ref") or "obs-anon")
    case_id = str(event.get("case_id") or event.get("record_id") or "")

    compact_snap = {
        "icao24": icao,
        "callsign": callsign,
        "aircraft_type": ac_type,
        "altitude_ft": int(round(float(alt_ft))) if alt_ft is not None else None,
        "cpa_km": snap.get("cpa_km") if snap.get("cpa_km") is not None else event.get("predicted_cpa_km"),
        "distance_km": snap.get("distance_km") if snap.get("distance_km") is not None else event.get("relative_distance_km"),
        "reporting_providers": snap.get("reporting_providers") or (
            [event["observation_source"]] if event.get("observation_source") else []
        ),
        "position_age_s": snap.get("position_age_s") if snap.get("position_age_s") is not None else event.get("observation_age_s"),
        "adsb_fi_url": snap.get("adsb_fi_url") or (f"https://globe.adsb.fi/?icao={icao}" if len(icao) == 6 else None),
    }

    return {
        "fingerprint": fp,
        "problem_class": problem_class,
        "reason_code": eff_reason,
        "stage": stage,
        "decision": decision,
        "feedback_reason": fb,
        "altitude_band": alt_band,
        "is_uncertain": is_uncertain,
        "captured_ts": captured_ts,
        "observer_ref": obs_ref,
        "icao": icao,
        "case_id": case_id,
        "user_note": user_note,
        "snapshot": compact_snap,
    }


def time_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def compute_priority_score(
    *,
    occurrence_count: int,
    recent_7d_count: int,
    distinct_observers: int,
    is_uncertain: bool,
    feedback_reason: str,
    has_user_note: bool,
    problem_class: str,
    stage: str,
    last_seen_age_hours: float,
    is_regression: bool,
) -> tuple[int, str, str, list[str]]:
    """Deterministic 0–100 priority scorer (Zero AI).

    Guarantees:
    - Repeating bugs (`recent_7d_count >= 3` or `occurrence_count >= 4`) -> High Priority (`>= 55`)
    - Uncertain-reason issues & `"Unsure"` reports -> High Priority (`>= 58`, `>= 68` with note)
    - Regressions of solved fingerprints -> Critical (`>= 88`)
    """
    score = 10.0
    reasons: list[str] = []

    # 1. Frequency / repeat bug weight (0..32)
    if occurrence_count > 1:
        freq_pts = min(32.0, 9.0 * math.log2(occurrence_count + 1))
        score += freq_pts
    if recent_7d_count >= 3:
        reasons.append(f"Repeating bug ({recent_7d_count}x in last 7d)")

    # 2. Distinct affected users/observers (0..14)
    if distinct_observers >= 2:
        score += min(14.0, 5.0 * (distinct_observers - 1))
        reasons.append(f"Affects {distinct_observers} observers")

    # 3. Recency boost (0..12)
    if last_seen_age_hours <= 6.0:
        score += 12.0
    elif last_seen_age_hours <= 24.0:
        score += 8.0
    elif last_seen_age_hours <= 72.0:
        score += 4.0

    # 4. Uncertainty & User "Unsure" Report boost
    if feedback_reason == "unsure":
        score += 32.0
        reasons.append("User 'Unsure' report (ambiguous failure mode)")
    elif is_uncertain:
        score += 26.0
        reasons.append("Uncertain / unclassified root-cause reason")
    elif feedback_reason:
        score += 18.0
        reasons.append(f"User dislike ({feedback_reason})")

    if has_user_note:
        score += 12.0
        reasons.append("Includes custom user explanation")

    # 5. Stage / impact severity
    if stage in {"photo_now", "camera_ready"} or "FALSE_ALERT" in problem_class or "WRONG_TIMING" in problem_class:
        score += 10.0
        reasons.append(f"High-visibility stage ({stage})")

    # 6. Hard floors per v6.1 Triage Specification
    is_repeating = recent_7d_count >= 3 or occurrence_count >= 4
    if is_repeating:
        score = max(score, 56.0)
        if occurrence_count >= 8 or recent_7d_count >= 6:
            score = max(score, 76.0)
    if feedback_reason == "unsure" or is_uncertain:
        score = max(score, 68.0 if has_user_note else 58.0)
    if is_regression:
        score = max(score, 88.0)
        reasons.insert(0, "REGRESSION of previously solved issue")

    final_score = int(round(max(1.0, min(100.0, score))))
    if final_score >= 75:
        band, label = "P0_CRITICAL", "Critical (P0)"
    elif final_score >= 50:
        band, label = "P1_HIGH", "High Priority (P1)"
    elif final_score >= 25:
        band, label = "P2_MEDIUM", "Medium (P2)"
    else:
        band, label = "P3_LOW", "Low (P3)"
    return final_score, band, label, reasons


def _iter_disk_events(base: Path, *, max_files: int = 400, max_bytes: int = 64 * 1024 * 1024) -> Iterable[dict[str, Any]]:
    """The newest evidence, what happened to alerts before routine samples, within a size the server can afford."""
    found: list[tuple[bool, float, int, Path]] = []
    for path in (base / "raw").rglob("*"):
        if path.suffix in {".json", ".ndjson"} and not path.name.startswith("."):
            try:
                st = path.stat()
            except OSError:
                continue
            found.append((path.name.startswith("routine-"), -st.st_mtime, st.st_size, path))
    for _routine, _age, size, path in sorted(found)[:max_files]:
        max_bytes -= size
        if max_bytes < 0:
            return
        try:
            with path.open(encoding="utf-8") as handle:
                rows = list(handle) if path.suffix == ".ndjson" else [handle.read()]
        except (OSError, UnicodeDecodeError):
            continue
        for row in rows:
            try:
                obj = json.loads(row) if row.strip() else None
            except ValueError:
                continue
            if isinstance(obj, dict):
                yield obj


def build_triage_queue(
    *,
    root: Path | None = None,
    extra_events: Iterable[dict[str, Any]] = (),
    now_ts: float | None = None,
    include_closed: bool = False,
    include_live_collector: bool | None = None,
) -> dict[str, Any]:
    """Build deterministic prioritized Prediction Lab bug queue."""
    base = root_path(root)
    now_epoch = float(now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp())
    cutoff_7d = now_epoch - 7 * 86400.0
    state_map = load_triage_state(base)

    # Gather live in-memory v6 diagnostic records on default runtime queue, not isolated test roots
    use_live = (root is None) if include_live_collector is None else bool(include_live_collector)
    live_records: list[dict[str, Any]] = []
    if use_live:
        try:
            from app.intelligence.diagnostics_v6 import DEFAULT_DIAGNOSTIC_COLLECTOR_V6

            live_records = [r.to_dict() for r in DEFAULT_DIAGNOSTIC_COLLECTOR_V6.list_records()]
        except Exception:
            live_records = []

    buckets: dict[str, list[dict[str, Any]]] = {}
    seen_event_sigs: set[str] = set()
    for raw_ev in [*extra_events, *live_records, *_iter_disk_events(base)]:
        if not isinstance(raw_ev, dict):
            continue
        sig_key = str(raw_ev.get("event_id") or raw_ev.get("record_id") or "")
        if not sig_key:
            sig_key = hashlib.sha256(
                json.dumps(raw_ev, default=str, sort_keys=True).encode("utf-8")
            ).hexdigest()[:24]
        if sig_key in seen_event_sigs:
            continue
        seen_event_sigs.add(sig_key)

        classified = classify_event_for_triage(raw_ev)
        if classified is None:
            continue
        buckets.setdefault(classified["fingerprint"], []).append(classified)

    issues: list[TriageIssue] = []
    for fp, items in buckets.items():
        items.sort(key=lambda x: x["captured_ts"])
        issue_id = f"iss-{fp}"
        latest = items[-1]
        first_ts = items[0]["captured_ts"]
        last_ts = latest["captured_ts"]
        recent_7d = sum(1 for it in items if it["captured_ts"] >= cutoff_7d)
        observers = {it["observer_ref"] for it in items if it.get("observer_ref")}
        aircraft_set = {it["icao"] for it in items if it.get("icao")}
        notes = list(dict.fromkeys(it["user_note"] for it in reversed(items) if it.get("user_note")))[:5]
        case_ids = list(dict.fromkeys(it["case_id"] for it in reversed(items) if it.get("case_id")))[:6]

        saved = state_map.get(issue_id) or {}
        status = str(saved.get("status") or "open")
        is_regression = False
        if status == "solved":
            solved_wm = _parse_iso_ts(saved.get("solved_watermark_ts"))
            if solved_wm > 0 and last_ts > solved_wm + 5.0:
                # Re-occurred AFTER being marked solved -> automatic P0 Regression!
                status = "open"
                is_regression = True

        if not include_closed and status in {"solved", "wont_fix"}:
            continue

        age_h = max(0.0, (now_epoch - last_ts) / 3600.0) if last_ts > 0 else 24.0
        score, band, label, pri_reasons = compute_priority_score(
            occurrence_count=len(items),
            recent_7d_count=recent_7d,
            distinct_observers=len(observers),
            is_uncertain=any(it["is_uncertain"] for it in items),
            feedback_reason=latest["feedback_reason"],
            has_user_note=bool(notes),
            problem_class=latest["problem_class"],
            stage=latest["stage"],
            last_seen_age_hours=age_h,
            is_regression=is_regression,
        )

        snap = latest["snapshot"]
        ac_hint = f" ({snap.get('callsign') or snap.get('icao24') or 'aircraft'})" if (snap.get("callsign") or snap.get("icao24")) else ""
        title = f"{latest['problem_class'].replace('_', ' ').title()}: {latest['reason_code']}{ac_hint}"

        issues.append(
            TriageIssue(
                issue_id=issue_id,
                fingerprint=fp,
                problem_class=latest["problem_class"],
                reason_code=latest["reason_code"],
                stage=latest["stage"],
                feedback_reason=latest["feedback_reason"],
                altitude_band=latest["altitude_band"],
                priority_score=score,
                priority_band=band,
                priority_label=label,
                status=status,
                is_regression=is_regression,
                is_uncertain=any(it["is_uncertain"] for it in items),
                is_repeating=(recent_7d >= 3 or len(items) >= 4),
                occurrence_count=len(items),
                recent_7d_count=recent_7d,
                distinct_observers=len(observers),
                distinct_aircraft=len(aircraft_set),
                first_seen_at=_iso_from_ts(first_ts),
                last_seen_at=_iso_from_ts(last_ts),
                title=title,
                priority_reasons=pri_reasons,
                user_notes=notes,
                sample_case_ids=case_ids,
                latest_snapshot=snap,
                resolution_note=str(saved.get("note") or ""),
            )
        )

    issues.sort(key=lambda it: (-it.priority_score, -it.recent_7d_count, -_parse_iso_ts(it.last_seen_at), it.issue_id))
    counts_by_band = {"P0_CRITICAL": 0, "P1_HIGH": 0, "P2_MEDIUM": 0, "P3_LOW": 0}
    for it in issues:
        counts_by_band[it.priority_band] = counts_by_band.get(it.priority_band, 0) + 1

    return {
        "schema": TRIAGE_SCHEMA,
        "generated_at": _iso_from_ts(now_epoch),
        "total_issues": len(issues),
        "high_priority_count": counts_by_band["P0_CRITICAL"] + counts_by_band["P1_HIGH"],
        "counts_by_band": counts_by_band,
        "issues": [it.to_dict() for it in issues],
    }


def render_triage_markdown(queue: dict[str, Any]) -> str:
    """Render clean Markdown bug triage dashboard (`prediction_lab/QUEUE.md`)."""
    lines = [
        "# Prediction Lab — Deterministic Bug Triage Queue (v6.1)",
        "",
        f"- **Generated:** `{queue.get('generated_at')}`",
        f"- **Active Issues:** `{queue.get('total_issues', 0)}` "
        f"(**High/Critical Priority:** `{queue.get('high_priority_count', 0)}`)",
        "",
        "| Priority | Score | Issue ID | Summary | Repeats (7d/All) | Status | User Note / Context |",
        "|---|---:|---|---|---:|---|---|",
    ]
    for item in queue.get("issues") or []:
        note_preview = (item.get("user_notes") or [""])[0][:80].replace("|", "/")
        snap = item.get("latest_snapshot") or {}
        ctx = note_preview or f"{snap.get('callsign') or ''} {snap.get('aircraft_type') or ''} CPA {snap.get('cpa_km') or '?'}km".strip()
        lines.append(
            f"| **{item['priority_label']}** | {item['priority_score']} | `{item['issue_id']}` | "
            f"{item['title']} | {item['recent_7d_count']}/{item['occurrence_count']} | `{item['status']}` | {ctx} |"
        )
    if not queue.get("issues"):
        lines.append("| — | — | — | No active bug/feedback issues in queue | 0/0 | — | — |")
    lines.append("")
    return "\n".join(lines)
