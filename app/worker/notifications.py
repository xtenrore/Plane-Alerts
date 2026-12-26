"""Telegram notifications for Plane Alerts spotting alerts."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import escape

from telegram import Bot, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError, TelegramError
from telegram.request import HTTPXRequest

from app.aircraft.models import NormalizedAircraft
from app.config import settings
from app.database import get_db, locations_col, users_col
from app.photography.keyboards import notification_actions_keyboard
from app.v7.alert_books import alert_books
from app.v7.channels.reach import Reach, Unreachable
from app.v7.channels.telegram_legacy import telegram_trouble
from app.v7.channels.webpush import webpush_channel
from app.worker.alert_delivery import Attempt, alert_delivery
from app.worker.notification_telemetry import enqueue_auxiliary, enqueue_notification_event

logger = logging.getLogger(__name__)
_TELEGRAM_LANES = 20
_send_semaphore = asyncio.Semaphore(_TELEGRAM_LANES)
_MIN_SEND_INTERVAL = 0.05
# Telegram stops a bot at about 30 messages a second, and at one a second in the same chat.
_TELEGRAM_GAP_S = 0.04
_TELEGRAM_CHAT_REST_S = 1.0
_next_telegram_turn = 0.0
_telegram_reach = Reach()
_bot_instance: Bot | None = None
_LOCATION_CACHE_TTL_S = 600.0
_LOCATION_CACHE_MAX = 2048
_location_cache: OrderedDict[int, tuple[float, float, float]] = OrderedDict()


@dataclass(frozen=True, slots=True)
class DeliveryNote:
    """What the last try in this task learned besides the message id it returned."""

    suppressed: str | None = None  # not sent on purpose, and why
    again: bool | None = None  # whether another try makes sense; None: yes, if there is no message id
    busy: bool = False  # the service is out of reach or has a long line, so the pause does not grow
    reason: str = ""
    retry_after_s: float = 0.0
    rest_s: float = 0.0


_delivery_note: ContextVar[DeliveryNote] = ContextVar("plane_alerts_delivery_note", default=DeliveryNote())


def note_delivery(**note) -> None:
    _delivery_note.set(DeliveryNote(**note))


def last_attempt(message_id: int | None) -> Attempt:
    """The last delivery call in this task, in the form the delivery queue works with."""
    note = _delivery_note.get()
    return Attempt(
        message_id=message_id,
        again=note.again if note.again is not None else message_id is None,
        busy=note.busy,
        reason=note.suppressed or note.reason,
        retry_after_s=note.retry_after_s,
        rest_s=note.rest_s,
    )


def set_last_delivery_suppressed_reason(reason: str | None) -> None:
    """Record why the most recent delivery call intentionally returned None."""
    note_delivery(suppressed=reason, again=False if reason else None)


def get_last_delivery_suppressed_reason() -> str | None:
    """Return the intentional suppression reason from the last delivery call, if any."""
    return _delivery_note.get().suppressed


def _safe(v: str) -> str:
    return escape(v or "", quote=True)


def _safe_provider_text(value: str) -> str:
    """Backward-compatible provider escaping helper retained for callers/tests."""
    return _safe(value)


def _get_bot() -> Bot:
    global _bot_instance
    if _bot_instance is None or _bot_instance.token != settings.telegram_bot_token:
        # The library's own default is a single connection, so a second message would wait for the first.
        request = HTTPXRequest(
            connection_pool_size=_TELEGRAM_LANES, connect_timeout=5.0, read_timeout=8.0, write_timeout=5.0, pool_timeout=5.0
        )
        _bot_instance = Bot(token=settings.telegram_bot_token, request=request)
    return _bot_instance


async def _telegram_turn(*, update: bool = False) -> float:
    """Wait for this bot's next free moment. When the line is long, return the seconds to stay away instead:
    a live update gives way sooner than a new alert."""
    global _next_telegram_turn
    now = time.monotonic()
    wait = max(0.0, _next_telegram_turn - now)
    if wait > (1.0 if update else 5.0):
        return wait
    _next_telegram_turn = now + wait + _TELEGRAM_GAP_S
    if wait:
        await asyncio.sleep(wait)
    return 0.0


async def send_telegram_text(chat_id: int, html_text: str) -> None:
    """One message to a chat that a web account linked. Raises when Telegram refuses it."""
    token = settings.telegram_bot_token.strip()
    if not token or token == "your_bot_token_from_botfather":
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured.")
    if _telegram_reach.must_wait() or await _telegram_turn():
        raise Unreachable
    async with _send_semaphore:
        with _telegram_reach.attempt(is_answer=_telegram_answered):
            await _get_bot().send_message(
                chat_id=chat_id, text=html_text, parse_mode=ParseMode.HTML, disable_web_page_preview=True
            )


def _telegram_answered(exc: Exception) -> bool:
    return not isinstance(exc, NetworkError) or isinstance(exc, BadRequest)


async def close_delivery() -> None:
    """Send what is due, save what is known about it, then close the connections."""
    for close in (alert_delivery.close, alert_books.close, webpush_channel.close, _close_bot):
        try:
            await close()
        except Exception:
            logger.exception("delivery_close_failed")


async def _close_bot() -> None:
    global _bot_instance
    bot, _bot_instance = _bot_instance, None
    if isinstance(bot, Bot):
        await bot.request.shutdown()


def _clock(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    s = max(0, int(round(seconds)))
    return f"{s // 60:02d}:{s % 60:02d}"


def _identity(ac: NormalizedAircraft) -> str:
    callsign = _safe(ac.callsign)
    aircraft_type = _safe(ac.aircraft_type or ac.display_type or "Aircraft")
    if callsign:
        return f"<b>{callsign}</b> · <code>{aircraft_type}</code>"
    return f"<b>{aircraft_type}</b>"


def _flight_status_line(ac: NormalizedAircraft, pred) -> str:
    parts = [f"<b>{escape(pred.state)}</b>", escape(pred.confidence)]
    if ac.altitude is not None:
        parts.append(f"{int(round(ac.altitude * 3.28084)):,} ft")
    if ac.ground_speed is not None:
        parts.append(f"{int(round(ac.ground_speed))} kt")
    return " · ".join(parts)


def _camera_line(camera) -> str | None:
    if not camera:
        return None
    parts = [camera.shutter_speed, camera.aperture, escape(camera.iso)]
    focal = escape(camera.focal_length) if getattr(camera, "focal_length", None) else None
    if focal:
        parts.append(focal)
    elif getattr(camera, "focal_range_mm", None):
        lo, hi = camera.focal_range_mm
        parts.append(f"{lo}–{hi} mm")
    return "📷 " + " · ".join(parts)


def _conditions_line(environment, altitude_m: float | None = None) -> str | None:
    if not environment:
        return None
    from app.intelligence.contrails_v61 import should_display_contrail_on_alert

    solar = environment.get("solar")
    atm = environment.get("atmosphere")
    con = environment.get("contrail")
    sky_adv = environment.get("sky_advisory")
    parts: list[str] = []
    if solar and getattr(solar, "lighting_relationship", "unknown") != "unknown":
        parts.append(escape(solar.lighting_relationship))
    if atm and getattr(atm, "heat_haze", "Unknown") != "Unknown":
        parts.append(f"Haze {escape(atm.heat_haze)}")
    if sky_adv and sky_adv.visibility_probability_pct is not None and not sky_adv.weather_note:
        parts.append(f"Sky vis ~{sky_adv.visibility_probability_pct}%")
    if should_display_contrail_on_alert(altitude_m, con):
        parts.append(f"Contrail {escape(con.formation)}")
    return "☀️ " + " · ".join(parts) if parts else None


def _inline_advisory_lines(environment, camera) -> list[str]:
    """Build non-blocking inline advisory notes rendered directly under the plane info line."""
    notes: list[str] = []
    if environment:
        sky_adv = environment.get("sky_advisory")
        if sky_adv and getattr(sky_adv, "inline_notes", None):
            for note in sky_adv.inline_notes:
                if note and note not in notes:
                    notes.append(escape(note))
        else:
            low_h = environment.get("low_horizon_note")
            if low_h:
                notes.append(escape(str(low_h)))
    if camera and getattr(camera, "low_light_advisory", ""):
        escaped_ll = escape(camera.low_light_advisory)
        if escaped_ll not in notes:
            notes.append(escaped_ll)
    return notes


def _approach_text(
    ac,
    pred,
    stage,
    notification_id="",
    camera=None,
    environment=None,
    previous_cpa_km=None,
    observed_closest_km=None,
    prediction_changed=False,
) -> str:
    """Build a compact glanceable Telegram alert with inline weather/visibility/low-light notes."""
    title = {
        "prepare": "📡 <b>NEXT SHOT</b>",
        "camera_ready": "📷 <b>CAMERA READY</b>",
        "photo_now": "🔥 <b>PHOTO NOW</b>",
        "passed": "✅ <b>AIRCRAFT PASSED</b>",
        "cancelled": "↪️ <b>TRAJECTORY CHANGED</b>",
    }.get(stage, "✈️ <b>SPOTTING</b>")

    lines = [title, _identity(ac)]

    if stage == "cancelled":
        cpa = f"{pred.projected_closest_km:.1f} km"
        if previous_cpa_km is not None:
            lines.append(f"Alert cancelled · CPA <b>{cpa}</b> (was {float(previous_cpa_km):.1f} km)")
        else:
            lines.append(f"Alert cancelled · CPA <b>{cpa}</b>")
        return "\n".join(lines)

    if stage == "passed":
        closest = observed_closest_km if observed_closest_km is not None else pred.projected_closest_km
        passed_parts = [f"Closest <b>{float(closest):.1f} km</b>"]
        if ac.altitude is not None:
            passed_parts.append(f"{int(round(ac.altitude * 3.28084)):,} ft")
        lines.append(" · ".join(passed_parts))
        return "\n".join(lines)

    countdown = camera.best_window_start_s if camera and camera.best_window_start_s is not None else pred.time_to_cpa_s
    lines.append(
        f"⏱ <b>{_clock(countdown)}</b> · CPA <b>{pred.projected_closest_km:.1f} km</b> · {pred.current_distance_km:.1f} km now"
    )
    lines.append(_flight_status_line(ac, pred))

    # Strict UI Rule: weather, cloud visibility %, low-horizon & low-light advisories
    # appear as inline notes directly underneath the plane info—never hidden in a tab
    # and never blocking an alert.
    for adv_line in _inline_advisory_lines(environment, camera):
        lines.append(adv_line)

    camera_text = _camera_line(camera)
    if camera_text:
        lines.append(camera_text)

    conditions_text = _conditions_line(environment, altitude_m=getattr(ac, "altitude", None))
    if conditions_text:
        lines.append(conditions_text)

    if environment and environment.get("route_oracle_hint"):
        lines.append(f"🗺 {escape(str(environment['route_oracle_hint']))}")

    if prediction_changed:
        lines.append("🔄 Trajectory updated")

    if environment:
        solar_crossing = environment.get("sun_crossing")
        moon_crossing = environment.get("moon_crossing")
        if solar_crossing and solar_crossing.candidate:
            seconds = int(solar_crossing.time_to_min_s or 0)
            lines.append(f"☀️ Solar crossing candidate in ~{seconds}s")
            if solar_crossing.safety_warning:
                lines.append(f"⚠️ {escape(solar_crossing.safety_warning)}")
        if moon_crossing and moon_crossing.candidate:
            seconds = int(moon_crossing.time_to_min_s or 0)
            lines.append(f"🌙 Moon crossing candidate in ~{seconds}s")

    return "\n".join(lines)


def _basic_alert_text(
    aircraft: NormalizedAircraft,
    distance_km: float,
    eta_seconds: float | None,
    notification_id: str = "",
) -> str:
    title = "🚀 <b>EARLY WARNING</b>" if eta_seconds is not None and eta_seconds > 0 else "✈️ <b>AIRCRAFT ALERT</b>"
    lines = [title, _identity(aircraft)]
    details = [f"{distance_km:.1f} km away"]
    if eta_seconds is not None and eta_seconds > 0:
        details.insert(0, f"~{_clock(eta_seconds)}")
    if aircraft.altitude is not None:
        details.append(f"{int(round(aircraft.altitude * 3.28084)):,} ft")
    if aircraft.ground_speed is not None:
        details.append(f"{int(round(aircraft.ground_speed))} kt")
    lines.append(" · ".join(details))
    return "\n".join(lines)


async def _observer_coordinates(user_id: int) -> tuple[float, float] | None:
    now = time.monotonic()
    cached = _location_cache.get(int(user_id))
    if cached and cached[0] > now:
        _location_cache.move_to_end(int(user_id))
        return cached[1], cached[2]
    if cached:
        _location_cache.pop(int(user_id), None)

    doc = await locations_col().find_one({"user_id": user_id}, {"latitude": 1, "longitude": 1})
    if not doc or doc.get("latitude") is None or doc.get("longitude") is None:
        return None
    value = (now + _LOCATION_CACHE_TTL_S, float(doc["latitude"]), float(doc["longitude"]))
    _location_cache[int(user_id)] = value
    _location_cache.move_to_end(int(user_id))
    while len(_location_cache) > _LOCATION_CACHE_MAX:
        _location_cache.popitem(last=False)
    return value[1], value[2]


async def _record_photo_snapshot(
    user_id: int,
    aircraft: NormalizedAircraft,
    distance_km: float,
    notification_id: str,
    eta_seconds: float | None,
    *,
    cpa_km: float | None = None,
    stage: str = "",
    environment: dict | None = None,
) -> None:
    if not notification_id:
        return
    from app.bot.flight_links import adsb_fi_url

    now = datetime.now(timezone.utc)
    observer = await _observer_coordinates(user_id)
    sky_adv = environment.get("sky_advisory") if environment else None
    providers = list(getattr(aircraft, "reporting_providers", None) or [])
    if not providers and getattr(aircraft, "source_provider", None):
        providers = [str(aircraft.source_provider)]
    values = {
        "user_id": user_id,
        "aircraft_icao24": aircraft.icao24 or "",
        "aircraft_type": aircraft.aircraft_type or aircraft.display_type or "",
        "callsign": aircraft.callsign or "",
        "distance_km": float(distance_km),
        "cpa_km": float(cpa_km) if cpa_km is not None else float(distance_km),
        "stage": stage,
        "altitude_m": aircraft.altitude,
        "speed_ms": aircraft.velocity,
        "ground_speed_kt": getattr(aircraft, "ground_speed", None),
        "heading_deg": aircraft.heading,
        "vertical_rate_mps": getattr(aircraft, "vertical_rate_mps", None),
        "position_age_s": getattr(aircraft, "position_age_s", None),
        "reporting_providers": providers,
        "tracker_url": adsb_fi_url(callsign=aircraft.callsign, icao24=aircraft.icao24),
        "sky_condition": getattr(sky_adv, "condition_label", None) if sky_adv else None,
        "visibility_probability_pct": getattr(sky_adv, "visibility_probability_pct", None) if sky_adv else None,
        "latitude": aircraft.latitude,
        "longitude": aircraft.longitude,
        "eta_seconds": eta_seconds,
        "captured_at": now,
        "expires_at": now + timedelta(days=7),
    }
    if observer:
        values["observer_latitude"] = observer[0]
        values["observer_longitude"] = observer[1]
    await get_db()["photo_alert_snapshots"].update_one(
        {"_id": notification_id, "user_id": user_id},
        {"$set": values},
        upsert=True,
    )


def _notification_payload(
    *,
    user_id: int,
    aircraft: NormalizedAircraft,
    prediction,
    stage: str,
    notification_id: str,
    input_message_id: int | None,
    output_message_id: int | None,
    delivered: bool,
    delivery_detail: str,
    observed_closest_km: float | None,
) -> dict:
    return {
        "notification_id": notification_id,
        "user_id": user_id,
        "aircraft_icao24": aircraft.icao24,
        "aircraft_type": aircraft.aircraft_type,
        "callsign": str(getattr(aircraft, "callsign", "") or "").strip().upper(),
        "distance_km": prediction.current_distance_km,
        "projected_closest_km": prediction.projected_closest_km,
        "observed_closest_km": observed_closest_km,
        "trajectory_state": prediction.state,
        "prediction_confidence": prediction.confidence,
        "stage": stage,
        "input_message_id": input_message_id,
        "output_message_id": output_message_id,
        "delivered": delivered,
        "delivery_detail": delivery_detail,
    }


async def send_or_update_approach(
    user_id: int,
    aircraft,
    prediction,
    stage: str,
    notification_id: str,
    message_id: int | None = None,
    *,
    camera=None,
    environment=None,
    previous_cpa_km=None,
    observed_closest_km=None,
    prediction_changed=False,
) -> int | None:
    """One try to send an alert, or to update the one with `message_id`. `last_attempt` tells the rest."""
    note_delivery()
    if int(user_id) < 0:
        # Web accounts have negative numbers here. In Telegram those are group chats, so without a
        # web profile behind the number there is nobody to write to.
        from app.v7.live_bridge import dispatch_v7_approach_notification, is_v7_synthetic_user

        if not is_v7_synthetic_user(int(user_id)):
            note_delivery(suppressed="not_watched", again=False)
            return None
        return await dispatch_v7_approach_notification(
            int(user_id),
            aircraft,
            prediction,
            stage,
            notification_id,
            message_id,
        )

    text = _approach_text(
        aircraft,
        prediction,
        stage,
        notification_id,
        camera,
        environment,
        previous_cpa_km,
        observed_closest_km,
        prediction_changed,
    )
    markup = (
        notification_actions_keyboard(
            notification_id,
            getattr(aircraft, "icao24", None),
            getattr(aircraft, "callsign", None),
        )
        if notification_id
        else None
    )
    stay_away_s = 1.0 if _telegram_reach.must_wait() else await _telegram_turn(update=message_id is not None)
    if stay_away_s:
        note_delivery(again=True, busy=True, retry_after_s=stay_away_s)
        return None

    result_message_id: int | None = None
    async with _send_semaphore:
        try:
            with _telegram_reach.attempt(is_answer=_telegram_answered):
                result_message_id, delivery_detail = await _send_or_edit(user_id, message_id, text, markup)
            note_delivery(again=False, reason=delivery_detail, rest_s=_TELEGRAM_CHAT_REST_S)
        except Unreachable:
            note_delivery(again=True, busy=True)
            return None
        except Exception as exc:
            trouble = telegram_trouble(exc)
            delivery_detail = "forbidden" if trouble.unreachable else f"telegram_error:{type(exc).__name__}"
            # A flood warning is meant for the whole chat, not only for this message.
            note_delivery(
                again=trouble.again, busy=trouble.again and _telegram_reach.down, reason=delivery_detail,
                retry_after_s=trouble.retry_after_s,
                rest_s=max(_TELEGRAM_CHAT_REST_S, trouble.retry_after_s),
            )
            logger.warning(
                "approach_message_failed user=%s stage=%s again=%s error=%s cause=%r",
                user_id, stage, trouble.again, type(exc).__name__, exc.__cause__,
                exc_info=not isinstance(exc, TelegramError),
            )
            if trouble.unreachable:
                await _stop_watching_for(user_id)

    delivered = result_message_id is not None
    if notification_id:
        async def _photo_snapshot() -> None:
            await _record_photo_snapshot(
                user_id,
                aircraft,
                prediction.current_distance_km,
                notification_id,
                prediction.time_to_cpa_s,
                cpa_km=prediction.projected_closest_km,
                stage=stage,
                environment=environment,
            )

        enqueue_notification_event(
            _notification_payload(
                user_id=user_id,
                aircraft=aircraft,
                prediction=prediction,
                stage=stage,
                notification_id=notification_id,
                input_message_id=message_id,
                output_message_id=result_message_id,
                delivered=delivered,
                delivery_detail=delivery_detail,
                observed_closest_km=observed_closest_km,
            ),
            auxiliary=_photo_snapshot if delivered else None,
        )

    return result_message_id


async def _send_or_edit(user_id: int, message_id: int | None, text: str, markup) -> tuple[int | None, str]:
    """The message id now on the phone, and what was done. None when the person deleted the message."""
    bot = _get_bot()
    content = {"text": text, "parse_mode": ParseMode.HTML, "disable_web_page_preview": True, "reply_markup": markup}
    if not message_id:
        return int((await bot.send_message(chat_id=user_id, **content)).message_id), "sent"
    try:
        await bot.edit_message_text(chat_id=user_id, message_id=int(message_id), **content)
        return int(message_id), "edited"
    except BadRequest as exc:
        problem = str(exc).lower()
        if "message is not modified" in problem:
            return int(message_id), "not_modified"
        if "message to edit not found" in problem:
            return None, "deleted_by_user"
        logger.info("live_edit_failed user=%s message=%s error=%s", user_id, message_id, exc)
    # A message created while the old satellite-map feature was enabled is media-only and cannot be converted
    # back to text. Replace it once, then remove the old map message. This is still an update to the same
    # logical alert, never a new alert.
    sent = await bot.send_message(chat_id=user_id, **content)
    try:
        await bot.delete_message(chat_id=user_id, message_id=int(message_id))
    except Exception:
        pass
    return int(sent.message_id), "replaced_after_edit_failure"


async def _stop_watching_for(user_id: int) -> None:
    """The person blocked the bot. They are watched again when they start it the next time."""
    from app.storage_runtime_v48 import storage_runtime

    try:
        async with asyncio.timeout(5.0):
            await users_col().update_one({"user_id": user_id}, {"$set": {"setup_complete": False}})
    except Exception:
        logger.warning("blocked_user_not_saved user=%s", user_id, exc_info=True)
    storage_runtime.invalidate_user_config(user_id)


async def send_aircraft_notification(
    user_id: int,
    aircraft: NormalizedAircraft,
    distance_km: float,
    notification_id: str = "",
    eta_seconds: float | None = None,
) -> bool:
    if int(user_id) < 0:
        from app.v7.live_bridge import dispatch_v7_basic_notification, is_v7_synthetic_user

        if is_v7_synthetic_user(int(user_id)):
            return await dispatch_v7_basic_notification(
                int(user_id),
                aircraft,
                distance_km,
                notification_id,
                eta_seconds,
            )
        return False

    msg = _basic_alert_text(aircraft, distance_km, eta_seconds, notification_id)
    sent = await _send_message(
        user_id,
        msg,
        notification_actions_keyboard(notification_id, aircraft.icao24, aircraft.callsign) if notification_id else None,
    )
    if sent and notification_id:
        async def _photo_snapshot() -> None:
            await _record_photo_snapshot(user_id, aircraft, distance_km, notification_id, eta_seconds)

        enqueue_auxiliary(_photo_snapshot, label="basic_photo_snapshot")
    return sent


async def _send_message(
    user_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> bool:
    async with _send_semaphore:
        try:
            await _get_bot().send_message(
                chat_id=user_id,
                text=text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=reply_markup,
            )
            await asyncio.sleep(_MIN_SEND_INTERVAL)
            return True
        except Forbidden:
            await users_col().update_one({"user_id": user_id}, {"$set": {"setup_complete": False}})
            return False
        except Exception:
            logger.exception("notification_failed user=%s", user_id)
            return False


async def send_admin_alert(text: str) -> None:
    if not settings.admin_telegram_id:
        return
    try:
        await _get_bot().send_message(
            chat_id=settings.admin_telegram_id,
            text=f"🔔 <b>Admin Alert</b>\n\n{escape(text, quote=True)}",
            parse_mode=ParseMode.HTML,
        )
    except Exception:
        logger.exception("Failed to send admin alert")
