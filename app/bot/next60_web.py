from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qsl

MAX_INIT_DATA_AGE_S = 3600


def validate_telegram_init_data(init_data: str, bot_token: str, *, now: float | None = None) -> int | None:
    if not init_data or not bot_token:
        return None
    values = dict(parse_qsl(init_data, keep_blank_values=True))
    supplied_hash = values.pop("hash", "")
    if not supplied_hash:
        return None
    data_check_string = "\n".join(f"{key}={values[key]}" for key in sorted(values))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    calculated_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated_hash, supplied_hash):
        return None
    try:
        auth_date = int(values.get("auth_date", "0"))
    except (TypeError, ValueError):
        return None
    current = time.time() if now is None else now
    if auth_date <= 0 or auth_date > current + 60 or current - auth_date > MAX_INIT_DATA_AGE_S:
        return None
    try:
        user = json.loads(values.get("user", "{}"))
        return int(user["id"])
    except (TypeError, ValueError, KeyError, json.JSONDecodeError):
        return None


def _aware(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def serialize_next60(now: datetime, docs: list[dict[str, Any]]) -> dict[str, Any]:
    now = now.astimezone(timezone.utc)
    rows: list[dict[str, Any]] = []
    for doc in docs:
        cpa = _aware(doc.get("predicted_cpa_at"))
        if cpa is None:
            continue
        minutes = max(0, int(round((cpa - now).total_seconds() / 60.0)))
        if minutes > 60:
            continue
        if minutes <= 15:
            bucket = "0–15"
        elif minutes <= 30:
            bucket = "15–30"
        else:
            bucket = "30–60"
        try:
            closest = round(float(doc.get("predicted_closest_km")), 1)
        except (TypeError, ValueError):
            closest = None
        rows.append({
            "callsign": str(doc.get("callsign") or doc.get("aircraft_icao24") or "Unknown").upper(),
            "aircraft_type": str(doc.get("aircraft_type") or "Aircraft"),
            "minutes": minutes,
            "bucket": bucket,
            "closest_km": closest,
            "confidence": str(doc.get("confidence") or "Low").title(),
            "source": "live" if doc.get("source") == "live" else "shadow",
            "stage": str(doc.get("stage") or ""),
            "history_days": int(doc.get("historical_days") or 0),
        })
    return {"generated_at": now.isoformat(), "rows": rows, "count": len(rows)}


NEXT60_HTML = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Plane Alerts · Next 60</title><script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root{color-scheme:light dark;--bg:var(--tg-theme-bg-color,#fff);--ink:var(--tg-theme-text-color,#0b0d10);--quiet:var(--tg-theme-hint-color,#5d656e);--line:color-mix(in srgb,var(--quiet) 32%,transparent);--fin:#e0202f}
*{box-sizing:border-box}body{margin:0;min-height:100vh;background:var(--bg);color:var(--ink);font:16px/1.4 "Mona Sans Variable","Helvetica Neue",Helvetica,Arial,sans-serif;-webkit-font-smoothing:antialiased}
main{max-width:720px;margin:0 auto;padding:calc(16px + env(safe-area-inset-top)) 18px calc(32px + env(safe-area-inset-bottom))}
.brand{display:flex;align-items:center;gap:9px;font-weight:600}.brand svg{width:24px;height:24px}.brand span{margin-left:auto;font-weight:400;font-size:14px;color:var(--quiet);font-variant-numeric:tabular-nums}
h1{margin:26px 0 24px;font-size:clamp(34px,9vw,54px);line-height:1;letter-spacing:-.04em;font-weight:600;text-wrap:balance}
h2{margin:0;padding:0 0 8px;font-size:15px;font-weight:600;color:var(--quiet)}section+section{margin-top:30px}
ul{list-style:none;margin:0;padding:0}li{display:grid;grid-template-columns:62px 44px minmax(0,1fr) auto;gap:14px;align-items:center;min-height:86px;padding:12px 0;border-top:1px solid var(--line)}li:last-child{border-bottom:1px solid var(--line)}
b{display:block;font-size:19px;line-height:1.2;font-weight:600;letter-spacing:-.02em;font-variant-numeric:tabular-nums}small{display:block;margin-top:3px;font-size:14px;color:var(--quiet);overflow:hidden;text-overflow:ellipsis}li>:last-child{text-align:right}li svg{width:42px;height:42px;fill:var(--ink)}
.note{padding:18px 0;border-top:1px solid var(--line);border-bottom:1px solid var(--line);color:var(--quiet)}
@media(max-width:380px){li{grid-template-columns:54px 32px minmax(0,1fr) auto;gap:10px}li svg{width:32px;height:32px}b{font-size:17px}}
</style></head><body><main><div class="brand"><svg viewBox="0 0 64 64" aria-hidden="true"><path fill="currentColor" d="M4 58C15 56 20 50 24.5 41L40 7H57L53 58Z"/><circle fill="var(--fin)" cx="15" cy="17" r="9.5"/></svg>Plane Alerts<span id="updated"></span></div>
<h1 id="title">Next 60 minutes</h1><div id="app" aria-live="polite"><p class="note">Looking at the sky.</p></div></main>
<script>
const tg=window.Telegram&&window.Telegram.WebApp;if(tg){tg.ready();tg.expand();if(tg.themeParams&&tg.themeParams.bg_color)tg.setBackgroundColor(tg.themeParams.bg_color)}
const shapes={
 narrow:'M48 5c1-4 5-4 6 0l3 36 28 13c3 2 2 5-1 5l-27-6 3 23 10 8c2 2 1 4-1 4l-15-4-4 11c-1 3-4 3-5 0l-4-11-15 4c-2 0-3-2-1-4l10-8 3-23-27 6c-3 0-4-3-1-5l28-13 3-36z',
 wide:'M48 4c1-4 5-4 6 0l4 34 35 17c3 2 2 5-1 5l-34-9 4 24 13 9c2 2 1 4-1 4l-19-6-4 13c-1 3-4 3-5 0l-4-13-19 6c-2 0-3-2-1-4l13-9 4-24-34 9c-3 0-4-3-1-5l35-17 4-34z',
 business:'M49 5c1-3 4-3 5 0l4 37 24 13c3 2 2 5-1 5l-24-7 4 18 14 8c2 1 1 4-1 4l-16-4 3 10 10 8c2 1 1 4-1 4l-17-6-3 10c-1 2-3 2-4 0l-3-10-17 6c-2 0-3-3-1-4l10-8 3-10-16 4c-2 0-3-3-1-4l14-8 4-18-24 7c-3 0-4-3-1-5l24-13 4-37z',
 prop:'M48 8c1-4 5-4 6 0l2 28 18 10 12-7c3-2 5 1 3 3l-9 9 14 8c3 2 2 5-1 5l-37-8 3 23 11 8c2 2 1 4-1 4l-15-4-4 11c-1 3-4 3-5 0l-4-11-15 4c-2 0-3-2-1-4l11-8 3-23-37 8c-3 0-4-3-1-5l14-8-9-9c-2-2 0-5 3-3l12 7 18-10 2-28z'};
function planePath(type){const t=String(type||'').toUpperCase();if(/A3(3|4|5|8)|A330|A340|A350|A380|B74|B76|B77|B78|B747|B767|B777|B787|B748/.test(t))return shapes.wide;if(/GLF|GLEX|CL3|CL6|C5|C6|C7|LJ|FA7|E50|E55|PRM|H25/.test(t))return shapes.business;if(/AT4|AT7|DH8|DHC|SF3|C208|BE2|PC12/.test(t))return shapes.prop;return shapes.narrow}
const app=document.getElementById('app');
function esc(v){return String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function say(text){app.innerHTML=`<p class="note">${esc(text)}</p>`}
function row(r){const from=r.source==='live'?`${esc(r.confidence)} confidence`:'From past days';return `<li><div><b>${r.minutes<1?'Now':r.minutes+' min'}</b></div><svg viewBox="0 0 100 100" aria-hidden="true"><path d="${planePath(r.aircraft_type)}"></path></svg><div><b>${esc(r.callsign)}</b><small>${esc(r.aircraft_type||'Aircraft')}</small></div><div><b>${r.closest_km==null?'':r.closest_km.toFixed(1)+' km'}</b><small>${from}</small></div></li>`}
function part(name,rows){return rows.length?`<section><h2>${name}</h2><ul>${rows.map(row).join('')}</ul></section>`:''}
async function load(){if(!tg||!tg.initData){say('Open this page from the Plane Alerts bot in Telegram.');return}try{const res=await fetch('/api/next60',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({init_data:tg.initData})});if(!res.ok)throw new Error('request failed');const data=await res.json();const rows=data.rows||[];document.getElementById('updated').textContent=new Date(data.generated_at).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'});document.getElementById('title').textContent=rows.length?`${rows.length} aircraft in the next 60 minutes`:'Nothing in the next 60 minutes';if(!rows.length){say('No aircraft is expected over you. Look again in a few minutes.');return}app.innerHTML=part('In the next 15 minutes',rows.filter(r=>r.bucket==='0–15'))+part('In 15 to 30 minutes',rows.filter(r=>r.bucket==='15–30'))+part('In 30 to 60 minutes, less certain',rows.filter(r=>r.bucket==='30–60'))}catch(e){say('The list could not be loaded. Close this page and send /next60 again.')}}load();
</script></body></html>'''
