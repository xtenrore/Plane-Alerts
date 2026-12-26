"""Native Telegram Next 60 forecast.

Live entries come from the approach states of the alerts, everything else from the forecast in
``app.intelligence.next60_engine_v61``. When that fails, the flights that usually pass at this time stand in.
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import Application, ApplicationHandlerStop, CallbackQueryHandler, CommandHandler, ContextTypes

from app.bot.flight_links import adsb_fi_url
from app.database import get_db, users_col
from app.prediction_lab_files_v55 import append_evidence
from app.worker.optional_work import OptionalCache

logger = logging.getLogger(__name__)

MAX_ROWS = 30
LIVE_STATE_MAX_AGE_S = 75
MORE_PREFIX = "n60_more:"
_next60_evidence = OptionalCache(max_entries=2048, max_pending=32, concurrency=1, timeout=3.0)


def _aware(value: Any) -> datetime | None:
    if not isinstance(value, datetime): return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _minutes_from(now: datetime, value: datetime | None) -> int | None:
    if value is None: return None
    return max(0, int(round((value - now).total_seconds() / 60.0)))


def _bucket(horizon_minutes: float) -> str:
    if horizon_minutes <= 15: return "0–15 min"
    if horizon_minutes <= 30: return "15–30 min"
    return "30–60 min"


def _identity(doc: dict[str, Any]) -> str:
    return str(doc.get("callsign") or doc.get("aircraft_icao24") or "").strip().upper()


def _callback_token(doc: dict[str, Any]) -> str:
    return re.sub(r"[^A-Z0-9]", "", _identity(doc))[:24]


def _icao24(doc: dict[str, Any]) -> str:
    raw = str(doc.get("aircraft_icao24") or "").strip().lower()
    return raw if re.fullmatch(r"[0-9a-f]{6}", raw) else ""


def _tracker_url(doc: dict[str, Any]) -> str | None:
    icao = _icao24(doc)
    if icao:
        return adsb_fi_url(callsign=str(doc.get("callsign") or ""), icao24=icao)
    if str(doc.get("source") or "") in {"live", "departure", "arrival", "route_oracle"}:
        return adsb_fi_url(callsign=str(doc.get("callsign") or ""), icao24="")
    return None


def _aircraft_label(doc: dict[str, Any]) -> str:
    return str(doc.get("aircraft_type") or "").strip().upper()


def _distance_text(doc: dict[str, Any]) -> str:
    try: return f"{float(doc.get('predicted_closest_km')):.1f} km"
    except (TypeError, ValueError): return "? km"


def _eta_text(now: datetime, doc: dict[str, Any]) -> str:
    cpa = _minutes_from(now, _aware(doc.get("predicted_cpa_at")))
    if cpa is not None: return f"{cpa}m"
    start = _minutes_from(now, _aware(doc.get("window_start"))); end = _minutes_from(now, _aware(doc.get("window_end")))
    if start is not None and end is not None: return f"{start}–{end}m"
    return "?m"


def _compact_row(now: datetime, doc: dict[str, Any]) -> str:
    type_label = html.escape(_aircraft_label(doc)); callsign = html.escape(_identity(doc) or "Unknown")
    if type_label: return f"✈️ <b>{type_label}</b> · {callsign} · {_eta_text(now, doc)} · {_distance_text(doc)}"
    return f"✈️ <b>{callsign}</b> · {_eta_text(now, doc)} · {_distance_text(doc)}"


def _detail_text(now: datetime, doc: dict[str, Any]) -> str:
    callsign = html.escape(_identity(doc) or "Unknown"); aircraft_type = html.escape(str(doc.get("aircraft_type") or "Unknown").upper())
    confidence = html.escape(str(doc.get("confidence") or "Low")); icao = html.escape(_icao24(doc).upper() or "Not available")
    source = str(doc.get("source") or "history")
    if source == "live":
        source_text = "Live deterministic trajectory"; stage_text = html.escape(str(doc.get("stage") or "live").replace("_", " "))
    elif source == "departure":
        source_text = html.escape(str(doc.get("source_detail") or "Nearby airport departure + route corridor")); stage_text = "departing / climbing"
    elif source == "arrival":
        source_text = html.escape(str(doc.get("source_detail") or "Inbound regional arrival corridor")); stage_text = "inbound arrival"
    elif source == "seasonal_pattern":
        source_text = html.escape(str(doc.get("source_detail") or "Learned seasonal & runway corridor pattern")); stage_text = "learned schedule forecast"
    elif doc.get("source_detail"):
        source_text = html.escape(str(doc["source_detail"])); stage_text = html.escape(str(doc.get("stage") or "forecast only"))
    else:
        history_days = int(doc.get("historical_days") or 0); source_text = f"Prediction Lab history shadow · {history_days} day{'s' if history_days != 1 else ''}"; stage_text = "forecast only"
    return (f"✈️ <b>{callsign}</b>\nAircraft: <b>{aircraft_type}</b>\nETA to closest approach: <b>{_eta_text(now, doc)}</b>\nProjected closest: <b>{_distance_text(doc)}</b>\nConfidence: <b>{confidence}</b>\nState: {stage_text}\nSource: {source_text}\nICAO24: <code>{icao}</code>")


_PASSED_STAGES = frozenset({"passed", "completed", "cancelled", "canceled", "departed", "receding_passed"})
_AUTO_PRUNE_TASKS: dict[tuple[int, int], asyncio.Task[Any]] = {}
_MAX_AUTO_PRUNE_TASKS = 256


def _is_passed_doc(now: datetime, doc: dict[str, Any]) -> bool:
    stage = str(doc.get("stage") or "").strip().lower()
    if stage in _PASSED_STAGES:
        return True
    miss_state = str(doc.get("candidate_state") or "").strip().lower()
    if miss_state in {"will not approach", "moving away", "turning away", "passed"}:
        return True
    cpa = _aware(doc.get("predicted_cpa_at"))
    if cpa is None:
        return True
    return (cpa - now).total_seconds() <= 0.0


def render_next60_native(now: datetime, docs: list[dict[str, Any]]) -> tuple[str, InlineKeyboardMarkup | None]:
    buckets: dict[str, list[dict[str, Any]]] = {"0–15 min": [], "15–30 min": [], "30–60 min": []}; visible: list[dict[str, Any]] = []
    for doc in docs:
        if _is_passed_doc(now, doc): continue
        cpa = _aware(doc.get("predicted_cpa_at"))
        if cpa is None: continue
        horizon = (cpa - now).total_seconds() / 60.0
        if horizon <= 0 or horizon > 60: continue
        buckets[_bucket(horizon)].append(doc); visible.append(doc)
    lines = ["✈️ <b>Next 60 Minutes</b>", "<i>Type · flight · ETA · closest pass</i>"]
    if not visible:
        lines.append("\nNo next-hour candidates right now. Live candidates remain visible through short provider gaps; history shadows appear when recent routes support them.")
        return "\n".join(lines), None
    for label in ("0–15 min", "15–30 min", "30–60 min"):
        rows = buckets[label]
        if not rows: continue
        rows.sort(key=lambda d: _aware(d.get("predicted_cpa_at")) or now); lines.append(f"\n<b>{label}</b>"); lines.extend(_compact_row(now, row) for row in rows)
    keyboard_rows: list[list[InlineKeyboardButton]] = []
    for doc in visible:
        token = _callback_token(doc)
        if not token: continue
        callsign = (_identity(doc) or "Plane")[:12]; row: list[InlineKeyboardButton] = []; tracker_url = _tracker_url(doc)
        if tracker_url: row.append(InlineKeyboardButton(f"adsb.fi · {callsign}", url=tracker_url))
        row.append(InlineKeyboardButton(f"More Info · {callsign}", callback_data=f"{MORE_PREFIX}{token}")); keyboard_rows.append(row)
    lines.append("\n<i>Live CPA is authoritative. 30–60 min history entries remain shadow forecasts.</i>")
    return "\n".join(lines), InlineKeyboardMarkup(keyboard_rows) if keyboard_rows else None


def render_next60(now: datetime, docs: list[dict[str, Any]]) -> str:
    buckets: dict[str, list[dict[str, Any]]] = {"0–15 min": [], "15–30 min": [], "30–60 min": []}
    for doc in docs:
        if _is_passed_doc(now, doc): continue
        cpa = _aware(doc.get("predicted_cpa_at"))
        if cpa is None: continue
        horizon = (cpa - now).total_seconds() / 60.0
        if 0 < horizon <= 60: buckets[_bucket(horizon)].append(doc)
    lines = ["✈️ <b>Plane Alerts · Next 60 Minutes</b>"]
    for label in ("0–15 min", "15–30 min", "30–60 min"):
        lines.append(f"\n<b>{label}</b>"); rows = sorted(buckets[label], key=lambda d: _aware(d.get("predicted_cpa_at")) or now)
        if not rows: lines.append("No current candidates."); continue
        for doc in rows:
            callsign = html.escape(_identity(doc) or "Unknown"); confidence = html.escape(str(doc.get("confidence") or "Low"))
            if doc.get("source") == "live": evidence = f"live trajectory · {html.escape(str(doc.get('stage') or 'live'))}"
            else:
                days = int(doc.get("historical_days") or 0); evidence = f"history shadow · {days} day{'s' if days != 1 else ''}"
            lines.append(f"• <b>{callsign}</b> · {_eta_text(now, doc)} · {_distance_text(doc)}\n  confidence {confidence} · {evidence}")
    lines.append("\n<i>Live trajectory/CPA is preferred when available. 30–60 min history entries are shadow estimates, not guaranteed alerts.</i>")
    return "\n".join(lines)


def _record_next60_evidence(user_id: int, doc: dict[str, Any], now: datetime) -> None:
    callsign = _identity(doc)
    if not callsign: return
    key = ("next60", int(user_id), callsign, now.date().isoformat())
    _next60_evidence.get(key, lambda: append_evidence({
        "kind": "next60_expectation", "captured_at": now, "user_id": int(user_id), "callsign": callsign,
        "aircraft_type": doc.get("aircraft_type"), "predicted_cpa_at": doc.get("predicted_cpa_at"), "window_start": doc.get("window_start"),
        "window_end": doc.get("window_end"), "prediction_horizon_s": doc.get("prediction_horizon_s"), "predicted_closest_km": doc.get("predicted_closest_km"),
        "historical_days": doc.get("historical_days"), "historical_time_spread_s": doc.get("historical_time_spread_s"), "confidence": doc.get("confidence"),
        "coverage_mode": "historical_flight_number_timing_shadow", "coverage_missing": False, "coverage_resolution": "observed_at_prediction_time",
        "outcome_resolution": "inconclusive_until_observed", "missing_coverage_policy": "inconclusive", "shadow_only": True,
        "status": "awaiting_observed_reality", "note": "30–60 minute entries are shadow-only; missing later ADS-B coverage remains inconclusive.",
    }), ttl=300)


async def _history_docs(user_id: int, now: datetime) -> list[dict[str, Any]]:
    """Flights that usually pass at this time, from the recorded routes alone."""
    from app.intelligence.next60_engine_v61 import usual_flights_at

    loc = await get_db()["locations"].find_one({"user_id": int(user_id)}, {"latitude": 1, "longitude": 1, "radius_km": 1, "_id": 0})
    if not loc or loc.get("latitude") is None or loc.get("longitude") is None: return []
    docs = await usual_flights_at(float(loc["latitude"]), float(loc["longitude"]), float(loc.get("radius_km") or 15.0), now)
    for doc in docs: _record_next60_evidence(user_id, doc, now)
    return docs


def _live_state_doc(state: dict[str, Any], now: datetime, type_cache: dict[str, str] | None = None) -> dict[str, Any] | None:
    """Convert a recent qualifying approach state into a Next60 row.

    The live monitor may intentionally hold an alert for cancellation confirmation
    or during a brief provider gap. Keep the last deterministic ETA visible for a
    bounded 75 seconds, but immediately hide a state when current fresh evidence
    explicitly says it will not approach.
    """
    miss_state = str(state.get("candidate_state") or "")
    if miss_state in {"Will not approach", "Moving away", "Turning away", "Passed"}:
        return None
    stage_lower = str(state.get("stage") or "").strip().lower()
    if stage_lower in _PASSED_STAGES:
        return None
    try:
        eta_s = float(state.get("time_to_cpa_s"))
    except (TypeError, ValueError):
        return None
    captured = _aware(state.get("prediction_at"))
    if captured is None:
        return None
    age_s = (now - captured).total_seconds()
    if age_s < 0 or age_s > LIVE_STATE_MAX_AGE_S:
        return None
    cpa_at = captured + timedelta(seconds=eta_s)
    horizon_s = (cpa_at - now).total_seconds()
    if horizon_s <= 0 or horizon_s > 3600:
        return None
    cache = type_cache or {}
    icao = str(state.get("aircraft_icao24") or "").lower().strip()
    callsign = str(state.get("route_callsign") or icao or "Unknown").upper()
    aircraft_type = str(state.get("aircraft_type") or cache.get(icao) or "").upper().strip()
    return {
        "callsign": callsign,
        "aircraft_icao24": icao,
        "aircraft_type": aircraft_type,
        "predicted_cpa_at": cpa_at,
        "prediction_horizon_s": horizon_s,
        "predicted_closest_km": state.get("projected_closest_km"),
        "confidence": state.get("confidence") or "Low",
        "stage": state.get("stage") or "live",
        "source": "live",
    }


def _type_reported_by(icao24: str) -> str:
    """The type a flight-data source gave for this aircraft."""
    try:
        from app.worker.monitor import get_provider_manager
        return get_provider_manager()._type_cache.get(icao24, ("", ""))[0]
    except Exception: return ""


async def _live_docs(user_id: int, now: datetime) -> list[dict[str, Any]]:
    cursor = get_db()["approach_states"].find(
        {
            "user_id": user_id,
            "active": True,
            "time_to_cpa_s": {"$gte": 0, "$lte": 3600},
            "prediction_at": {"$gte": now - timedelta(seconds=LIVE_STATE_MAX_AGE_S)},
        },
        {
            "_id": 0,
            "aircraft_icao24": 1,
            "route_callsign": 1,
            "aircraft_type": 1,
            "projected_closest_km": 1,
            "time_to_cpa_s": 1,
            "prediction_at": 1,
            "confidence": 1,
            "stage": 1,
            "candidate_state": 1,
            "route_expected_turn_pending": 1,
        },
    ).limit(MAX_ROWS)
    docs: list[dict[str, Any]] = []
    async for state in cursor:
        if state.get("route_expected_turn_pending") is True:
            continue  # the alerts hold this one back, because its route turns off before
        icao24 = str(state.get("aircraft_icao24") or "").lower().strip()
        doc = _live_state_doc(state, now, {} if state.get("aircraft_type") else {icao24: _type_reported_by(icao24)})
        if doc is not None:
            docs.append(doc)
    return docs


_NOT_COMING_STATES = ("Passed", "Moving away", "Turning away", "Will not approach")


async def flights_not_coming(user_id: int, now: datetime) -> set[str]:
    """Flights the live monitor is watching right now and says will not pass.

    A usual-time row must not contradict what the aircraft is actually doing, so callers remove
    these flights from everything except live rows.
    """
    cursor = get_db()["approach_states"].find(
        {
            "user_id": user_id,
            "candidate_state": {"$in": list(_NOT_COMING_STATES)},
            "prediction_at": {"$gte": now - timedelta(seconds=LIVE_STATE_MAX_AGE_S)},
        },
        {"_id": 0, "aircraft_icao24": 1, "route_callsign": 1},
    ).limit(500)
    out: set[str] = set()
    async for state in cursor:
        for value in (state.get("aircraft_icao24"), state.get("route_callsign")):
            if value:
                out.add(str(value).strip().upper())
    return out


def without_flights_not_coming(docs: list[dict[str, Any]], not_coming: set[str]) -> list[dict[str, Any]]:
    return [
        doc
        for doc in docs
        if not ({str(doc.get("callsign") or "").strip().upper(), str(doc.get("aircraft_icao24") or "").strip().upper()} & not_coming)
    ]


def one_row_for_each_aircraft(forecast: list[dict[str, Any]], live: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Forecast and live rows together. What the alerts follow counts more than a forecast for the same aircraft.

    One of the two may not know the callsign, so the number of the aircraft is compared as well.
    """
    rows: dict[str, dict[str, Any]] = {}
    in_the_air = {_icao24(doc) for doc in live} - {""}
    for n, doc in enumerate([*(doc for doc in forecast if _icao24(doc) not in in_the_air), *live]):
        rows[_identity(doc) or f"#{n}"] = doc
    return list(rows.values())


