"""Keys that people bring along ("bring your own key").

A key is encrypted with the server's vault, bound to its owner, and never shown again or written to a log. What it fetches
goes only to its owner: nothing here reaches the shared sky, the alerts of others, the public API, statistics or the
Prediction Lab, and nothing of it is saved. The pictures live in memory and are replaced by the next one.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import csv
from dataclasses import dataclass, field
from datetime import datetime, timezone
import io
import json
import logging
import math
import re
import time
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
import httpx
from pydantic import BaseModel, Field

from app.aircraft.models import NormalizedAircraft
from app.aircraft.providers import OpenSkyProvider, _parse_readsb_records, get_http_client, opensky_bounding_boxes, opensky_credits
from app.intelligence.trajectory import bearing_deg, haversine_km
from app.v7.db import OneConnection, utc_now_iso, v7_db
from app.v7.security import AuthContext, auth_rate_limiter, require_auth, require_auth_csrf, secret_vault

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/me", tags=["v7-own-keys"])

MOST_TEXT = 64 * 1024
RADIUS_KM = 80.0
_AT_ONCE = 4
_PICTURE_LASTS = 3.0  # a picture is shown for this many intervals
_NM = 1.852


class Refused(Exception):
    """The service does not take this key, or its allowance is used up. Trying again at once would not help."""


Look = Callable[[dict[str, str], float, float], Awaitable[tuple[list[NormalizedAircraft], int]]]


@dataclass(frozen=True, slots=True)
class Service:
    name: str
    kind: str  # "flights" or "summary"
    fields: tuple[str, ...]
    names: tuple[str, ...]  # how a file may call the key
    counts: str = ""  # what one question uses up
    least_s: int = 0
    usual_s: int = 0
    a_day: int = 0  # the service's own allowance, which is also the most anybody can set
    cost: int = 1
    help: str = ""


SERVICES: dict[str, Service] = {
    "opensky": Service("OpenSky Network", "flights", ("client_id", "client_secret"), (), "credits", 30, 120, 4000, 1, "Create an API client on your OpenSky account page and upload its file."),
    "adsb_lol": Service("adsb.lol", "flights", ("key",), ("ADSB_LOL_API_KEY", "ADSBLOL_API_KEY", "ADSB_LOL_KEY"), "requests", 90, 180, 1000, 1, "Ask for a free key on adsb.lol."),
    "gemini": Service("Google Gemini", "summary", ("key",), ("GEMINI_API_KEY", "GOOGLE_API_KEY"), help="Writes your daily summary."),
    "openrouter": Service("OpenRouter", "summary", ("key",), ("OPENROUTER_API_KEY",), help="Writes your daily summary."),
    "groq": Service("Groq", "summary", ("key",), ("GROQ_API_KEY",), help="Writes your daily summary."),
    "mistral": Service("Mistral", "summary", ("key",), ("MISTRAL_API_KEY",), help="Writes your daily summary."),
}
_PLAIN_NAMES = ("api_key", "apikey", "key", "token", "access_token")


# ---- reading a key out of whatever somebody has -----------------------------------------------


def _pairs(text: str) -> list[tuple[str, str]]:
    """Names and values in JSON, an .env file, or CSV."""
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        data = None
    if data is not None:
        found: list[tuple[str, str]] = []

        def walk(part: Any, depth: int = 0) -> None:
            if depth > 6 or len(found) > 500:
                return
            if isinstance(part, dict):
                for name, value in part.items():
                    if isinstance(value, str):
                        found.append((str(name), value))
                    else:
                        walk(value, depth + 1)
            elif isinstance(part, list):
                for value in part:
                    walk(value, depth + 1)

        walk(data)
        return found
    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]
    pairs = [m.groups() for line in lines if (m := re.fullmatch(r"(?:export\s+)?([A-Za-z][\w .-]{0,60}?)\s*[=:]\s*(.+)", line))]
    if pairs:
        return [(name, value.strip().strip("\"'")) for name, value in pairs]
    try:
        rows = [row for row in csv.reader(io.StringIO(text)) if row]
    except csv.Error:
        return []
    if len(rows) == 2 and len(rows[0]) == len(rows[1]) > 1:  # a line of names over a line of values
        return [(name.strip(), value.strip()) for name, value in zip(*rows)]
    return [(row[0].strip(), row[1].strip()) for row in rows if len(row) == 2]


def find_secret(service: str, text: str) -> dict[str, str]:
    """The key in what was typed or uploaded. Raises ValueError with words for the person when it is not clear."""
    spec, text = SERVICES[service], text.strip().lstrip("\ufeff")
    if not text:
        raise ValueError("There is nothing in it.")
    flat = lambda name: re.sub(r"[^a-z0-9]", "", name.lower())  # noqa: E731
    pairs = [(flat(name), value.strip()) for name, value in _pairs(text) if value.strip()]
    found: dict[str, str] = {}
    if spec.fields == ("client_id", "client_secret"):
        for wanted in spec.fields:
            values = {value for name, value in pairs if name.endswith(flat(wanted))}
            if len(values) == 1:
                found[wanted] = values.pop()
        if len(found) < 2 and (m := re.fullmatch(r"([^\s:{}\"]+):([^\s:{}\"]+)", text)):
            found = {"client_id": m[1], "client_secret": m[2]}
        if len(found) < 2:
            raise ValueError("I need a client ID and a client secret. Upload the file from OpenSky, or type them as ID:secret.")
    else:
        for names in (spec.names, _PLAIN_NAMES):
            values = {value for name, value in pairs if name in {flat(n) for n in names}}
            if len(values) > 1:
                raise ValueError("There is more than one key in it. Paste only the one you want to use.")
            if values:
                found["key"] = values.pop()
                break
        named = any(len(value) >= 8 for _, value in pairs)  # a key of something else; "=" at the end belongs to the key
        if not found and not named and re.fullmatch(r"\S+", text) and not text.startswith(("{", "[")):
            found["key"] = text
        if not found:
            raise ValueError(f"I did not find a key for {spec.name} in it. Paste the key itself.")
    if any(not 8 <= len(value) <= 512 or not value.isascii() or not value.isprintable() or " " in value for value in found.values()):
        raise ValueError("This does not look like a key.")
    return found


# ---- asking the services -------------------------------------------------------------------------


def _check(answer: httpx.Response) -> None:
    if answer.status_code in (401, 403):
        raise Refused("The service does not accept this key.")
    if answer.status_code in (402, 429):
        raise Refused("The allowance of this key is used up for now.")
    answer.raise_for_status()


_opensky_tokens: dict[str, tuple[str, float]] = {}


async def _opensky_token(secret: dict[str, str]) -> str:
    known = _opensky_tokens.get(secret["client_id"])
    if known and known[1] > time.monotonic():
        return known[0]
    answer = await (await get_http_client()).post(
        "https://auth.opensky-network.org/auth/realms/opensky-network/protocol/openid-connect/token",
        data={"grant_type": "client_credentials", **secret}, timeout=15.0,
    )
    if answer.status_code == 400:
        raise Refused("The service does not accept this key.")
    _check(answer)
    data = answer.json()
    while len(_opensky_tokens) > 2000:
        del _opensky_tokens[next(iter(_opensky_tokens))]
    _opensky_tokens[secret["client_id"]] = str(data["access_token"]), time.monotonic() + max(60.0, float(data.get("expires_in", 1800)) - 120.0)
    return _opensky_tokens[secret["client_id"]][0]


async def _look_opensky(secret: dict[str, str], latitude: float, longitude: float) -> tuple[list[NormalizedAircraft], int]:
    token, client, out, cost = await _opensky_token(secret), await get_http_client(), [], 0
    for box in opensky_bounding_boxes(latitude, longitude, RADIUS_KM / _NM):
        answer = await client.get("https://opensky-network.org/api/states/all", params=box, headers={"Authorization": f"Bearer {token}"}, timeout=20.0)
        if answer.status_code == 401:
            _opensky_tokens.pop(secret["client_id"], None)
        _check(answer)
        cost += opensky_credits(box)
        out += OpenSkyProvider._parse(answer.json())
    return out, cost


async def _look_adsb_lol(secret: dict[str, str], latitude: float, longitude: float) -> tuple[list[NormalizedAircraft], int]:
    url = f"https://api.adsb.lol/v2/point/{latitude:.4f}/{longitude:.4f}/{math.ceil(RADIUS_KM / _NM)}"
    answer = await (await get_http_client()).get(url, headers={"x-api-key": secret["key"]}, timeout=20.0)
    _check(answer)
    data, now = answer.json(), time.time()
    said = data.get("now")
    said = float(said) / (1000.0 if float(said) > 1e11 else 1.0) if isinstance(said, int | float) else now
    return _parse_readsb_records(data.get("ac") or [], reference_time=said, received_at=now, source="adsb.lol"), 1


_LOOKS: dict[str, Look] = {"opensky": _look_opensky, "adsb_lol": _look_adsb_lol}
_CHAT = {
    "openrouter": ("https://openrouter.ai/api/v1", "openrouter/free"),
    "groq": ("https://api.groq.com/openai/v1", "openai/gpt-oss-20b"),
    "mistral": ("https://api.mistral.ai/v1", "mistral-small-latest"),
}


async def _write(service: str, secret: dict[str, str], prompt: str) -> str:
    client = await get_http_client()
    if service == "gemini":
        # In a header, because addresses end up in logs.
        answer = await client.post(
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-flash-lite-latest:generateContent",
            headers={"x-goog-api-key": secret["key"]}, json={"contents": [{"parts": [{"text": prompt}]}]}, timeout=20.0,
        )
        if answer.status_code == 400:
            raise Refused("The service does not accept this key.")
        _check(answer)
        return str(answer.json()["candidates"][0]["content"]["parts"][0]["text"])
    base, model = _CHAT[service]
    answer = await client.post(
        f"{base}/chat/completions", headers={"Authorization": f"Bearer {secret['key']}"},
        json={"model": model, "messages": [{"role": "user", "content": prompt}], "max_tokens": 800, "temperature": 0.4}, timeout=20.0,
    )
    _check(answer)
    return str(answer.json()["choices"][0]["message"]["content"])


async def _test(service: str, secret: dict[str, str]) -> None:
    """Does the service know this key? Costs nothing or next to nothing."""
    client = await get_http_client()
    if service == "opensky":
        await _opensky_token(secret)
    elif service == "adsb_lol":
        await _look_adsb_lol(secret, 0.0, 0.0)
    elif service == "gemini":
        answer = await client.get("https://generativelanguage.googleapis.com/v1beta/models", params={"pageSize": 1}, headers={"x-goog-api-key": secret["key"]}, timeout=15.0)
        if answer.status_code == 400:
            raise Refused("The service does not accept this key.")
        _check(answer)
    else:
        path = "/key" if service == "openrouter" else "/models"  # OpenRouter lists its models to everybody
        _check(await client.get(_CHAT[service][0] + path, headers={"Authorization": f"Bearer {secret['key']}"}, timeout=15.0))


# ---- the pictures of one person --------------------------------------------------------------------


@dataclass(slots=True)
class Picture:
    service: str
    at: float
    every_s: int
    place: tuple[float, float]
    aircraft: list[NormalizedAircraft] = field(default_factory=list)


_pictures: dict[str, dict[str, Picture]] = {}
_next_look: dict[str, float] = {}


def has_picture(user_id: str) -> bool:
    return bool(_pictures.get(user_id))


def _aad(user_id: str, service: str) -> str:
    return f"own-key:{user_id}:{service}"


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def forget_pictures(user_id: str, service: str | None = None) -> None:
    if service is None:
        _pictures.pop(user_id, None)
    else:
        _pictures.get(user_id, {}).pop(service, None)


async def _note(key_id: str, *, cost: int = 0, error: str = "", stop: bool = False) -> None:
    day, now = _today(), utc_now_iso()
    await v7_db.aexecute(
        "UPDATE own_keys SET used = CASE WHEN used_day = ? THEN used + ? ELSE ? END, used_day = ?, last_error = ?, "
        "last_ok_at = CASE WHEN ? = '' THEN ? ELSE last_ok_at END, enabled = CASE WHEN ? THEN 0 ELSE enabled END WHERE id = ?",
        (day, cost, cost, day, error, error, now, int(stop), key_id),
    )


async def _look_for(row: dict[str, Any]) -> None:
    service = str(row["service"])
    try:
        secret = secret_vault.decrypt_dict(row["secret_encrypted"], aad=_aad(row["user_id"], service))
        aircraft, cost = await _LOOKS[service](secret, float(row["latitude"]), float(row["longitude"]))
    except Refused as exc:
        forget_pictures(row["user_id"], service)
        used_up = "used up" in str(exc)
        _next_look[row["id"]] = time.monotonic() + 3600.0
        await _note(row["id"], error=str(exc), stop=not used_up)
        return
    except ValueError:
        await _note(row["id"], error="This key cannot be read any more. Save it again.", stop=True)
        return
    except Exception as exc:
        logger.info("own_key_no_answer service=%s error=%s", service, type(exc).__name__)
        await _note(row["id"], error="The service did not answer. It is tried again.")
        return
    _pictures.setdefault(row["user_id"], {})[service] = Picture(service, time.time(), int(row["every_s"]), (float(row["latitude"]), float(row["longitude"])), aircraft)
    await _note(row["id"], cost=cost)


async def look_round(now: float | None = None) -> int:
    """Ask for everybody whose turn it is. Returns how many questions that were."""
    now = time.monotonic() if now is None else now
    rows = await v7_db.afetch_all(
        """
        SELECT k.*, p.latitude, p.longitude FROM own_keys k
        JOIN users u ON u.id = k.user_id JOIN user_profiles p ON p.user_id = k.user_id AND p.is_active = 1
        WHERE k.enabled = 1 AND k.every_s > 0 AND u.is_suspended = 0 AND p.latitude IS NOT NULL AND p.longitude IS NOT NULL
        """
    )
    for gone in _next_look.keys() - {row["id"] for row in rows}:
        del _next_look[gone]
    due = [row for row in rows if row["service"] in _LOOKS and now >= _next_look.get(row["id"], 0.0) and (row["used_day"] != _today() or row["used"] < row["a_day"])]
    for row in due:
        _next_look[row["id"]] = now + float(row["every_s"])
    room = asyncio.Semaphore(_AT_ONCE)

    async def one(row: dict[str, Any]) -> None:
        async with room:
            await _look_for(row)

    await asyncio.gather(*(one(row) for row in due))
    return len(due)


async def own_keys_loop() -> None:
    while True:
        await asyncio.sleep(5.0)
        try:
            await look_round()
        except Exception:
            logger.exception("own_keys_round_failed")


async def write_with_own_key(user_id: str, prompt: str) -> tuple[str, str] | None:
    """The summary written with the person's own key, or None when they have none or it does not work."""
    rows = await v7_db.afetch_all("SELECT * FROM own_keys WHERE user_id = ? AND enabled = 1 AND every_s = 0 ORDER BY created_at", (user_id,))
    for row in rows:
        try:
            text = (await _write(row["service"], secret_vault.decrypt_dict(row["secret_encrypted"], aad=_aad(user_id, row["service"])), prompt)).strip()
        except Refused as exc:
            await _note(row["id"], error=str(exc), stop="used up" not in str(exc))
        except Exception as exc:
            logger.info("own_key_no_answer service=%s error=%s", row["service"], type(exc).__name__)
            await _note(row["id"], error="The service did not answer.")
        else:
            if len(text) >= 20:
                await _note(row["id"], cost=1)
                return text[:600], f"own:{row['service']}"
    return None


