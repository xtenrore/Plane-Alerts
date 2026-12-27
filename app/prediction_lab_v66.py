"""Plane Alerts v6.6 Prediction Lab intelligence, 3-strike replay filter, and storage governor.

Implements:
1. Pre-change trajectory mistake attribution (`attribute_pre_change_mistake`) for
   both in-place trajectory updates and trajectory-changed cancellations.
2. Current-engine replay verification (`replay_unhelpful_with_current_engine`) on
   every `👎 Not Helpful` marking as an objective side-clue.
3. Rolling 3-day, 3-strike per-account unhelpful mute (`UnhelpfulStrikeTracker`):
   after 3 `likely_false_marking` verdicts in 3 days, that account stops sending
   telemetry via `unhelpful` for 1 month (30 days) while still sending
   `trajectory_changed` telemetry normally.
4. Self-stabilizing Prediction Lab storage governor (`PredictionLabStorageGovernor`):
   `.ndjson.gz` compaction + oldest-first (FIFO) deletion enforcing `PREDICTION_LAB_MAX_GB`
   (default 2 GB for community installs; 20 GB on owner host) and the free space of
   app/storage_space.py.
5. Community end-of-day repeated-issue importance clustering
   (`cluster_community_daily_events`) for high-volume community telemetry review.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import gzip
import hashlib
import io
import json
import logging
import math
import os
from pathlib import Path
import shutil
import sqlite3
import threading
import time
from typing import Any, Iterable, Sequence

from app.intelligence import trajectory as traj
from app.storage_space import disk_space

logger = logging.getLogger(__name__)

# 3 wrong markings in 3 days -> 30-day (1-month) mute on unhelpful telemetry only.
STRIKE_WINDOW_S = 3 * 24 * 3600.0
STRIKE_LIMIT = 3
MUTE_DURATION_S = 30 * 24 * 3600.0  # 1 month (30 days)

DEFAULT_COMMUNITY_MAX_GB = 2.0
# Evidence younger than this stays when others have filled the disk; deleting it would not solve that.
KEEP_NEWEST_S = 24 * 3600.0
_COMPACT_MAX_BYTES = 512 * 1024 * 1024

LOW_PRIORITY_KINDS = frozenset({
    "sentinel_poll",
    "sentinel_route",
    "next60_shadow",
    "next60_expectation",
})
MEDIUM_PRIORITY_KINDS = frozenset({
    "prediction",
    "shadow_evaluation",
    "diagnostic_v6",
})
PROTECTED_KINDS = frozenset({
    "outcome",
    "trajectory_changed",
    "trajectory_updated",
    "diagnostic_feedback_v6",
    "alert_lifecycle",
    "next60_mistake",
    "next60_audit",
    "error",
})


@dataclass(slots=True, frozen=True)
class PreChangeMistakeAttribution:
    """Structured explanation of why an earlier alert forecast was mistaken before changing."""

    change_kind: str  # "trajectory_updated" | "trajectory_cancelled"
    primary_mistake_cause: str
    explanation: str
    initial_cpa_km: float | None
    new_cpa_km: float | None
    cpa_delta_km: float | None
    initial_eta_s: float | None
    new_eta_s: float | None
    eta_delta_s: float | None
    turn_rate_deg_s: float
    heading_delta_deg: float | None
    vertical_rate_mps: float | None
    position_age_s: float
    route_suppressed: bool
    provider_switched: bool

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def attribute_pre_change_mistake(
    *,
    change_kind: str,
    previous_cpa_km: float | None,
    previous_eta_s: float | None,
    previous_heading_deg: float | None,
    previous_source: str | None,
    new_prediction: Any,
    aircraft: Any,
    samples: Sequence[Any] = (),
    route_suppressed: bool = False,
    route_reason: str = "",
) -> PreChangeMistakeAttribution:
    """Classify why the pre-change trajectory forecast diverged before the alert updated/cancelled."""
    new_cpa = getattr(new_prediction, "projected_closest_km", None)
    new_eta = getattr(new_prediction, "time_to_cpa_s", None)
    turn_rate = float(getattr(new_prediction, "turn_rate_deg_s", 0.0) or 0.0)
    pos_age = max(0.0, float(getattr(aircraft, "position_age_s", 0.0) or 0.0))
    cur_source = str(getattr(aircraft, "source", "") or "").strip()
    prev_source = str(previous_source or "").strip()
    provider_switched = bool(prev_source and cur_source and prev_source != cur_source)

    cur_hdg = getattr(aircraft, "heading", None)
    if cur_hdg is None and samples:
        cur_hdg = getattr(samples[-1], "heading_deg", None)
    hdg_delta: float | None = None
    if previous_heading_deg is not None and cur_hdg is not None:
        hdg_delta = round(abs(traj._angle_delta(float(cur_hdg), float(previous_heading_deg))), 1)

    vr = getattr(aircraft, "vertical_rate_mps", None)
    if vr is None and samples:
        vr = getattr(samples[-1], "vertical_rate_mps", None)
    vr_f = float(vr) if vr is not None else None

    cpa_delta = (
        round(float(new_cpa) - float(previous_cpa_km), 3)
        if previous_cpa_km is not None and new_cpa is not None
        else None
    )
    eta_delta = (
        round(float(new_eta) - float(previous_eta_s), 2)
        if previous_eta_s is not None and new_eta is not None
        else None
    )

    # Determine root cause of the pre-change forecast mistake in priority order.
    # Avoid substring false-positives when route_suppressed=False (e.g.
    # "compatible with a genuine observer pass before landing" or
    # "not yet strong terminal-arrival evidence" on a climbing departure).
    reason_lower = route_reason.lower()
    is_climbing_departure = vr_f is not None and vr_f >= 2.0
    is_descending_arrival = vr_f is not None and vr_f <= -0.5
    if route_suppressed:
        cause = "route_veto_late_arrival"
        expl = f"Pre-change forecast missed airport arrival/route constraint ({route_reason or 'route veto'})."
    elif provider_switched:
        cause = "provider_switch_jump"
        expl = f"ADS-B source switched ({prev_source} -> {cur_source}), shifting track geometry."
    elif pos_age >= 10.0:
        cause = "predictor_stale_age_drift"
        expl = f"Delayed ADS-B observation (age {pos_age:.1f}s) caused pre-change position/ETA drift."
    elif bool(getattr(new_prediction, "altitude_relevance_applied", False)):
        cause = "predictor_3d_vr_overshoot"
        expl = "3D altitude/vertical-rate change moved the aircraft outside the 3D proximity envelope."
    elif is_climbing_departure and (
        abs(turn_rate) >= 0.35 or (hdg_delta is not None and hdg_delta >= 15.0)
    ):
        cause = "departure_turn_during_climb"
        expl = (
            f"Climbing departure turned/vectored out of initial projection "
            f"(vr={vr_f:+.1f} m/s, turn_rate={turn_rate:+.2f} deg/s, dHdg={hdg_delta}°)."
        )
    elif is_descending_arrival and (
        "verified arrival" in reason_lower
        or "before observer pass" in reason_lower
        or abs(turn_rate) >= 0.35
        or (hdg_delta is not None and hdg_delta >= 15.0)
    ):
        cause = "star_arrival_turn_before_radius"
        expl = (
            f"Descending arrival turned before entering alert radius "
            f"(vr={vr_f:+.1f} m/s, turn_rate={turn_rate:+.2f} deg/s, dHdg={hdg_delta}°)."
        )
    elif hdg_delta is not None and hdg_delta >= 22.0 and abs(turn_rate) < 0.25:
        cause = "predictor_heading_lag"
        expl = f"Aircraft heading shifted {hdg_delta:.1f}° before the pre-change estimator converged."
    elif abs(turn_rate) >= 0.45 or (hdg_delta is not None and hdg_delta >= 15.0):
        cause = "pilot_or_atc_unexpected_maneuver"
        expl = f"Aircraft executed a turn/vector after the initial alert (turn_rate={turn_rate:+.2f} deg/s, dHdg={hdg_delta}°)."
    else:
        cause = "speed_or_minor_track_drift"
        expl = f"Cumulative speed/track drift shifted CPA by {cpa_delta} km / ETA by {eta_delta}s."

    return PreChangeMistakeAttribution(
        change_kind=str(change_kind),
        primary_mistake_cause=cause,
        explanation=expl,
        initial_cpa_km=round(float(previous_cpa_km), 3) if previous_cpa_km is not None else None,
        new_cpa_km=round(float(new_cpa), 3) if new_cpa is not None else None,
        cpa_delta_km=cpa_delta,
        initial_eta_s=round(float(previous_eta_s), 1) if previous_eta_s is not None else None,
        new_eta_s=round(float(new_eta), 1) if new_eta is not None else None,
        eta_delta_s=eta_delta,
        turn_rate_deg_s=round(turn_rate, 3),
        heading_delta_deg=hdg_delta,
        vertical_rate_mps=round(vr_f, 2) if vr_f is not None else None,
        position_age_s=round(pos_age, 2),
        route_suppressed=bool(route_suppressed),
        provider_switched=provider_switched,
    )


@dataclass(slots=True, frozen=True)
class UnhelpfulReplayVerdict:
    """Side-clue verdict from replaying a `👎 Not Helpful` alert in the current engine."""

    verdict: str  # "likely_false_marking" | "likely_valid_bug" | "inconclusive"
    confidence: str  # "High" | "Medium" | "Low"
    explanation: str
    engine_enters_radius: bool | None
    engine_cpa_km: float | None
    engine_eta_s: float | None
    observed_closest_km: float | None
    alert_radius_km: float | None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def replay_unhelpful_with_current_engine(
    *,
    samples: Sequence[traj.HistorySample] = (),
    observer_lat: float | None = None,
    observer_lon: float | None = None,
    observer_altitude_m: float | None = None,
    alert_radius_km: float | None = None,
    observed_closest_km: float | None = None,
    terrain_status: str = "unknown",
    visibility_pct: float | None = None,
    now: float | None = None,
) -> UnhelpfulReplayVerdict:
    """Replay a user's `👎 Not Helpful` event in the current engine as an objective side-clue.

    Rules:
    - Never penalize a user (`likely_false_marking`) when coverage/data is incomplete
      or visibility/terrain actually degraded the pass (`inconclusive` or `likely_valid_bug`).
    - Mark `likely_false_marking` only when BOTH the current engine predicts a clean
      in-radius pass AND observed telemetry confirms the plane physically entered
      the alert radius with unobstructed terrain/visibility.
    """
    radius = float(alert_radius_km) if alert_radius_km is not None else None
    obs_cpa = float(observed_closest_km) if observed_closest_km is not None else None

    if str(terrain_status or "").lower() == "blocked":
        return UnhelpfulReplayVerdict(
            verdict="likely_valid_bug",
            confidence="High",
            explanation="Terrain line-of-sight was blocked; user dislike reflects a genuine visibility obstruction.",
            engine_enters_radius=None,
            engine_cpa_km=None,
            engine_eta_s=None,
            observed_closest_km=obs_cpa,
            alert_radius_km=radius,
        )
    if visibility_pct is not None and float(visibility_pct) < 25.0:
        return UnhelpfulReplayVerdict(
            verdict="likely_valid_bug",
            confidence="Medium",
            explanation=f"Sky visibility probability was very low ({visibility_pct:.0f}%); dislike reflects real weather blockage.",
            engine_enters_radius=None,
            engine_cpa_km=None,
            engine_eta_s=None,
            observed_closest_km=obs_cpa,
            alert_radius_km=radius,
        )

    engine_enters: bool | None = None
    engine_cpa: float | None = None
    engine_eta: float | None = None
    if samples and observer_lat is not None and observer_lon is not None and radius is not None:
        try:
            pred = traj.predict_trajectory(
                list(samples),
                float(observer_lat),
                float(observer_lon),
                radius,
                now=now,
                user_altitude_m=observer_altitude_m,
            )
            engine_enters = bool(pred.enters_alert_radius)
            engine_cpa = round(float(pred.projected_closest_km), 3)
            engine_eta = round(float(pred.time_to_cpa_s), 1) if pred.time_to_cpa_s is not None else None
        except Exception:
            engine_enters = None

    # If the current engine itself says the plane should NOT have entered radius -> valid bug!
    if engine_enters is False:
        return UnhelpfulReplayVerdict(
            verdict="likely_valid_bug",
            confidence="High",
            explanation="Current engine replay does NOT qualify this pass as entering alert radius.",
            engine_enters_radius=False,
            engine_cpa_km=engine_cpa,
            engine_eta_s=engine_eta,
            observed_closest_km=obs_cpa,
            alert_radius_km=radius,
        )

    # If we have observed closest distance and it genuinely missed the radius -> valid bug!
    if obs_cpa is not None and radius is not None and obs_cpa > radius * 1.05:
        return UnhelpfulReplayVerdict(
            verdict="likely_valid_bug",
            confidence="High",
            explanation=f"Observed closest pass ({obs_cpa:.2f} km) stayed outside configured radius ({radius:.2f} km).",
            engine_enters_radius=engine_enters,
            engine_cpa_km=engine_cpa,
            engine_eta_s=engine_eta,
            observed_closest_km=obs_cpa,
            alert_radius_km=radius,
        )

    # Both engine replay AND observed ground-truth confirm a clean in-radius pass!
    if (
        engine_enters is True
        and obs_cpa is not None
        and radius is not None
        and obs_cpa <= radius
        and str(terrain_status or "").lower() != "blocked"
    ):
        return UnhelpfulReplayVerdict(
            verdict="likely_false_marking",
            confidence="High",
            explanation=(
                f"Current engine replay confirms pass (CPA {engine_cpa} km) and observed track entered "
                f"alert radius ({obs_cpa:.2f} <= {radius:.2f} km) with no terrain/weather blockage."
            ),
            engine_enters_radius=True,
            engine_cpa_km=engine_cpa,
            engine_eta_s=engine_eta,
            observed_closest_km=obs_cpa,
            alert_radius_km=radius,
        )

    return UnhelpfulReplayVerdict(
        verdict="inconclusive",
        confidence="Low",
        explanation="Insufficient track/observed-pass evidence to prove whether dislike was a false marking.",
        engine_enters_radius=engine_enters,
        engine_cpa_km=engine_cpa,
        engine_eta_s=engine_eta,
        observed_closest_km=obs_cpa,
        alert_radius_km=radius,
    )


class UnhelpfulStrikeTracker:
    """SQLite-backed rolling 3-day 3-strike tracker with 1-month (30-day) unhelpful telemetry mute.

    When an account reaches `STRIKE_LIMIT` (3) `likely_false_marking` verdicts
    within `STRIKE_WINDOW_S` (3 days), `unhelpful` telemetry is muted for
    `MUTE_DURATION_S` (30 days), while `trajectory_changed` telemetry remains active.
    """

    def __init__(self, db_path: Path | None = None) -> None:
        if db_path is None:
            root = Path(os.getenv("PREDICTION_LAB_ROOT", "/data/prediction_lab").strip() or "/data/prediction_lab")
            db_path = root / "runtime" / "unhelpful_strikes.sqlite3"
        self.db_path = Path(db_path)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS unhelpful_strikes (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        account_key TEXT NOT NULL,
                        notification_id TEXT NOT NULL,
                        strike_epoch REAL NOT NULL,
                        verdict TEXT NOT NULL,
                        UNIQUE(account_key, notification_id)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS unhelpful_mutes (
                        account_key TEXT PRIMARY KEY,
                        muted_until_epoch REAL NOT NULL,
                        strike_count INTEGER NOT NULL,
                        updated_epoch REAL NOT NULL
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_strikes_acct_time ON unhelpful_strikes(account_key, strike_epoch)"
                )
                conn.commit()
            finally:
                conn.close()

    def record_verdict(
        self,
        *,
        account_key: str,
        notification_id: str,
        verdict: str,
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Record a replay verdict and return updated strike & 30-day mute status."""
        now_s = float(time.time() if now_epoch is None else now_epoch)
        acct = str(account_key or "").strip()
        nid = str(notification_id or "").strip() or f"anon-{int(now_s)}"
        window_start = now_s - STRIKE_WINDOW_S

        with self._lock:
            conn = self._connect()
            try:
                # Prune strikes older than the 3-day rolling window
                conn.execute("DELETE FROM unhelpful_strikes WHERE strike_epoch < ?", (window_start,))
                if verdict == "likely_false_marking" and acct:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO unhelpful_strikes
                            (account_key, notification_id, strike_epoch, verdict)
                        VALUES (?, ?, ?, ?)
                        """,
                        (acct, nid, now_s, verdict),
                    )
                row = conn.execute(
                    "SELECT COUNT(*) FROM unhelpful_strikes WHERE account_key = ? AND strike_epoch >= ?",
                    (acct, window_start),
                ).fetchone()
                strikes_3d = int(row[0] if row else 0)

                mute_row = conn.execute(
                    "SELECT muted_until_epoch FROM unhelpful_mutes WHERE account_key = ?",
                    (acct,),
                ).fetchone()
                muted_until = float(mute_row[0]) if mute_row else 0.0

                if strikes_3d >= STRIKE_LIMIT:
                    muted_until = max(muted_until, now_s + MUTE_DURATION_S)
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO unhelpful_mutes
                            (account_key, muted_until_epoch, strike_count, updated_epoch)
                        VALUES (?, ?, ?, ?)
                        """,
                        (acct, muted_until, strikes_3d, now_s),
                    )
                conn.commit()
                is_muted = muted_until > now_s
                return {
                    "account_key": acct,
                    "strikes_in_3d": strikes_3d,
                    "strike_limit": STRIKE_LIMIT,
                    "unhelpful_telemetry_muted": is_muted,
                    "muted_until_epoch": round(muted_until, 1) if is_muted else None,
                    "trajectory_changed_allowed": True,
                }
            finally:
                conn.close()

    def is_unhelpful_muted(self, account_key: str, *, now_epoch: float | None = None) -> bool:
        now_s = float(time.time() if now_epoch is None else now_epoch)
        acct = str(account_key or "").strip()
        if not acct:
            return False
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT muted_until_epoch FROM unhelpful_mutes WHERE account_key = ?",
                    (acct,),
                ).fetchone()
                return bool(row and float(row[0]) > now_s)
            finally:
                conn.close()

    def should_send_telemetry(
        self,
        account_key: str,
        event_kind: str,
        *,
        now_epoch: float | None = None,
    ) -> bool:
        """Return False ONLY for `unhelpful`/`diagnostic_feedback_v6` from a muted account.

        `trajectory_changed` and `trajectory_updated` ALWAYS remain enabled!
        """
        kind = str(event_kind or "").strip().lower()
        if kind in {"trajectory_changed", "trajectory_updated", "cancel", "outcome"}:
            return True
        if kind in {"unhelpful", "dislike", "diagnostic_feedback_v6", "feedback_unhelpful"}:
            return not self.is_unhelpful_muted(account_key, now_epoch=now_epoch)
        return True