async def _engine_v61_docs(user_id: int, now: datetime) -> list[dict[str, Any]]:
    from app.intelligence import next60_engine_v61

    return await next60_engine_v61.build_next60_engine_docs(user_id, now)


async def build_next60_docs(user_id: int, now: datetime) -> list[dict[str, Any]]:
    """What is expected at the user's place. Raises ``NotNow`` rather than calling it a quiet sky when nothing could be worked out."""
    from app.intelligence.next60_desk import NotNow

    forecast, live, not_coming = await asyncio.gather(
        _engine_v61_docs(user_id, now), _live_docs(user_id, now), flights_not_coming(user_id, now), return_exceptions=True
    )
    live = live if isinstance(live, list) else []
    if isinstance(forecast, BaseException):
        failure = forecast
        if not isinstance(failure, NotNow): logger.warning("next60_engine_failed", exc_info=failure)
        try:
            forecast = await _history_docs(user_id, now)
        except Exception:
            logger.warning("next60_history_failed", exc_info=True)
            forecast = []
        if not forecast and not live:
            raise failure if isinstance(failure, NotNow) else NotNow("The forecast could not be worked out.", 30.0)
    else:
        for doc in forecast: _record_next60_evidence(user_id, doc, now)
    forecast = without_flights_not_coming(forecast, not_coming if isinstance(not_coming, set) else set())
    docs = [doc for doc in one_row_for_each_aircraft(forecast, live) if not _is_passed_doc(now, doc)]
    docs.sort(key=lambda d: _aware(d.get("predicted_cpa_at")) or now)
    return docs[:MAX_ROWS]


