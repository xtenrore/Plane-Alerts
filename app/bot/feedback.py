"""Handler for notification feedback (Like/Dislike + v6.1 Unsure Free-Text & Alert Snapshot).

When a user clicks 👍 or 👎:
- Persists feedback record in MongoDB/SQLite.
- On 👍 (Like): Confirms positive feedback.
- On 👎 (Dislike):
  - Triggers incremental re-learning (+25 test planes) for the user's location.
  - Consults AI Judge to analyze why the notification was undesirable.
- On ❔ Unsure (v6.1):
  - Saves a sanitized Alert Context Snapshot (ICAO24, callsign, type, altitude,
    speed, CPA/ETA, reporting ADS-B providers, position age, weather, adsb.fi link)
    and invites an optional free-text explanation pushed to High Priority in
    Prediction Lab.
"""

from __future__ import annotations

import html
import logging
import time
from datetime import datetime, timezone
from typing import Any

from telegram import Update
from telegram.constants import ParseMode

from app.aircraft.ai_judge import ai_judge
from app.aircraft.learner import provider_learner
from app.bot.flight_links import adsb_fi_url
from app.bot.keyboards import (
    CB_FB_DISLIKE_PREFIX,
    CB_FB_LIKE_PREFIX,
    CB_FB_SKIP_NOTE_PREFIX,
    CB_FB_V6_PREFIX,
    diagnostic_feedback_keyboard,
    skip_feedback_note_keyboard,
)
from app.bot.states import UserState, clear_user_state, get_temp_data, set_user_state
import app.database as _database
from app.database import (
    feedback_col,
    get_db,
    locations_col,
)
from app.intelligence.diagnostics_v6 import (
    V6_FEEDBACK_LABELS,
    normalize_v6_feedback_reason,
)
from app.prediction_lab_v66 import (
    UnhelpfulStrikeTracker,
    replay_unhelpful_with_current_engine,
)
from app.worker.diagnostics_runtime_v6 import enqueue_feedback_diagnostic_v6

logger = logging.getLogger(__name__)
FEEDBACK_NOTE_TTL_S = 600.0
_strike_tracker: UnhelpfulStrikeTracker | None = None


def notification_history_col():
    """Dynamic lookup so operational_storage_policy_v563's live patch is always respected."""
    return _database.notification_history_col()


def _get_strike_tracker() -> UnhelpfulStrikeTracker:
    global _strike_tracker
    if _strike_tracker is None:
        _strike_tracker = UnhelpfulStrikeTracker()
    return _strike_tracker


async def _ack_query_safe(query: Any, text: str | None = None) -> None:
    try:
        if text:
            await query.answer(text)
        else:
            await query.answer()
    except Exception:
        pass


async def build_sanitized_alert_snapshot(user_id: int, notif_id: str, notif_doc: dict[str, Any] | None = None) -> dict[str, Any]:
    """Assemble privacy-safe alert context snapshot for debugging (e.g., hidden GLEX / BKI301 cases)."""
    snap_doc: dict[str, Any] | None = None
    try:
        snap_doc = await get_db()["photo_alert_snapshots"].find_one({"_id": notif_id, "user_id": user_id})
    except Exception:
        snap_doc = None

    nd = notif_doc or {}
    sd = snap_doc or {}
    icao = str(sd.get("aircraft_icao24") or nd.get("aircraft_icao24") or "").strip().lower()
    callsign = str(sd.get("callsign") or nd.get("callsign") or "").strip().upper()
    ac_type = str(sd.get("aircraft_type") or nd.get("aircraft_type") or "").strip().upper()
    alt_m = sd.get("altitude_m") if sd.get("altitude_m") is not None else nd.get("altitude_m")
    alt_ft = int(round(float(alt_m) * 3.28084)) if alt_m is not None else None
    spd_kt = sd.get("ground_speed_kt")
    if spd_kt is None and sd.get("speed_ms") is not None:
        spd_kt = int(round(float(sd["speed_ms"]) * 1.943844))
    providers = list(sd.get("reporting_providers") or nd.get("reporting_providers") or [])

    return {
        "notification_id": str(notif_id),
        "aircraft_icao24": icao,
        "callsign": callsign,
        "aircraft_type": ac_type,
        "stage": str(sd.get("stage") or nd.get("stage") or ""),
        "cpa_km": sd.get("cpa_km") if sd.get("cpa_km") is not None else nd.get("projected_closest_km"),
        "distance_km": sd.get("distance_km") if sd.get("distance_km") is not None else nd.get("distance_km"),
        "altitude_ft": alt_ft,
        "ground_speed_kt": spd_kt,
        "position_age_s": sd.get("position_age_s"),
        "eta_seconds": sd.get("eta_seconds"),
        "reporting_providers": providers,
        "provider_count": len(providers),
        "sky_condition": sd.get("sky_condition"),
        "visibility_probability_pct": sd.get("visibility_probability_pct"),
        "adsb_fi_url": sd.get("tracker_url") or adsb_fi_url(callsign=callsign, icao24=icao),
    }


