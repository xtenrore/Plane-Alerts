"""Timezone-aware Daily Rarest Planes AI Summary Engine & Scheduler for Plane Alerts v7.0."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from html import escape
import json
import logging
import math
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx

from app.ai_keys import build_gemini_key_pool, build_groq_key_pool
from app.config import settings
from app.storage_pressure import extras_paused
from app.v7.channels.base import FlightAlertPayload
from app.v7.channels.dispatcher import notification_dispatcher
from app.v7.db import OneConnection, V7Database, v7_db
from app.v7.email.manager import EmailManager, email_manager, extras_a_day
from app.v7.email.providers import DEFAULT_SUMMARY_FROM, EmailMessagePayload
from app.v7.frontend_routes import configured_address
from app.v7.rarity import get_user_rarity_config

logger = logging.getLogger(__name__)


def _format_local_time(iso_utc: str, tz: ZoneInfo) -> str:
    try:
        dt = datetime.fromisoformat(str(iso_utc).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(tz).strftime("%H:%M")
    except Exception:
        return "--:--"


def _deterministic_narrative(username: str, local_date: str, planes: list[dict[str, Any]]) -> str:
    if not planes:
        return f"Quiet skies for {username} on {local_date}: no aircraft met your rare-plane threshold over the past 24 hours."
    top = planes[0]
    lead_id = top.get("callsign") or top.get("aircraft_type") or top.get("icao_hex") or "Rare visitor"
    lead_type = top.get("aircraft_type") or "Aircraft"
    lead_time = top.get("local_time") or ""
    lead_reasons = ", ".join((top.get("rarity_reasons") or [])[:2]) or "high rarity score"
    if len(planes) == 1:
        return (
            f"Standout visitor on {local_date}: {lead_id} ({lead_type}) passed at {lead_time} local time "
            f"(rarity {top['rarity_score']}/100 — {lead_reasons})."
        )
    others = ", ".join(
        f"{p.get('callsign') or p.get('aircraft_type')} ({p.get('aircraft_type') or 'aircraft'} @ {p.get('local_time')})"
        for p in planes[1:4]
    )
    extra = f" plus {len(planes) - 4} more" if len(planes) > 4 else ""
    return (
        f"{len(planes)} rare aircraft passed your area over the last 24 hours ({local_date}). "
        f"Top catch: {lead_id} ({lead_type}) at {lead_time} local time (rarity {top['rarity_score']}/100 — {lead_reasons}). "
        f"Also spotted: {others}{extra}."
    )


async def generate_ai_summary_narrative(
    *,
    username: str,
    local_date: str,
    planes: list[dict[str, Any]],
    include_ai: bool = True,
) -> tuple[str, str]:
    """Generate a concise AI spotting recap using available free AI keys with deterministic fallback."""
    fallback = _deterministic_narrative(username, local_date, planes)
    if not include_ai or not planes:
        return fallback, "deterministic"

    compact_lines = [
        f"- {p.get('local_time')} local | {p.get('callsign') or 'N/A'} | type={p.get('aircraft_type') or 'UNK'} "
        f"| op={p.get('operator') or 'N/A'} | cpa={p.get('cpa_km')}km | alt={p.get('min_alt_ft')}ft "
        f"| rarity={p.get('rarity_score')}/100 ({'; '.join(p.get('rarity_reasons') or [])})"
        for p in planes[:8]
    ]
    prompt = (
        f"You are an aviation plane-spotting briefing writer for Plane Alerts. "
        f"Write a crisp, enthusiastic 2-to-3 sentence daily summary for spotter '{username}' ({local_date}) "
        f"highlighting the rarest aircraft that passed overhead, mentioning exact local pass times and why the top catch was special. "
        f"No markdown bullets, no emojis, plain prose only.\n\nSpotted rare aircraft:\n"
        + "\n".join(compact_lines)
    )

    groq_pool, gemini_pool = build_groq_key_pool(), build_gemini_key_pool()
    if not groq_pool.candidates() and not gemini_pool.candidates():
        return fallback, "deterministic"
    async with httpx.AsyncClient(timeout=10.0) as client:
        written = await _ask_ai(client, prompt, groq_pool, gemini_pool)
    return written or (fallback, "deterministic")


async def _ask_ai(client: httpx.AsyncClient, prompt: str, groq_pool: Any, gemini_pool: Any) -> tuple[str, str] | None:
    # Try Groq pool first (very fast OpenAI-compatible endpoint)
    for state in groq_pool.candidates()[:2]:
        groq_pool.record_attempt(state)
        try:
            resp = await client.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {state.key}", "Content-Type": "application/json"},
                json={
                    "model": settings.groq_model or "llama-3.3-70b-versatile",
                    "messages": [{"role": "user", "content": prompt}],
                    "max_tokens": 180,
                    "temperature": 0.4,
                },
            )
            if resp.status_code == 200:
                text = str(resp.json()["choices"][0]["message"]["content"]).strip()
                if len(text) >= 20:
                    groq_pool.mark_success(state)
                    return text[:600], "groq"
            else:
                groq_pool.mark_http_failure(state, resp.status_code, retry_after=resp.headers.get("retry-after"))
        except Exception:
            continue

    # Try Gemini pool next
    for state in gemini_pool.candidates()[:2]:
        gemini_pool.record_attempt(state)
        model = settings.gemini_model_secondary or "gemini-2.0-flash"
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={state.key}"
        try:
            resp = await client.post(url, json={"contents": [{"parts": [{"text": prompt}]}]})
            if resp.status_code == 200:
                data = resp.json()
                text = str(data["candidates"][0]["content"]["parts"][0]["text"]).strip()
                if len(text) >= 20:
                    gemini_pool.mark_success(state)
                    return text[:600], "gemini"
            else:
                gemini_pool.mark_http_failure(state, resp.status_code, retry_after=resp.headers.get("retry-after"))
        except Exception:
            continue
    return None


def render_daily_summary_email(
    *,
    username: str,
    local_date: str,
    tz_name: str,
    narrative: str,
    planes: list[dict[str, Any]],
    public_url: str = "",
    every_days: int = 1,
) -> tuple[str, str, str]:
    """Return (subject, plain_text, gmail_safe_html) for a Daily Rarest Planes digest."""
    rhythm = f"Many people get this email, so yours comes every {every_days} days. The website has a new summary every day." if every_days > 1 else ""
    top_label = ""
    if planes:
        lead = planes[0]
        top_label = f" — Top: {lead.get('callsign') or lead.get('aircraft_type') or 'Rare Aircraft'}"
    subject = f"Plane Alerts Daily Rare Summary ({local_date}){top_label}"

    lines = [
        f"Plane Alerts — Daily Rarest Planes Summary ({local_date} · {tz_name})",
        "",
        narrative,
        "",
    ]
    for idx, p in enumerate(planes, start=1):
        cpa = f"{p['cpa_km']:.1f} km" if p.get("cpa_km") is not None else "—"
        alt = f"{int(p['min_alt_ft']):,} ft" if p.get("min_alt_ft") is not None else "—"
        reasons = ", ".join(p.get("rarity_reasons") or [])
        lines.append(
            f"{idx}. [{p.get('local_time')}] {p.get('callsign') or 'N/A'} ({p.get('aircraft_type') or 'UNK'}) "
            f"| Rarity {p.get('rarity_score')}/100 | CPA {cpa} | Alt {alt} | {reasons}"
        )
    link = f"{public_url.rstrip('/')}/summaries" if public_url else ""
    lines.extend(["", *([f"Open full summary: {link}"] if link else []), *([rhythm] if rhythm else [])])
    text_body = "\n".join(lines)
    button = (
        f"<a href=\"{escape(link, quote=True)}\" style=\"display:inline-block;padding:10px 18px;border-radius:8px;background:#38bdf8;color:#082f49;text-decoration:none;font-weight:700;font-size:13px\">Open Interactive Summary</a>"
        if link else ""
    )

    rows_html = []
    for p in planes:
        cpa = f"{p['cpa_km']:.1f} km" if p.get("cpa_km") is not None else "—"
        alt = f"{int(p['min_alt_ft']):,} ft" if p.get("min_alt_ft") is not None else "—"
        reasons = escape(", ".join((p.get("rarity_reasons") or [])[:3]))
        rows_html.append(
            f"<tr>"
            f"<td style=\"padding:10px 12px;border-bottom:1px solid #1e293b;color:#cbd5e1;font-family:monospace\">{escape(str(p.get('local_time') or '--:--'))}</td>"
            f"<td style=\"padding:10px 12px;border-bottom:1px solid #1e293b;color:#f8fafc;font-weight:600\">{escape(str(p.get('callsign') or '—'))}<br><span style=\"color:#94a3b8;font-size:12px;font-weight:400\">{escape(str(p.get('aircraft_type') or 'UNK'))} · {escape(str(p.get('operator') or p.get('category') or ''))}</span></td>"
            f"<td style=\"padding:10px 12px;border-bottom:1px solid #1e293b;color:#cbd5e1\">{escape(cpa)}<br><span style=\"color:#94a3b8;font-size:12px\">{escape(alt)}</span></td>"
            f"<td style=\"padding:10px 12px;border-bottom:1px solid #1e293b\"><span style=\"display:inline-block;padding:3px 8px;border-radius:999px;background:#0ea5e9;color:#082f49;font-weight:700;font-size:12px\">{int(p.get('rarity_score') or 0)}/100</span><div style=\"color:#94a3b8;font-size:11px;margin-top:4px\">{reasons}</div></td>"
            f"</tr>"
        )

    table_html = (
        "<table width=\"100%\" cellpadding=\"0\" cellspacing=\"0\" style=\"border-collapse:collapse;margin-top:16px;background:#0f172a;border:1px solid #1e293b;border-radius:10px\">"
        "<thead><tr style=\"background:#1e293b;text-align:left;font-size:11px;text-transform:uppercase;color:#94a3b8\">"
        "<th style=\"padding:10px 12px\">Time</th><th style=\"padding:10px 12px\">Aircraft</th><th style=\"padding:10px 12px\">Pass</th><th style=\"padding:10px 12px\">Rarity</th>"
        "</tr></thead><tbody>"
        + "".join(rows_html)
        + "</tbody></table>"
        if rows_html
        else "<p style=\"color:#94a3b8;font-size:14px\">No rare passes crossed your threshold today.</p>"
    )

    html_body = (
        f"<div style=\"background:#020617;padding:24px 12px;font-family:Inter,system-ui,-apple-system,sans-serif\">"
        f"<div style=\"max-width:620px;margin:0 auto;background:#0b1220;border:1px solid #1e293b;border-radius:14px;padding:24px;color:#e2e8f0\">"
        f"<div style=\"font-size:12px;letter-spacing:0.08em;text-transform:uppercase;color:#38bdf8;font-weight:600\">Plane Alerts · Daily Rare Briefing</div>"
        f"<h1 style=\"margin:8px 0 6px;font-size:22px;color:#f8fafc\">Rarest Planes for {escape(username)}</h1>"
        f"<div style=\"font-size:13px;color:#94a3b8;margin-bottom:16px\">{escape(local_date)} · {escape(tz_name)}</div>"
        f"<div style=\"background:#111c33;border-left:3px solid #38bdf8;padding:14px 16px;border-radius:8px;color:#e2e8f0;line-height:1.55;font-size:14px\">{escape(narrative)}</div>"
        f"{table_html}"
        f"<div style=\"margin-top:20px;text-align:center\">"
        f"{button}"
        f"<p style=\"color:#94a3b8;font-size:12px\">{rhythm}</p>"
        f"</div>"
        f"</div></div>"
    )
    return subject, text_body, html_body


async def generate_and_deliver_summary_for_user(
    user_id: str,
    *,
    now_utc: datetime | None = None,
    force: bool = False,
    dry_run: bool = False,
    email_turn: bool = True,
    email_every: int = 1,
    db: V7Database = v7_db,
    mailer: EmailManager = email_manager,
) -> dict[str, Any]:
    """Build, store, and optionally deliver (Web Push + Email) a user's Daily Rarest Planes summary.

    Without `email_turn` it goes by push and to the website only, see `email_every_days`.
    """
    user, cfg, rarity_cfg = await db.aread(lambda books: (
        books.fetch_one("SELECT * FROM users WHERE id = ?", (user_id,)),
        books.fetch_one("SELECT * FROM daily_summary_settings WHERE user_id = ?", (user_id,)) or {},
        get_user_rarity_config(user_id, db=books),
    ))
    if not user or bool(user["is_suspended"]):
        raise ValueError("User not found or suspended.")

    tz_name = str(cfg.get("timezone") or user.get("timezone") or "UTC")
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz_name = "UTC"
        tz = ZoneInfo("UTC")

    now = now_utc or datetime.now(timezone.utc)
    local_now = now.astimezone(tz)
    local_date = local_now.strftime("%Y-%m-%d")

    if not force and not dry_run and str(cfg.get("last_sent_local_date") or "") == local_date:
        return {"status": "already_sent_today", "local_date": local_date, "user_id": user_id}

    cutoff_iso = (now - timedelta(hours=24)).isoformat()
    max_planes = max(1, min(25, int(cfg.get("max_planes") or 8)))
    min_score = max(75, rarity_cfg["min_rarity_score"]) if rarity_cfg["preset"] == "ultra_rare" else rarity_cfg["min_rarity_score"]

    rows = await db.afetch_all(
        """
        SELECT * FROM spotted_passes
        WHERE user_id = ? AND spotted_at_utc >= ? AND rarity_score >= ?
        ORDER BY rarity_score DESC, COALESCE(cpa_km, 999.0) ASC, spotted_at_utc DESC
        LIMIT ?
        """,
        (user_id, cutoff_iso, min_score, max_planes),
    )

    planes: list[dict[str, Any]] = []
    for row in rows:
        try:
            reasons = json.loads(row.get("rarity_reasons_json") or "[]")
        except Exception:
            reasons = []
        planes.append(
            {
                "id": row["id"],
                "icao_hex": row["icao_hex"],
                "callsign": row["callsign"],
                "registration": row["registration"],
                "aircraft_type": row["aircraft_type"],
                "operator": row["operator"],
                "category": row["category"],
                "cpa_km": row["cpa_km"],
                "min_alt_ft": row["min_alt_ft"],
                "max_elevation_deg": row["max_elevation_deg"],
                "rarity_score": int(row["rarity_score"]),
                "rarity_reasons": reasons,
                "spotted_at_utc": row["spotted_at_utc"],
                "local_time": _format_local_time(row["spotted_at_utc"], tz),
            }
        )

    include_ai = bool(cfg.get("include_ai_narrative", 1)) and not extras_paused()
    narrative, ai_source = await generate_ai_summary_narrative(
        username=str(user["username"]),
        local_date=local_date,
        planes=planes,
        include_ai=include_ai,
    )
    subject, text_body, html_body = render_daily_summary_email(
        username=str(user["username"]),
        local_date=local_date,
        tz_name=tz_name,
        narrative=narrative,
        planes=planes,
        public_url=configured_address(),
        every_days=email_every,
    )

    if dry_run:
        return {
            "dry_run": True,
            "local_date": local_date,
            "timezone": tz_name,
            "plane_count": len(planes),
            "ai_source": ai_source,
            "narrative": narrative,
            "top_planes": planes,
            "subject": subject,
        }

    push_status = "skipped"
    email_status = "skipped"
    email_provider_used = ""

    if bool(cfg.get("deliver_push", 1)):
        lead = planes[0] if planes else None
        push_title = (
            f"Daily Rare Planes ({len(planes)}) — {lead['callsign'] or lead['aircraft_type']}"
            if lead
            else f"Daily Rare Summary ({local_date})"
        )
        push_payload = FlightAlertPayload(
            title=push_title,
            body=narrative[:260],
            kind="daily_summary",
            url="/summaries",
            tag=f"pa-summary-{local_date}",
            urgency="normal",
            ttl_seconds=43200,
        )
        p_res = await notification_dispatcher.dispatch_to_user(user_id, push_payload, only_channels={"webpush"})
        wp = p_res["channels"].get("webpush", {})
        if wp.get("skipped"):
            push_status = "skipped"
        elif wp.get("delivered", 0) > 0:
            push_status = "sent"
        else:
            push_status = "failed"

    if email_turn and bool(cfg.get("deliver_email", 1)) and user.get("email"):
        e_res = await mailer.send_email(
            EmailMessagePayload(
                to=str(user["email"]),
                subject=subject,
                text=text_body,
                html=html_body,
                from_email=DEFAULT_SUMMARY_FROM,
                from_name="Plane Alerts Summary",
                purpose="daily_summary",
                user_id=user_id,
            ),
            owner_user_id=user_id,
        )
        # No emails left for today is not a fault that another try could mend. The summary is on the website.
        used_up = getattr(e_res, "reason", "") == "used_up"
        email_status = "sent" if e_res.ok else "skipped" if used_up else "failed"
        email_provider_used = e_res.provider_type

    # Every channel failing is not a delivery: leave the day open so the scheduler tries again.
    delivered = "sent" in {push_status, email_status} or "failed" not in {push_status, email_status}
    summary_id = uuid4().hex
    now_iso = now.isoformat()

    def save(books: OneConnection) -> None:
        books.execute(
            """
            INSERT INTO daily_summaries (
                id, user_id, local_date, plane_count, top_planes_json,
                ai_narrative, html_body, push_status, email_status, email_provider_used, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, local_date) DO UPDATE SET
                plane_count = excluded.plane_count,
                top_planes_json = excluded.top_planes_json,
                ai_narrative = excluded.ai_narrative,
                html_body = excluded.html_body,
                push_status = excluded.push_status,
                email_status = excluded.email_status,
                email_provider_used = excluded.email_provider_used,
                created_at = excluded.created_at
            """,
            (
                summary_id,
                user_id,
                local_date,
                len(planes),
                json.dumps(planes, separators=(",", ":")),
                narrative,
                "",  # the email itself is not kept: nothing reads it, and it was 10 KB for everybody every day
                push_status,
                email_status,
                email_provider_used,
                now_iso,
            ),
        )
        if delivered:
            books.execute(
                "UPDATE daily_summary_settings SET last_sent_local_date = ?, updated_at = ? WHERE user_id = ?",
                (local_date, now_iso, user_id),
            )

    await db.awrite(save)
    return {
        "id": summary_id,
        "user_id": user_id,
        "local_date": local_date,
        "timezone": tz_name,
        "plane_count": len(planes),
        "ai_source": ai_source,
        "narrative": narrative,
        "top_planes": planes,
        "push_status": push_status,
        "email_status": email_status,
        "email_provider_used": email_provider_used,
        "delivered": delivered,
    }


_RETRY_DELAYS_S = (900.0, 3600.0)
_SIDE_BY_SIDE = 6
_failed_attempts: dict[tuple[str, str], tuple[int, datetime]] = {}


async def _note_failed_attempt(user_id: str, local_date: str, now: datetime, db: V7Database) -> None:
    """Plan the next attempt, or close the day once the retries are used up."""
    key = (user_id, local_date)
    attempts = _failed_attempts.get(key, (0, now))[0] + 1
    if attempts <= len(_RETRY_DELAYS_S):
        _failed_attempts[key] = (attempts, now + timedelta(seconds=_RETRY_DELAYS_S[attempts - 1]))
        logger.warning("daily_summary_undelivered user=%s attempt=%d action=retry", user_id, attempts)
        return
    _failed_attempts.pop(key, None)
    logger.error("daily_summary_undelivered user=%s attempt=%d action=give_up", user_id, attempts)
    await db.aexecute(
        "UPDATE daily_summary_settings SET last_sent_local_date = ?, updated_at = ? WHERE user_id = ?",
        (local_date, now.isoformat(), user_id),
    )


def _want_shared_email(books: OneConnection) -> list[str]:
    """Everybody who wants the summary by email and has no sender of their own, always in the same order."""
    return [str(row["user_id"]) for row in books.fetch_all(
        """
        SELECT d.user_id FROM daily_summary_settings d JOIN users u ON u.id = d.user_id
        WHERE d.enabled = 1 AND d.deliver_email = 1 AND u.is_suspended = 0 AND u.is_verified = 1
          AND NOT EXISTS (SELECT 1 FROM email_providers p WHERE p.owner_user_id = d.user_id AND p.enabled = 1)
        ORDER BY d.user_id
        """
    )]


def email_every_days(books: OneConnection) -> int:
    """On every how many days a summary goes out by email.

    The server may send only a few emails a day beside sign-in codes. When more people want theirs than that, everybody
    takes turns: every second day, every third day, and so on, instead of the same early risers every time.
    """
    senders = books.fetch_all("SELECT * FROM email_providers WHERE owner_user_id IS NULL AND enabled = 1")
    shares = [extras_a_day(row) for row in senders]
    return 1 if not shares or 0 in shares else max(1, math.ceil(len(_want_shared_email(books)) / sum(shares)))


async def _email_turns(user_ids: list[str], now: datetime, db: V7Database) -> tuple[set[str], int]:
    """Who of these gets the summary by email today, and on every how many days that is."""
    if not user_ids:
        return set(), 1
    waiting, every = await db.aread(lambda books: (_want_shared_email(books), email_every_days(books)))
    today = now.date().toordinal()
    return set(user_ids) - {uid for place, uid in enumerate(waiting) if (place + today) % every}, every


async def run_due_daily_summaries(
    *,
    now_utc: datetime | None = None,
    db: V7Database = v7_db,
    mailer: EmailManager = email_manager,
) -> dict[str, Any]:
    """Find and process every user whose local clock has reached their chosen daily summary time."""
    if not bool(await db.aget_setting("daily_summaries_global_enabled", True)):
        return {"skipped": True, "reason": "disabled_globally", "processed": 0, "results": []}

    now = now_utc or datetime.now(timezone.utc)
    rows = await db.afetch_all(
        """
        SELECT d.user_id, d.send_local_time, d.timezone, d.last_sent_local_date
        FROM daily_summary_settings d
        JOIN users u ON u.id = d.user_id
        WHERE d.enabled = 1 AND u.is_suspended = 0 AND u.is_verified = 1
        """
    )

    due_user_ids: list[str] = []
    due_dates: dict[str, str] = {}
    for row in rows:
        tz_name = str(row.get("timezone") or "UTC")
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            tz = ZoneInfo("UTC")
        local_dt = now.astimezone(tz)
        local_date = local_dt.strftime("%Y-%m-%d")
        if str(row.get("last_sent_local_date") or "") == local_date:
            continue
        target_hhmm = str(row.get("send_local_time") or "08:00").strip()
        try:
            hh, mm = [int(p) for p in target_hhmm.split(":", 1)]
        except Exception:
            hh, mm = 8, 0
        waiting = _failed_attempts.get((str(row["user_id"]), local_date))
        if waiting and now < waiting[1]:
            continue
        if (local_dt.hour, local_dt.minute) >= (hh, mm):
            due_user_ids.append(str(row["user_id"]))
            due_dates[str(row["user_id"])] = local_date

    turns, every = await _email_turns(due_user_ids, now, db)
    room = asyncio.Semaphore(_SIDE_BY_SIDE)

    async def deliver(uid: str) -> dict[str, Any]:
        async with room:
            try:
                res = await generate_and_deliver_summary_for_user(
                    uid, now_utc=now, email_turn=uid in turns, email_every=every, db=db, mailer=mailer
                )
                if res.get("delivered", True):
                    _failed_attempts.pop((uid, due_dates[uid]), None)
                else:
                    await _note_failed_attempt(uid, due_dates[uid], now, db)
                return res
            except Exception as exc:
                logger.warning("Daily summary failed for user %s: %s", uid, exc)
                await _note_failed_attempt(uid, due_dates[uid], now, db)
                return {"user_id": uid, "error": str(exc)}

    results = await asyncio.gather(*(deliver(uid) for uid in due_user_ids))
    return {"skipped": False, "processed": len(results), "results": results}


async def daily_summary_scheduler_loop() -> None:
    """Background 60-second loop delivering timezone-aware daily rare-plane summaries."""
    while True:
        try:
            await asyncio.sleep(60.0)
            await run_due_daily_summaries()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Daily summary scheduler iteration failed")