def _schedule_next60_auto_prune(sent_message: Any, user_id: int, initial_docs: list[dict[str, Any]]) -> None:
    """Automatically edit a Telegram /next60 message to drop flights once they pass."""
    if sent_message is None or not hasattr(sent_message, "edit_text"):
        return
    chat_id = getattr(sent_message, "chat_id", None)
    msg_id = getattr(sent_message, "message_id", None)
    if chat_id is None or msg_id is None:
        return
    key = (int(chat_id), int(msg_id))
    prev = _AUTO_PRUNE_TASKS.pop(key, None)
    if prev is not None and not prev.done():
        prev.cancel()
    if len(_AUTO_PRUNE_TASKS) >= _MAX_AUTO_PRUNE_TASKS:
        oldest_key = next(iter(_AUTO_PRUNE_TASKS))
        old_task = _AUTO_PRUNE_TASKS.pop(oldest_key, None)
        if old_task is not None and not old_task.done():
            old_task.cancel()

    async def _worker() -> None:
        active_docs = [d for d in initial_docs if not _is_passed_doc(datetime.now(timezone.utc), d)]
        deadline = datetime.now(timezone.utc) + timedelta(minutes=30)
        try:
            while active_docs and datetime.now(timezone.utc) < deadline:
                now_dt = datetime.now(timezone.utc)
                next_cpas = [
                    (_aware(d.get("predicted_cpa_at")) - now_dt).total_seconds()
                    for d in active_docs
                    if _aware(d.get("predicted_cpa_at")) is not None
                ]
                if not next_cpas:
                    break
                wait_s = max(5.0, min(120.0, min(next_cpas) + 3.0))
                await asyncio.sleep(wait_s)
                now_dt = datetime.now(timezone.utc)
                remaining = [d for d in active_docs if not _is_passed_doc(now_dt, d)]
                if len(remaining) != len(active_docs):
                    active_docs = remaining
                    try:
                        fresh = await build_next60_docs(user_id, now_dt)
                        active_docs = [d for d in fresh if not _is_passed_doc(now_dt, d)]
                    except Exception:
                        logger.info("next60_message_not_refreshed", exc_info=True)  # the rows that have passed go away all the same
                    text, keyboard = render_next60_native(now_dt, active_docs)
                    try:
                        await sent_message.edit_text(
                            text,
                            parse_mode=ParseMode.HTML,
                            reply_markup=keyboard,
                            disable_web_page_preview=True,
                        )
                    except Exception:
                        break
        except asyncio.CancelledError:
            return
        finally:
            _AUTO_PRUNE_TASKS.pop(key, None)

    try:
        _AUTO_PRUNE_TASKS[key] = asyncio.create_task(_worker())
    except RuntimeError:
        pass