async def handle_feedback_callback(update: Update) -> None:
    """Process callback query for notification like/dislike, 5-way feedback, and Skip note."""
    query = update.callback_query
    if query is None or query.data is None:
        return

    await _ack_query_safe(query)
    user = update.effective_user
    if user is None:
        return

    data = query.data
    user_id = user.id

    if data.startswith(CB_FB_LIKE_PREFIX):
        notif_id = data[len(CB_FB_LIKE_PREFIX):]
        await _on_like(query, user_id, notif_id)
    elif data.startswith(CB_FB_DISLIKE_PREFIX):
        notif_id = data[len(CB_FB_DISLIKE_PREFIX):]
        await _on_dislike(query, user_id, notif_id)
    elif data.startswith(CB_FB_V6_PREFIX):
        rest = data[len(CB_FB_V6_PREFIX):]
        reason_token, sep, notif_id = rest.partition(":")
        if sep and notif_id:
            await _on_v6_reason(query, user_id, notif_id, reason_token)
    elif data.startswith(CB_FB_SKIP_NOTE_PREFIX):
        notif_id = data[len(CB_FB_SKIP_NOTE_PREFIX):]
        await _on_skip_note(query, user_id, notif_id)


async def _on_like(query: Any, user_id: int, notif_id: str) -> None:
    """User liked the notification (records canonical `saw_it` diagnostic feedback)."""
    await feedback_col().update_one(
        {"user_id": user_id, "notification_id": notif_id},
        {
            "$set": {
                "user_id": user_id,
                "notification_id": notif_id,
                "feedback": "like",
                "feedback_v6": "saw_it",
                "updated_at": datetime.now(timezone.utc),
            }
        },
        upsert=True,
    )
    enqueue_feedback_diagnostic_v6(
        user_id=user_id,
        notification_id=notif_id,
        feedback_reason="saw_it",
    )

    if query.message:
        await query.message.reply_text(
            "👍 Thank you! Recorded as <b>Saw aircraft pass clearly</b>.\n"
            "<i>If visibility or timing differed, choose an option below:</i>",
            parse_mode=ParseMode.HTML,
            reply_markup=diagnostic_feedback_keyboard(notif_id),
        )