# ---- addresses -------------------------------------------------------------------------------------


class NewKey(BaseModel):
    service: str = Field(..., max_length=32)
    text: str = Field(..., min_length=1, max_length=MOST_TEXT)
    every_s: int | None = Field(default=None, ge=1, le=86400)
    a_day: int | None = Field(default=None, ge=1, le=1_000_000)


class KeyChange(BaseModel):
    enabled: bool | None = None
    every_s: int | None = Field(default=None, ge=1, le=86400)
    a_day: int | None = Field(default=None, ge=1, le=1_000_000)


def _pace(spec: Service, every_s: int | None, a_day: int | None) -> tuple[int, int]:
    if spec.kind != "flights":
        return 0, 0
    every, day = every_s or spec.usual_s, a_day or spec.a_day
    if every < spec.least_s:
        raise HTTPException(status_code=422, detail=f"{spec.name} can be asked every {spec.least_s} seconds at most.")
    if day > spec.a_day:
        raise HTTPException(status_code=422, detail=f"{spec.name} allows {spec.a_day:,} {spec.counts} a day.")
    return every, day


@router.get("/own-keys")
async def my_own_keys(ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
    rows = await v7_db.afetch_all("SELECT service, shown, every_s, a_day, enabled, used_day, used, last_ok_at, last_error FROM own_keys WHERE user_id = ? ORDER BY created_at", (ctx.user_id,))
    return {
        "keys": [{**row, "enabled": bool(row["enabled"]), "used": row["used"] if row["used_day"] == _today() else 0} for row in rows],
        "services": [{"id": name, "name": s.name, "kind": s.kind, "two_parts": len(s.fields) > 1, "counts": s.counts, "least_s": s.least_s, "usual_s": s.usual_s, "a_day": s.a_day, "cost": s.cost, "help": s.help} for name, s in SERVICES.items()],
    }


@router.post("/own-keys")
async def save_own_key(payload: NewKey, ctx: AuthContext = Depends(require_auth_csrf)) -> dict[str, Any]:
    spec = SERVICES.get(payload.service)
    if spec is None:
        raise HTTPException(status_code=422, detail="This service is not supported.")
    # Every save asks the service, so nobody can use this to try out keys.
    auth_rate_limiter.enforce(f"own-key:{ctx.user_id}", limit=20, window_seconds=3600, detail="That is enough for this hour. Try again later.")
    every, day = _pace(spec, payload.every_s, payload.a_day)
    try:
        secret = find_secret(payload.service, payload.text)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    try:
        await _test(payload.service, secret)
    except Refused as exc:
        if "used up" not in str(exc):
            raise HTTPException(status_code=422, detail=f"{spec.name} does not accept this key. It was not saved.") from None
    except Exception as exc:
        logger.info("own_key_not_checked service=%s error=%s", payload.service, type(exc).__name__)
        raise HTTPException(status_code=502, detail=f"{spec.name} did not answer, so the key could not be checked. Try again in a minute.") from None
    last = secret.get("client_id") or secret["key"]
    sealed = secret_vault.encrypt_dict(secret, aad=_aad(ctx.user_id, payload.service))
    await v7_db.aexecute(
        "INSERT INTO own_keys (id, user_id, service, secret_encrypted, shown, every_s, a_day, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(user_id, service) DO UPDATE SET secret_encrypted = excluded.secret_encrypted, shown = excluded.shown, every_s = excluded.every_s, "
        "a_day = excluded.a_day, enabled = 1, last_error = ''",
        (uuid4().hex, ctx.user_id, payload.service, sealed, f"…{last[-4:]}", every, day, utc_now_iso()),
    )
    return {"ok": True}


@router.patch("/own-keys/{service}")
async def change_own_key(service: str, payload: KeyChange, ctx: AuthContext = Depends(require_auth_csrf)) -> dict[str, Any]:
    spec = SERVICES.get(service)

    def write(books: OneConnection) -> str:
        row = books.fetch_one("SELECT * FROM own_keys WHERE user_id = ? AND service = ?", (ctx.user_id, service))
        if row is None or spec is None:
            raise HTTPException(status_code=404, detail="This key does not exist any more.")
        every, day = _pace(spec, payload.every_s or row["every_s"], payload.a_day or row["a_day"])
        on = row["enabled"] if payload.enabled is None else int(payload.enabled)
        books.execute("UPDATE own_keys SET every_s = ?, a_day = ?, enabled = ?, last_error = CASE WHEN ? THEN '' ELSE last_error END WHERE id = ?", (every, day, on, int(bool(payload.enabled)), row["id"]))
        return str(row["id"])

    _next_look.pop(await v7_db.awrite(write), None)
    if payload.enabled is False:
        forget_pictures(ctx.user_id, service)
    return {"ok": True}


@router.delete("/own-keys/{service}")
async def delete_own_key(service: str, ctx: AuthContext = Depends(require_auth_csrf)) -> dict[str, Any]:
    if not await v7_db.aexecute("DELETE FROM own_keys WHERE user_id = ? AND service = ?", (ctx.user_id, service)):
        raise HTTPException(status_code=404, detail="This key does not exist any more.")
    forget_pictures(ctx.user_id, service)
    return {"ok": True}


@router.get("/own-sky")
async def my_own_sky(ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
    """What the person's own keys see around their place right now."""
    now, newest, sources = time.time(), {}, []
    place = await v7_db.afetch_one("SELECT latitude, longitude FROM user_profiles WHERE user_id = ? AND is_active = 1 AND latitude IS NOT NULL", (ctx.user_id,))
    for picture in list(_pictures.get(ctx.user_id, {}).values()):
        moved = place is None or haversine_km(*picture.place, place["latitude"], place["longitude"]) > 20.0
        if moved or now - picture.at > max(120.0, _PICTURE_LASTS * picture.every_s):
            continue
        sources.append({"service": picture.service, "name": SERVICES[picture.service].name, "age_s": int(now - picture.at)})
        for ac in picture.aircraft:
            if ac.latitude is None or ac.longitude is None or ac.on_ground is True or ac.observed_at is None or now - ac.observed_at > 600.0:
                continue
            if ac.icao24 not in newest or ac.observed_at > newest[ac.icao24].observed_at:
                newest[ac.icao24] = ac
    rows = []
    for ac in newest.values():
        km = haversine_km(place["latitude"], place["longitude"], ac.latitude, ac.longitude)
        if km <= RADIUS_KM:
            rows.append({
                "icao_hex": ac.icao24.upper(), "callsign": ac.callsign.strip().upper(), "aircraft_type": "" if ac.aircraft_type == "UNKNOWN" else ac.aircraft_type,
                "distance_km": round(km, 1), "bearing_deg": round(bearing_deg(place["latitude"], place["longitude"], ac.latitude, ac.longitude)),
                "altitude_ft": round(ac.altitude * 3.28084) if ac.altitude is not None else None, "heading_deg": ac.heading, "age_s": int(now - ac.observed_at),
            })
    rows.sort(key=lambda row: row["distance_km"])
    return {"sources": sources, "aircraft": rows[:40], "count": len(rows)}