async def cmd_next60(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    del context; user = update.effective_user; message = update.message
    if user is None or message is None: return
    user_doc = await users_col().find_one({"user_id": user.id}, {"setup_complete": 1})
    if not user_doc or not user_doc.get("setup_complete"):
        await message.reply_text("Finish /start setup first so Plane Alerts knows which location to forecast for."); return
    now = datetime.now(timezone.utc)
    try: docs = await build_next60_docs(user.id, now)
    except HTTPException as exc:
        await message.reply_text(f"{exc.detail['message']} Send /next60 again then."); return
    text, keyboard = render_next60_native(now, docs)
    sent = await message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=keyboard, disable_web_page_preview=True)
    if docs:
        _schedule_next60_auto_prune(sent, user.id, docs)


async def cb_next60_more(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    del context; query = update.callback_query; user = update.effective_user
    if query is None or user is None or not query.data: raise ApplicationHandlerStop
    token = query.data[len(MORE_PREFIX):]; now = datetime.now(timezone.utc)
    try: docs = await build_next60_docs(user.id, now)
    except HTTPException as exc:
        await query.answer(exc.detail["message"], show_alert=True); raise ApplicationHandlerStop from None
    selected = next((doc for doc in docs if _callback_token(doc) == token), None)
    if selected is None:
        await query.answer("Forecast changed. Run /next60 again.", show_alert=True); raise ApplicationHandlerStop
    await query.answer()
    if query.message is not None:
        tracker_url = _tracker_url(selected); detail_keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("Open in adsb.fi", url=tracker_url)]]) if tracker_url else None
        await query.message.reply_text(_detail_text(now, selected), parse_mode=ParseMode.HTML, reply_markup=detail_keyboard, disable_web_page_preview=True)
    raise ApplicationHandlerStop


def register_next60_handlers(app: Application) -> None:
    app.add_handler(CallbackQueryHandler(cb_next60_more, pattern=rf"^{MORE_PREFIX}"), group=-1)
    # A forecast can take seconds. block=False: meanwhile the bot goes on answering everybody else.
    app.add_handler(CommandHandler(["next60", "forecast"], cmd_next60, block=False))