async def _on_dislike(query: Any, user_id: int, notif_id: str) -> None:
    """User disliked the notification — trigger re-learning + prompt 5-way diagnostic cause."""
    await feedback_col().update_one(
        {"user_id": user_id, "notification_id": notif_id},
        {
            "$set": {
                "user_id": user_id,
                "notification_id": notif_id,
                "feedback": "dislike",
                "updated_at": datetime.now(timezone.utc),
            }
        },
        upsert=True,
    )

    loc = await locations_col().find_one({"user_id": user_id})
    geohash = loc.get("geohash", "") if loc else ""

    if geohash:
        await provider_learner.trigger_relearning(
            user_id=user_id, geohash=geohash, extra_planes=25
        )

    notif_doc = await notification_history_col().find_one(
        {"_id": notif_id}
    ) or await notification_history_col().find_one(
        {"user_id": user_id, "aircraft_icao24": notif_id}
    )
    snapshot = await build_sanitized_alert_snapshot(user_id, notif_id, notif_doc)
    icao24 = str((notif_doc or {}).get("aircraft_icao24") or snapshot.get("aircraft_icao24") or "")

    # Replay the marked-unhelpful alert in the current engine as an objective side-clue
    # and enforce the 3-wrong-markings-in-3-days -> 30-day unhelpful telemetry mute.
    replay_verdict_dict: dict[str, Any] = {}
    strike_status: dict[str, Any] = {}
    try:
        from app.prediction_lab_files_v55 import observer_ref
        from app.worker import monitor as _mon

        hist = _mon._history.get(icao24) if icao24 else []
        obs_lat = loc.get("latitude") if isinstance(loc, dict) else None
        obs_lon = loc.get("longitude") if isinstance(loc, dict) else None
        obs_rad = loc.get("radius_km") if isinstance(loc, dict) else None
        verdict = replay_unhelpful_with_current_engine(
            samples=hist,
            observer_lat=obs_lat,
            observer_lon=obs_lon,
            alert_radius_km=obs_rad,
            observed_closest_km=(notif_doc or {}).get("observed_closest_km") or snapshot.get("distance_km"),
            visibility_pct=snapshot.get("visibility_probability_pct"),
        )
        replay_verdict_dict = verdict.as_dict()
        strike_status = _get_strike_tracker().record_verdict(
            account_key=observer_ref(user_id),
            notification_id=notif_id,
            verdict=verdict.verdict,
        )
    except Exception:
        logger.debug("unhelpful_replay_check_failed notif_id=%s", notif_id, exc_info=True)

    # Immediately write baseline 👎 feedback to Prediction Lab (even if user does not
    # click a 2nd follow-up button!), attaching replay_verdict & 3-strike mute metadata.
    enriched_snapshot = {
        **snapshot,
        "unhelpful_replay": replay_verdict_dict,
        "strike_status": strike_status,
    }
    enqueue_feedback_diagnostic_v6(
        user_id=user_id,
        notification_id=notif_id,
        feedback_reason="wrong_timing_path",
        icao24=icao24,
        alert_snapshot=enriched_snapshot,
    )
    try:
        from app.prediction_lab_files_v55 import observer_ref
        from app.telemetry_v67 import community_telemetry

        community_telemetry.bump_counter("unhelpful_marks")
        if _get_strike_tracker().should_send_telemetry(
            account_key=observer_ref(user_id),
            event_kind="unhelpful",
        ):
            community_telemetry.emit_background(
                kind="diagnostic_feedback_v6",
                stable_reason_code="UNHELPFUL_FEEDBACK",
                unhelpful_replay=replay_verdict_dict,
                extra={
                    "aircraft_type": snapshot.get("aircraft_type") or "",
                    "stage": snapshot.get("stage") or "",
                    "provider_count": snapshot.get("provider_count") or 0,
                    "strike_muted": False,
                },
            )
    except Exception:
        logger.debug("unhelpful_telemetry_emit_failed notif_id=%s", notif_id, exc_info=True)

    ai_analysis = ""
    if notif_doc and ai_judge.can_call():
        try:
            icao = notif_doc.get("aircraft_icao24", notif_id)
            ac_type = notif_doc.get("aircraft_type", "Unknown")
            dist = notif_doc.get("distance_km", 0.0)
            providers = notif_doc.get("reporting_providers", ["all"])

            ai_analysis = await ai_judge.analyze_dislike(
                icao24=icao,
                aircraft_type=ac_type,
                distance_km=dist,
                providers_reporting=providers,
                user_feedback="User marked this alert as not helpful or wrong",
            )
            logger.info("AI dislike analysis for user %d: %s", user_id, ai_analysis)
        except Exception as exc:
            logger.debug("AI dislike analysis error: %s", exc)

    reply_msg = (
        "🔄 <b>Feedback recorded!</b>\n\n"
        "What happened with this pass? Choose one below so we can separate terrain, "
        "visibility, and trajectory/ETA issues:\n"
    )
    if ai_analysis and ai_analysis != "UNKNOWN":
        reply_msg += f"\n🤖 <i>AI Analysis: {ai_analysis}</i>"

    if query.message:
        await query.message.reply_text(
            reply_msg,
            parse_mode=ParseMode.HTML,
            reply_markup=diagnostic_feedback_keyboard(notif_id),
        )