def _max_prediction_lab_bytes() -> int:
    raw_gb = os.getenv("PREDICTION_LAB_MAX_GB", "").strip()
    if raw_gb:
        try:
            gb = float(raw_gb)
            if math.isfinite(gb) and gb > 0:
                return max(64 * 1024 * 1024, int(gb * 1024 * 1024 * 1024))
        except ValueError:
            pass
    return int(DEFAULT_COMMUNITY_MAX_GB * 1024 * 1024 * 1024)


def _file_priority_tier(file_path: Path) -> int:
    """0 = Low (evict first), 1 = Medium, 2 = Protected (evict last)."""
    name = file_path.name.lower()
    if name.startswith("key-"):
        return 2
    if name.startswith("routine-") or any(kind in name for kind in LOW_PRIORITY_KINDS):
        return 0
    if any(kind in name for kind in PROTECTED_KINDS):
        return 2
    if file_path.suffix == ".json":
        try:
            kind = json.loads(file_path.read_text(encoding="utf-8")).get("kind")
        except (OSError, ValueError, AttributeError):
            return 1
        return 0 if kind in LOW_PRIORITY_KINDS else 2 if kind in PROTECTED_KINDS else 1
    return 1


def _gzip_whole(target: Path, source: Path | bytes) -> int:
    """Write a compressed file that is there completely or not at all, and return its size."""
    target.parent.mkdir(parents=True, exist_ok=True)
    unfinished = target.with_name(f".{target.name}.tmp")
    try:
        with gzip.open(unfinished, "wb", compresslevel=6) as archive, (
            io.BytesIO(source) if isinstance(source, bytes) else source.open("rb")
        ) as plain:
            shutil.copyfileobj(plain, archive, 1 << 20)
        size = unfinished.stat().st_size
        os.replace(unfinished, target)
        return size
    finally:
        unfinished.unlink(missing_ok=True)


