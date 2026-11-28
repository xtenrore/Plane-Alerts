"""Handler for notification feedback (Like/Dislike).

When a user clicks 👍 or 👎:
- Persists feedback record in MongoDB.
- On 👍 (Like): Confirms positive feedback.
- On 👎 (Dislike):
  - Triggers incremental re-learning (+25 test planes) for the user's location.
  - Consults AI Judge to analyze why the notification was undesirable.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from typing import Any

from telegram import Update
from telegram.constants import ParseMode

from app.aircraft.ai_judge import ai_judge
from app.aircraft.learner import provider_learner
from app.bot.keyboards import (
    CB_FB_DISLIKE_PREFIX,
    CB_FB_LIKE_PREFIX,
    CB_FB_V6_PREFIX,
    diagnostic_feedback_keyboard,
)
from app.database import (
    feedback_col,
    locations_col,
    notification_history_col,
)
from app.intelligence.diagnostics_v6 import (
    V6_FEEDBACK_LABELS,
    normalize_v6_feedback_reason,
)
from app.worker.diagnostics_runtime_v6 import enqueue_feedback_diagnostic_v6

logger = logging.getLogger(__name__)


async def _ack_query_safe(query: Any, text: str | None = None) -> None:
    try:
        if text:
            await query.answer(text)
        else:
            await query.answer()
    except Exception:
        pass


async def handle_feedback_callback(update: Update) -> None:
    """Process callback query for notification like/dislike and 5-way diagnostic feedback buttons."""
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

    # Get user location for geohash
    loc = await locations_col().find_one({"user_id": user_id})
    geohash = loc.get("geohash", "") if loc else ""

    # Trigger re-learning (+25 test planes)
    if geohash:
        await provider_learner.trigger_relearning(
            user_id=user_id, geohash=geohash, extra_planes=25
        )

    # Lookup notification details for AI investigation
    notif_doc = await notification_history_col().find_one(
        {"_id": notif_id}
    ) or await notification_history_col().find_one(
        {"user_id": user_id, "aircraft_icao24": notif_id}
    )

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
    """Persist explicit 5-way Phase 1 user feedback (`saw_it`, `terrain_blocked`, `poor_visibility`, `wrong_timing_path`, `unsure`)."""
    try:
        normalized = normalize_v6_feedback_reason(reason_token)
    except ValueError:
        return

    label = V6_FEEDBACK_LABELS.get(normalized, normalized)
    legacy_polarity = "like" if normalized == "saw_it" else ("unsure" if normalized == "unsure" else "dislike")
    await feedback_col().update_one(
        {"user_id": user_id, "notification_id": notif_id},
        {
            "$set": {
                "user_id": user_id,
                "notification_id": notif_id,
                "feedback": legacy_polarity,
                "feedback_v6": normalized,
                "updated_at": datetime.now(timezone.utc),
            }
        },
        upsert=True,
    )

    notif_doc = await notification_history_col().find_one({"_id": notif_id})
    icao24 = str((notif_doc or {}).get("aircraft_icao24") or "")
    enqueue_feedback_diagnostic_v6(
        user_id=user_id,
        notification_id=notif_id,
        feedback_reason=normalized,
        icao24=icao24,
    )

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