async def _on_v6_reason(query: Any, user_id: int, notif_id: str, reason_token: str) -> None:
    """Persist explicit 5-way user feedback; on `unsure`, capture alert snapshot & invite custom note."""
    try:
        normalized = normalize_v6_feedback_reason(reason_token)
    except ValueError:
        return

    label = V6_FEEDBACK_LABELS.get(normalized, normalized)
    legacy_polarity = "like" if normalized == "saw_it" else ("unsure" if normalized == "unsure" else "dislike")
    notif_doc = await notification_history_col().find_one({"_id": notif_id})
    icao24 = str((notif_doc or {}).get("aircraft_icao24") or "")
    snapshot = await build_sanitized_alert_snapshot(user_id, notif_id, notif_doc)

    await feedback_col().update_one(
        {"user_id": user_id, "notification_id": notif_id},
        {
            "$set": {
                "user_id": user_id,
                "notification_id": notif_id,
                "feedback": legacy_polarity,
                "feedback_v6": normalized,
                "alert_snapshot": snapshot,
                "updated_at": datetime.now(timezone.utc),
            }
        },
        upsert=True,
    )

    try:
        await notification_history_col().update_one(
            {"_id": notif_id},
            {"$set": {"feedback_reason": normalized, "feedback_at": datetime.now(timezone.utc)}},
        )
    except Exception:
        pass

    enqueue_feedback_diagnostic_v6(
        user_id=user_id,
        notification_id=notif_id,
        feedback_reason=normalized,
        icao24=icao24 or snapshot.get("aircraft_icao24") or "",
        alert_snapshot=snapshot,
    )

    if normalized == "unsure":
        try:
            await set_user_state(
                user_id,
                UserState.WAITING_FEEDBACK_NOTE,
                temp_data={
                    "feedback_notif_id": notif_id,
                    "feedback_icao24": icao24 or snapshot.get("aircraft_icao24") or "",
                    "alert_snapshot": snapshot,
                    "expires_ts": time.time() + FEEDBACK_NOTE_TTL_S,
                },
            )
        except Exception:
            pass

        prompt_html = (
            f"✅ <b>Diagnostic feedback saved:</b> {label}\n\n"
            "📝 <b>Optional — tell us what went wrong:</b>\n"
            "Send a short message describing what happened (for example: "
            "<i>plane never appeared, hidden/private jet on tracker, wrong direction, clouds</i>), "
            "and we'll save it with the alert snapshot at <b>High Priority</b> in Prediction Lab."
        )
        markup = skip_feedback_note_keyboard(notif_id)
        if query.message:
            try:
                await query.message.edit_text(prompt_html, parse_mode=ParseMode.HTML, reply_markup=markup)
            except Exception:
                await query.message.reply_text(prompt_html, parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    if query.message:
        try:
            await query.message.edit_text(
                f"✅ <b>Diagnostic feedback saved:</b> {label}",
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            await query.message.reply_text(
                f"✅ <b>Diagnostic feedback saved:</b> {label}",
                parse_mode=ParseMode.HTML,
            )


async def _on_skip_note(query: Any, user_id: int, notif_id: str) -> None:
    """Clear optional free-text state when user taps Skip."""
    try:
        await clear_user_state(user_id)
    except Exception:
        pass
    if query.message:
        try:
            await query.message.edit_text(
                "✅ <b>Diagnostic feedback saved:</b> Unsure (flagged High Priority in Prediction Lab).",
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass


async def handle_feedback_note_text(update: Update, user_id: int, text: str) -> bool:
    """Save custom free-text explanation for an `Unsure` report with full alert snapshot."""
    msg = update.message
    if msg is None:
        return False
    temp = await get_temp_data(user_id)
    expires_ts = float(temp.get("expires_ts") or 0.0)
    notif_id = str(temp.get("feedback_notif_id") or "").strip()
    if not notif_id or (expires_ts and time.time() > expires_ts):
        await clear_user_state(user_id)
        return False

    cleaned_note = str(text or "").strip()[:500]
    if not cleaned_note or cleaned_note.lower() in {"skip", "cancel"}:
        await clear_user_state(user_id)
        await msg.reply_text("✅ Feedback kept without extra note.", parse_mode=ParseMode.HTML)
        return True

    snapshot = temp.get("alert_snapshot")
    if not isinstance(snapshot, dict):
        snapshot = await build_sanitized_alert_snapshot(user_id, notif_id)
    icao24 = str(temp.get("feedback_icao24") or snapshot.get("aircraft_icao24") or "")
    now = datetime.now(timezone.utc)

    await feedback_col().update_one(
        {"user_id": user_id, "notification_id": notif_id},
        {
            "$set": {
                "user_id": user_id,
                "notification_id": notif_id,
                "feedback": "unsure",
                "feedback_v6": "unsure",
                "user_note": cleaned_note,
                "alert_snapshot": snapshot,
                "priority": "high",
                "updated_at": now,
            }
        },
        upsert=True,
    )
    try:
        await notification_history_col().update_one(
            {"_id": notif_id},
            {"$set": {"feedback_reason": "unsure", "user_note": cleaned_note, "feedback_at": now}},
        )
    except Exception:
        pass

    enqueue_feedback_diagnostic_v6(
        user_id=user_id,
        notification_id=notif_id,
        feedback_reason="unsure",
        icao24=icao24,
        user_note=cleaned_note,
        alert_snapshot=snapshot,
    )
    await clear_user_state(user_id)
    await msg.reply_text(
        "✅ <b>Explanation saved with alert snapshot!</b>\n"
        f"<i>“{html.escape(cleaned_note)}”</i>\n"
        "Queued at <b>High Priority</b> in Prediction Lab for bug triage.",
        parse_mode=ParseMode.HTML,
    )
    return True