class PredictionLabStorageGovernor:
    """Enforces `PREDICTION_LAB_MAX_GB` with lossless `.ndjson.gz` compaction + oldest-first FIFO pruning."""

    def __init__(self, root: Path | None = None, *, max_bytes: int | None = None) -> None:
        if root is None:
            raw = os.getenv("PREDICTION_LAB_ROOT", "/data/prediction_lab").strip() or "/data/prediction_lab"
            root = Path(raw)
        self.root = Path(root)
        self.max_bytes = int(max_bytes) if max_bytes is not None else _max_prediction_lab_bytes()
        self.soft_bytes = int(self.max_bytes * 0.80)
        self.hard_bytes = int(self.max_bytes * 0.925)
        self.target_after_prune_bytes = int(self.max_bytes * 0.75)

    def compact_closed_hours(self, *, min_age_s: float = 3600.0, max_files: int = 5000) -> dict[str, int]:
        """Compress closed-hour raw files into `archive/YYYY-MM-DD/*.ndjson.gz`: batches one by one, single records together."""
        raw_root = self.root / "raw"
        archive_root = self.root / "archive"
        now_s = time.time()
        singles: dict[tuple[str, str, str], list[tuple[Path, str]]] = {}
        batches: list[Path] = []
        scanned = 0
        batch_bytes = 0
        for fpath in sorted(raw_root.glob("*/*")) if raw_root.exists() else ():
            if scanned >= max_files or batch_bytes >= _COMPACT_MAX_BYTES:
                break
            try:
                st = fpath.stat()
                if now_s - st.st_mtime < min_age_s or fpath.name.startswith("."):
                    continue
                if fpath.suffix == ".ndjson":
                    batches.append(fpath)
                    batch_bytes += st.st_size
                elif fpath.suffix == ".json":
                    obj = json.loads(fpath.read_text(encoding="utf-8"))
                    kind = str(obj.get("kind") or "unknown").strip().lower() or "unknown"
                    hour = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime("%H")
                    singles.setdefault((fpath.parent.name, kind, hour), []).append((fpath, json.dumps(obj, separators=(",", ":"), ensure_ascii=False)))
                else:
                    continue
            except (OSError, ValueError, AttributeError):
                continue
            scanned += 1

        jobs = [(archive_root / path.parent.name / f"{path.name}.gz", [path], None) for path in batches]
        jobs += [
            (archive_root / day / f"{kind}-{hour}-{int(now_s)}.ndjson.gz", [path for path, _ in items], "\n".join(line for _, line in items) + "\n")
            for (day, kind, hour), items in singles.items() if len(items) > 1
        ]
        compacted = bundles = saved = 0
        for target, sources, text in jobs:
            try:
                stats = [path.stat() for path in sources]
                size = _gzip_whole(target, sources[0] if text is None else text.encode("utf-8"))
                written_at = max(st.st_mtime for st in stats)
                os.utime(target, (written_at, written_at))  # it is as old as what is in it
            except OSError:
                break  # most likely no room left; deleting old files comes next
            bundles += 1
            saved += sum(st.st_size for st in stats) - size
            for path in sources:
                path.unlink(missing_ok=True)
                compacted += 1
            try:
                sources[0].parent.rmdir()  # only works once the day is empty
            except OSError:
                pass
        return {"compacted_files": compacted, "bundles_written": bundles, "bytes_saved": max(0, saved)}

    def _evidence_files(self) -> list[tuple[Path, float, int]]:
        """All evidence with its age and size, never the databases next to it. ``fixed/`` holds what releases dealt with."""
        found = []
        unfinished_after = time.time() - 3600.0
        for folder in ("fixed", "archive", "raw"):
            for path in (self.root / folder).rglob("*"):
                try:
                    st = path.stat()
                    if path.is_file() and not (path.name.startswith(".") and st.st_mtime > unfinished_after):
                        found.append((path, st.st_mtime, st.st_size))
                except OSError:
                    continue
        return found

    def enforce_budget(self, *, compact_age_s: float = 3600.0) -> dict[str, Any]:
        """Keep the evidence within its budget and the disk above what has to stay free.

        Compresses first. Then the oldest files go: handled ones, routine samples, everything else, and what
        happened to alerts last.
        """
        files = self._evidence_files()
        used_before = used_now = sum(size for _, _, size in files)
        space = disk_space(self.root)
        compact_stats = {"compacted_files": 0, "bundles_written": 0, "bytes_saved": 0}
        if used_now >= self.soft_bytes or (space is not None and space.state == "low"):
            compact_stats = self.compact_closed_hours(min_age_s=min(compact_age_s, 600.0))
            files = self._evidence_files()
            used_now = sum(size for _, _, size in files)
            space = disk_space(self.root)

        deleted_files = 0
        freed_bytes = 0
        over_budget = used_now - self.target_after_prune_bytes if used_now >= self.soft_bytes else 0
        # A little more than needed, so that this does not start again five minutes later.
        short_of_space = int(space.keep_free * 1.02) - space.free if space is not None and space.free < space.keep_free else 0
        if over_budget > 0 or short_of_space > 0:
            newest = time.time() - KEEP_NEWEST_S
            handled = self.root / "fixed"
            order = sorted((-1 if handled in path.parents else _file_priority_tier(path), mtime, size, path) for path, mtime, size in files)
            for tier, mtime, size, path in order:
                if freed_bytes >= max(over_budget, short_of_space):
                    break
                for_budget = freed_bytes < over_budget and (tier < 2 or used_now >= self.max_bytes)
                for_space = freed_bytes < short_of_space and (mtime < newest or (tier < 2 and space.state == "full"))
                if not for_budget and not for_space:
                    continue
                try:
                    path.unlink()
                except OSError:
                    continue
                deleted_files += 1
                freed_bytes += size
                used_now -= size

        return {
            "max_bytes": self.max_bytes,
            "soft_bytes": self.soft_bytes,
            "used_before_bytes": used_before,
            "used_after_bytes": used_now,
            "deleted_files": deleted_files,
            "freed_bytes": freed_bytes,
            **compact_stats,
        }


# Importance weights for community end-of-day repeated-issue clustering
_IMPORTANCE_WEIGHTS: dict[str, int] = {
    "error": 100,
    "runtime_error": 100,
    "trajectory_cancelled": 90,
    "trajectory_changed": 90,
    "trajectory_updated": 80,
    "unhelpful_valid_bug": 85,
    "delivery_failure": 75,
    "provider_failover": 65,
    "terrain_or_weather": 50,
    "unknown_coverage": 40,
    "other": 20,
}


def _community_issue_signature(event: dict[str, Any]) -> tuple[str, str, int]:
    kind = str(event.get("kind") or "other").strip().lower()
    mistake = str(
        (event.get("pre_change_mistake") or {}).get("primary_mistake_cause")
        or event.get("primary_mistake_cause")
        or ""
    ).strip().lower()
    reason = str(event.get("stable_reason_code") or event.get("reason_code") or "").strip().upper()
    replay_verdict = str(
        (event.get("unhelpful_replay") or {}).get("verdict")
        or event.get("replay_verdict")
        or ""
    ).strip().lower()

    if kind == "error" or event.get("error"):
        cat = "runtime_error"
    elif kind in {"trajectory_changed", "trajectory_cancelled"} or "CANCELLED" in reason:
        cat = "trajectory_cancelled"
    elif kind == "trajectory_updated":
        cat = "trajectory_updated"
    elif kind == "diagnostic_feedback_v6" and replay_verdict == "likely_valid_bug":
        cat = "unhelpful_valid_bug"
    elif "DELIVERY_FAILED" in reason:
        cat = "delivery_failure"
    elif "PROVIDER" in reason or "FAILOVER" in reason:
        cat = "provider_failover"
    elif "TERRAIN" in reason or "WEATHER" in reason:
        cat = "terrain_or_weather"
    elif "UNKNOWN" in reason:
        cat = "unknown_coverage"
    else:
        cat = "other"

    sig_key = f"{cat}|{mistake or reason or kind}"
    sig_hash = hashlib.sha256(sig_key.encode("utf-8")).hexdigest()[:12]
    weight = _IMPORTANCE_WEIGHTS.get(cat, 20)
    return f"{cat}:{sig_hash}", sig_key, weight


def cluster_community_daily_events(
    events: Iterable[dict[str, Any]],
    *,
    high_volume_threshold: int = 50,
    min_repeats: int = 2,
) -> dict[str, Any]:
    """Community-only end-of-day triage: filter & mark repeated issues, most important first.

    NEVER applied to the owner's local Prediction Lab (which keeps full raw detail).
    When community event count exceeds `high_volume_threshold`, keeps and marks
    repeatedly occurring issue clusters (`count >= min_repeats`), sorted by
    `(importance_score DESC, occurrence_count DESC)` so critical repeated bugs
    appear first, followed by lower-priority items.
    """
    all_events = [e for e in events if isinstance(e, dict)]
    total = len(all_events)
    high_volume = total > int(high_volume_threshold)

    clusters: dict[str, dict[str, Any]] = {}
    for ev in all_events:
        cid, label, base_weight = _community_issue_signature(ev)
        entry = clusters.get(cid)
        if entry is None:
            entry = {
                "cluster_id": cid,
                "signature": label,
                "base_importance": base_weight,
                "count": 0,
                "unique_instances": set(),
                "repeated": False,
                "sample_event_ids": [],
                "latest_captured_at": "",
            }
            clusters[cid] = entry
        entry["count"] += 1
        inst = str(ev.get("install_uuid") or ev.get("observer_ref") or "anon")
        entry["unique_instances"].add(inst)
        eid = str(ev.get("event_id") or ev.get("notification_id") or "")
        if eid and len(entry["sample_event_ids"]) < 5:
            entry["sample_event_ids"].append(eid)
        cap = str(ev.get("captured_at") or ev.get("timestamp_utc") or "")
        if cap > entry["latest_captured_at"]:
            entry["latest_captured_at"] = cap

    ranked: list[dict[str, Any]] = []
    filtered_singletons = 0
    for entry in clusters.values():
        cnt = int(entry["count"])
        is_repeated = cnt >= int(min_repeats)
        if high_volume and not is_repeated and int(entry["base_importance"]) < 100:
            filtered_singletons += 1
            continue
        # Importance score prioritizes severity first, then cross-instance repetition & volume
        inst_count = len(entry["unique_instances"])
        importance_score = int(entry["base_importance"]) * 100 + min(500, inst_count * 25 + cnt * 5)
        ranked.append({
            "cluster_id": entry["cluster_id"],
            "signature": entry["signature"],
            "base_importance": entry["base_importance"],
            "importance_score": importance_score,
            "count": cnt,
            "unique_instances": inst_count,
            "repeated": is_repeated,
            "priority_rank": "HIGH" if entry["base_importance"] >= 80 else ("MEDIUM" if entry["base_importance"] >= 50 else "LOW"),
            "sample_event_ids": entry["sample_event_ids"],
            "latest_captured_at": entry["latest_captured_at"],
        })

    ranked.sort(key=lambda r: (-r["importance_score"], -r["count"], r["signature"]))
    return {
        "total_events": total,
        "high_volume_filtered": high_volume,
        "filtered_singleton_clusters": filtered_singletons,
        "cluster_count": len(ranked),
        "clusters": ranked,
    }
