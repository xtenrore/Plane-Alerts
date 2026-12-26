"""Failing proofs for the website and the Telegram bot. Each test asserts the correct behaviour.

Bot tests run the real handlers, registered in the order of app.main, against a stand-in for Telegram.
Page tests open the shipped page (app/v7/static_dist) in node with a small stand-in for a browser, so a change
in frontend/src only counts after the page is built again. Nothing here talks to the outside.
"""
from __future__ import annotations

import itertools
import json
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
import app.worker.monitor  # noqa: F401  (first, as in app.main: the other order is a circular import)
from fastapi import FastAPI
from fastapi.testclient import TestClient
from telegram import Update
from telegram.ext import Application
from telegram.request import BaseRequest

from app import database
from app.aircraft.filtering import compile_filter
from app.bot.handlers import register_handlers
from app.bot.interaction_v46 import clear_latency_state_for_tests
from app.bot.next60 import register_next60_handlers
from app.bot.profile_experience_v54 import register_v54_handlers
from app.bot.profile_handlers import register_profile_handlers
from app.bot.profile_legacy import register_profile_legacy_handlers
from app.bot.storage_failure_v48 import register_storage_failure_handler
from app.intelligence.profiles import resolve_camera_profile, resolve_lens_profile
from app.local_database_v55 import SQLiteDatabase
from app.photography.telegram import register_photography_handlers
from app.storage_runtime_v48 import StorageRuntimeV48
from app.v7 import live_bridge, router as web_router, user_routes
from app.v7.db import utc_now_iso, v7_db
from app.v7.email.providers import EmailSendResult
from app.v7.frontend_routes import STATIC_DIST_DIR


# ── the bot ──────────────────────────────────────────────────────────────────


class Telegram(BaseRequest):
    """Telegram's server: accepts everything and remembers what the bot sent."""

    read_timeout = 5

    def __init__(self):
        self.calls, self.ids = [], itertools.count(1000)

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **_):
        name, sent = url.rsplit("/", 1)[1], dict(request_data.parameters) if request_data else {}
        self.calls.append((name, sent))
        result = True
        if name == "getMe":
            result = {"id": 1, "is_bot": True, "first_name": "PA", "username": "pa_bot"}
        elif name in ("sendMessage", "editMessageText"):
            result = {"message_id": sent.get("message_id") or next(self.ids), "date": int(time.time()),
                      "chat": {"id": sent["chat_id"], "type": "private"}, "text": sent["text"]}
        return 200, json.dumps({"ok": True, "result": result}).encode()


class Chat:
    """One person using the bot. Every step returns what the bot sent back."""

    def __init__(self, bot, server, uid):
        self.bot, self.server, self.uid, self.n, self.menu = bot, server, uid, itertools.count(1), []

    async def _send(self, body):
        start = len(self.server.calls)
        await self.bot.process_update(Update.de_json({"update_id": next(self.n), **body}, self.bot.bot))
        out = self.server.calls[start:]
        for name, sent in out:
            if name in ("sendMessage", "editMessageText"):
                self.menu = [b for row in (sent.get("reply_markup") or {}).get("inline_keyboard", []) for b in row]
        return out

    async def _message(self, **body):
        who = {"id": self.uid, "is_bot": False, "first_name": "Ada"}
        return await self._send({"message": {"message_id": next(self.n), "date": int(time.time()), "from": who,
                                             "chat": {"id": self.uid, "type": "private"}, **body}})

    async def text(self, words):
        command = [{"type": "bot_command", "offset": 0, "length": len(words.split()[0])}] if words[0] == "/" else []
        return await self._message(text=words, entities=command)

    async def place(self, lat, lon):
        return await self._message(location={"latitude": lat, "longitude": lon})

    def button(self, label):
        for b in self.menu:
            if re.sub(r"^\W+", "", b["text"]).startswith(label):
                return b
        raise AssertionError(f"no button {label!r} in {[b['text'] for b in self.menu]}")

    async def tap(self, label):
        return await self.press(self.button(label)["callback_data"])

    async def press(self, data):
        who = {"id": self.uid, "is_bot": False, "first_name": "Ada"}
        return await self._send({"callback_query": {"id": f"{next(self.n)}q", "from": who, "chat_instance": "x", "data": data, "message": {
            "message_id": 5, "date": int(time.time()), "chat": {"id": self.uid, "type": "private"}, "text": "menu"}}})


def shown(out) -> str:
    """What the person can read. Telegram shows only the first answer to a tap and drops the later ones."""
    texts, answered = [], set()
    for name, sent in out:
        if name == "answerCallbackQuery":
            if sent["callback_query_id"] in answered:
                continue
            answered.add(sent["callback_query_id"])
        texts.append(str(sent.get("text") or ""))
    return "\n".join(filter(None, texts))


@pytest.fixture
async def chat(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_db", SQLiteDatabase(str(tmp_path / "bot.db")))
    clear_latency_state_for_tests()
    server = Telegram()
    bot = Application.builder().token("1:x").request(server).get_updates_request(Telegram()).concurrent_updates(False).build()
    for register in (register_storage_failure_handler, register_profile_legacy_handlers, register_v54_handlers, register_profile_handlers,
                     register_handlers, register_next60_handlers, register_photography_handlers):
        register(bot)
    await bot.initialize()
    person = Chat(bot, server, 77)
    await person.text("/start")
    await person.press("terms:accept")
    yield person
    clear_latency_state_for_tests()


async def _set_up(person, lat=41.0, lon=29.0):
    await person.place(lat, lon)
    await person.text("20")
    for label in ("All Aircraft", "Done", "Save"):
        await person.tap(label)


async def _watched(person) -> dict | None:
    """The person's record as the alert loop loads it, or None when nobody is watching for them."""
    return (await StorageRuntimeV48()._load_active_users(database.get_db())).get(person.uid)


async def test_interface_1_profile_finished_after_a_cancelled_setup_is_watched(chat):
    """The profile page says Active, but the alert loop only loads people whose setup flow itself was finished."""
    await chat.tap("Cancel")
    await chat.text("/profiles")
    await chat.tap("Default")
    await chat.tap("Edit")
    await chat.tap("Location")
    await chat.place(41.0, 29.0)
    await chat.tap("Radius")
    await chat.text("20")
    await chat.tap("Aircraft")
    await chat.tap("All Aircraft")
    await chat.tap("Done")
    assert "Active" in shown(await chat.tap("Save"))
    assert await _watched(chat), "the bot calls the profile active, but nobody watches for it"


async def test_interface_2_new_location_survives_the_next_profile_change(chat):
    await _set_up(chat, 41.0, 29.0)
    assert "saved" in shown(await chat.place(52.5, 13.4)).lower()
    assert (await _watched(chat))["location"]["latitude"] == pytest.approx(52.5)
    await chat.text("/preferences")
    await chat.tap("Radius")
    await chat.text("25")
    await chat.tap("Save")
    location = (await _watched(chat))["location"]
    assert location["radius_km"] == 25
    assert (location["latitude"], location["longitude"]) == pytest.approx((52.5, 13.4)), "the old place came back"


async def test_interface_3_spotting_switches_survive_the_next_profile_change(chat):
    await _set_up(chat)
    await chat.text("/spotting approach=off contrail=off")
    before = (await _watched(chat))["preferences"]["spotting"]
    assert before == {"approach_alerts": False, "contrail_alerts": False}
    await chat.text("/preferences")
    await chat.tap("Radius")
    await chat.text("25")
    await chat.tap("Save")
    assert (await _watched(chat))["preferences"].get("spotting") == before, "alerts that were switched off are on again"


async def test_interface_4_cancel_ends_the_question_that_was_open(chat):
    await _set_up(chat)
    await chat.text("/preferences")
    await chat.tap("Radius")
    assert "cancel" in shown(await chat.text("/cancel")).lower()
    await chat.text("/camera")
    answer = shown(await chat.text("Canon EOS R7"))
    assert "radius" not in answer.lower(), f"the camera name was read as a radius: {answer!r}"


async def test_interface_5_save_says_why_it_did_not_save(chat):
    await _set_up(chat)
    await chat.text("/preferences")
    await chat.tap("Aircraft")
    await chat.tap("All Aircraft")  # switches everything off
    await chat.tap("Done")
    assert shown(await chat.tap("Save")), "the button did nothing the person could see"


async def test_interface_6_all_aircraft_mode_shows_the_types_it_leaves_out(chat):
    await _set_up(chat)
    await chat.text("/preferences")
    await chat.tap("Aircraft")
    await chat.tap("Turboprops")
    code = chat.menu[0]["text"].split()[-1]
    marked = chat.button(code)["text"]
    await chat.tap(code)
    now = chat.button(code)["text"]
    await chat.tap("Back")
    await chat.tap("Done")
    await chat.tap("Save")
    left_out = code in (await _watched(chat))["preferences"]["aircraft_filter"]["excluded_types"]
    assert (now != marked) == left_out, f"{code} is left out of the alerts, but its button still reads {now!r}"


async def test_interface_7_clear_all_clears_single_types_too(chat):
    await _set_up(chat)
    await chat.text("/preferences")
    await chat.tap("Aircraft")
    await chat.tap("All Aircraft")
    await chat.tap("Turboprops")
    plain = [b["text"] for b in chat.menu]
    await chat.tap(chat.menu[0]["text"].split()[-1])
    await chat.tap("Clear All")
    assert [b["text"] for b in chat.menu] == plain


async def test_interface_8_last_profile_cannot_be_deleted_and_the_bot_says_so(chat):
    await _set_up(chat)
    await chat.text("/profiles")
    await chat.tap("Default")
    await chat.tap("Delete")
    answer = shown(await chat.tap("Delete"))
    assert "no longer current" not in answer, f"a fresh menu is called outdated: {answer!r}"


async def test_interface_9_shutter_floor_is_the_one_that_was_typed(chat):
    await _set_up(chat)
    stored = {}
    for typed in ("1/2000", "1/1600", "1250", "1/1000"):
        await chat.text(f"/spotting shutter={typed}")
        stored[typed] = (await _watched(chat))["preferences"]["spotting"]["shutter_floor"]
    assert stored == {"1/2000": 2000, "1/1600": 1600, "1250": 1250, "1/1000": 1000}


async def test_interface_19_airline_list_without_airlines_is_not_saved_without_a_word(chat):
    """One tap on Airline Mode turns "all airlines" into "only these airlines" with an empty list, which matches nothing."""
    await _set_up(chat)
    await chat.text("/preferences")
    await chat.tap("Advanced")
    await chat.tap("All Aircraft")
    await chat.tap("Airline Mode")
    answer = shown(await chat.tap("Save"))
    rules = compile_filter((await _watched(chat))["preferences"])
    jet = SimpleNamespace(aircraft_type="A359", callsign="THY1AB", altitude=3000.0)
    assert rules.evaluate(jet, 20.0).matched or re.search("no aircraft|nothing|add (an )?airline|at least one", answer, re.I), (
        f"no aircraft can match any more, and the bot only says {answer!r}")


async def test_interface_20_disable_works_with_the_first_tap(chat):
    await _set_up(chat)
    await chat.text("/preferences")
    await chat.tap("Advanced")
    assert "Enabled: Yes" in shown(await chat.tap("All Aircraft"))
    assert "Enabled: No" in shown(await chat.tap("Enable / Disable"))


def test_interface_21_gear_is_not_mistaken_for_another_model():
    """The table is searched both ways, so "50" is found in "100-500" and "canon r5" in "canon r50"."""
    lens = {typed: resolve_lens_profile(typed)["max_focal_mm"] for typed in ("50mm", "100mm", "500mm")}
    assert lens == {"50mm": 50.0, "100mm": 100.0, "500mm": 500.0}, lens
    camera = {typed: resolve_camera_profile(typed)["model"] for typed in ("Canon R50", "Canon EOS R")}
    assert camera["Canon R50"] != "EOS R5" and camera["Canon EOS R"] != "EOS R7", camera


# ── the website: server side ─────────────────────────────────────────────────

NOWHERE = "https://fcm.googleapis.com/fcm/send/"
KEYS = {"p256dh": "BNcRdreALRFXTkOOUHK1EtK2wtaz5Ry4YfYCA_0QTpQtUbVlUls0VJXg7A8u-Ts1XbjhazAkj7I99e8QcYP7DkM", "auth": "tBHItJI5svbpez7KI4CCXg"}


@pytest.fixture
def web(tmp_path, monkeypatch):
    """The real web routes on an empty database, with one signed-in owner."""
    before = v7_db.path
    v7_db.reconfigure(tmp_path / "web.db")
    v7_db.initialize()
    for store in (live_bridge._synthetic_to_v7, live_bridge._recorded_pass_keys, live_bridge._dispatched_push_keys, live_bridge._dispatched_icao_cooldown):
        store.clear()
    monkeypatch.setattr(live_bridge, "cached_cloud_cover_pct", lambda lat, lon: 10.0)

    async def no_mail(*_, **__):
        return EmailSendResult(ok=False, error="No sender could be reached.")

    monkeypatch.setattr(user_routes.email_manager, "send_email", no_mail)
    app = FastAPI()
    app.include_router(web_router.router)
    client = TestClient(app)
    owner = client.post("/api/v7/auth/bootstrap-owner", json={"email": "ada@example.com", "username": "ada", "password": "StrongPassword123!"})
    client.headers["X-CSRF-Token"] = owner.json()["csrf_token"]
    yield client
    v7_db.reconfigure(before)


def _home(client) -> str:
    made = client.post("/api/v7/me/profiles", json={"name": "Home", "latitude": 41.05, "longitude": 28.95, "radius_km": 15.0, "filter": {"selected_categories": ["All Aircraft"]}})
    assert made.status_code == 201, made.text
    return client.get("/api/v7/auth/me").json()["user"]["id"]


async def _alert(client, monkeypatch, seconds: float) -> dict:
    """Sends the advance alert for a flight that passes in `seconds`; returns the push message."""
    user_id, sent = _home(client), []

    async def deliver(_user, payload, **__):
        sent.append(payload)
        return {"ok": True, "total_delivered": 1}

    client.post("/api/v7/push/subscribe", json={"endpoint": NOWHERE + "ada", "keys": KEYS}).raise_for_status()
    monkeypatch.setattr(live_bridge.notification_dispatcher, "dispatch_to_user", deliver)
    live_bridge.load_active_v7_monitor_users()
    await live_bridge.dispatch_v7_approach_notification(
        live_bridge.v7_synthetic_user_id(user_id),
        SimpleNamespace(icao24="4bb0e6", callsign="THY1AB", aircraft_type="A359", registration="TC-LGA", operator="Turkish Airlines", altitude=3048.0, ground_speed=320.0),
        SimpleNamespace(projected_closest_km=2.4, time_to_cpa_s=seconds, state="Approaching", confidence="High"),
        "prepare", notification_id="n1",
    )
    return sent[0].to_webpush_json()


# ── the website: the page itself ─────────────────────────────────────────────

BROWSER = r"""
// A small stand-in for a browser: enough DOM for the shipped page, a clock that only moves when told, a scripted server.
import { readdirSync } from "node:fs";
import { pathToFileURL } from "node:url";
const tick = () => new Promise((r) => setImmediate(r)), nap = globalThis.setTimeout, RealDate = Date;
class Target {
  on(t) { return (this._l ??= {})[t] ??= []; }
  addEventListener(t, f, o) { const c = Boolean(typeof o === "object" ? o?.capture : o); if (!this.on(t).some((x) => x.f === f && x.c === c)) this.on(t).push({ f, c }); }
  removeEventListener(t, f, o) { const c = Boolean(typeof o === "object" ? o?.capture : o), l = this.on(t), i = l.findIndex((x) => x.f === f && x.c === c); if (i >= 0) l.splice(i, 1); }
  dispatchEvent(e) {
    const path = [this]; if (e.bubbles) { for (let n = this.parentNode; n; n = n.parentNode) path.push(n); if (this !== window) path.push(window); }
    let stop = false; Object.defineProperties(e, { target: { value: this, configurable: true }, preventDefault: { value() { e.defaultPrevented2 = true; }, configurable: true }, stopPropagation: { value() { stop = true; }, configurable: true } });
    const run = (n, c) => { Object.defineProperty(e, "currentTarget", { value: n, configurable: true }); for (const x of [...n.on(e.type)]) if (x.c === c) (x.f.handleEvent ?? x.f).call(x.f.handleEvent ? x.f : n, e); };
    for (const n of [...path].reverse()) { if (stop) break; run(n, true); } for (const n of path) { if (stop) break; run(n, false); }
    return !e.defaultPrevented2;
  }
}
class Node extends Target {
  childNodes = []; parentNode = null;
  constructor(name, type) { super(); this.nodeName = name; this.nodeType = type; }
  get ownerDocument() { return document; }
  get firstChild() { return this.childNodes[0] ?? null; } get lastChild() { return this.childNodes.at(-1) ?? null; } get children() { return this.childNodes.filter((n) => n.nodeType === 1); }
  sib(d) { const l = this.parentNode?.childNodes; return l?.[l.indexOf(this) + d] ?? null; } get nextSibling() { return this.sib(1); } get previousSibling() { return this.sib(-1); } get parentElement() { return this.parentNode; }
  insertBefore(n, ref) { n.remove(); const i = ref ? this.childNodes.indexOf(ref) : this.childNodes.length; this.childNodes.splice(i, 0, n); n.parentNode = this; if (n.localName === "link") queueMicrotask(() => n.dispatchEvent({ type: "load" })); return n; }
  appendChild(n) { return this.insertBefore(n, null); } removeChild(n) { this.childNodes.splice(this.childNodes.indexOf(n), 1); n.parentNode = null; return n; } remove() { this.parentNode?.removeChild(this); }
  contains(n) { for (; n; n = n.parentNode) if (n === this) return true; return false; } getRootNode() { return document; }
  get textContent() { return this.nodeType === 3 ? this.nodeValue : this.childNodes.map((n) => n.textContent).join(""); }
  set textContent(v) { for (const c of [...this.childNodes]) this.removeChild(c); if (v !== "") this.appendChild(document.createTextNode(String(v))); }
}
const loose = (o = {}) => new Proxy(o, { get: (t, k) => (k in t ? t[k] : k === "setProperty" ? (n, v) => { t[n] = v; } : k === "removeProperty" ? (n) => { delete t[n]; } : ""), set: (t, k, v) => { t[k] = v; return true; } });
class Element extends Node {
  attrs = {}; style = loose(); dataset = {}; scrollTop = 0; scrollLeft = 0; value = ""; clientWidth = 390; clientHeight = 320; offsetWidth = 390; offsetHeight = 320;
  constructor(name) { super(name.toUpperCase(), 1); this.localName = name; this.tagName = this.nodeName; this.namespaceURI = "http://www.w3.org/1999/xhtml"; if (name === "input") this.type = "text"; }
  get options() { return this.querySelectorAll("option"); } setAttribute(k, v) { this.attrs[k] = String(v); if (k === "value") this.value = String(v); } getAttribute(k) { return this.attrs[k] ?? null; } hasAttribute(k) { return k in this.attrs; } removeAttribute(k) { delete this.attrs[k]; }
  get className() { return this.attrs.class ?? ""; } set className(v) { this.attrs.class = v; } get open() { return "open" in this.attrs; } showModal() { this.attrs.open = ""; } close() { delete this.attrs.open; }
  getBoundingClientRect() { return { left: 0, top: 0, right: 390, bottom: 320, width: 390, height: 320, x: 0, y: 0 }; } focus() {} blur() {} scrollTo() {} relList = { supports: () => true }; offsetTop = 0; offsetLeft = 0; get firstElementChild() { return this.children[0] ?? null; } get lastElementChild() { return this.children.at(-1) ?? null; } get ownerSVGElement() { return this.closest("svg"); } getTotalLength() { return 100; } getPointAtLength() { return { x: 0, y: 0 }; } scrollIntoView() {} get innerHTML() { return this._html ?? ""; } set innerHTML(v) { this.textContent = ""; this._html = v; } cloneNode() { return Object.assign(new Element(this.localName), { attrs: { ...this.attrs } }); } setPointerCapture() {} createSVGRect() {}
  matches(s) { const not = [...s.matchAll(/:not\(([^)]*)\)/g)].map((m) => m[1]); s = s.replace(/:not\([^)]*\)/g, ""); if (/:/.test(s)) return false; const tag = s.match(/^[a-z0-9]+/i)?.[0]; return (!tag || tag === this.localName) && [...s.matchAll(/\[([\w-]+)(?:="?([^\]"]*)"?)?\]/g)].every(([, k, v]) => (v === undefined ? k in this.attrs : (this.attrs[k] ?? this[k]) === v)) && [...s.matchAll(/\.([\w-]+)/g)].every(([, c]) => this.className.split(" ").includes(c)) && !not.some((n) => this.matches(n)); }
  closest(s) { for (let n = this; n?.matches; n = n.parentNode) if (n.matches(s)) return n; return null; }
  all(out = []) { for (const c of this.children) { out.push(c); c.all(out); } return out; } querySelectorAll(s) { return this.all().filter((n) => n.matches(s)); } querySelector(s) { return this.querySelectorAll(s)[0] ?? null; } getElementsByTagName(t) { return this.querySelectorAll(t); }
  getContext() { return new Proxy({}, { get: (t, k) => t[k] ?? (k === "measureText" ? () => ({ width: 10 }) : () => new Proxy({}, { get: () => () => {} })), set: (t, k, v) => { t[k] = v; return true; } }); }
}
let clock = 0, tid = 0; const timers = new Map();
const add = (f, ms, every, a) => { timers.set(++tid, { f, at: clock + Math.max(0, +ms || 0), every, a }); return tid; };
export async function pass(ms) { // move the clock, running what falls due on the way
  const end = clock + ms;
  for (;;) { const n = [...timers].filter(([, t]) => t.at <= end).sort((a, b) => a[1].at - b[1].at)[0]; if (!n) break; const [id, t] = n; clock = Math.max(clock, t.at); if (t.every) t.at = clock + Math.max(1, t.every); else timers.delete(id); t.f(...t.a); await tick(); await tick(); }
  clock = end; for (let i = 0; i < 12; i++) await tick();
}
export async function until(f, what) { for (let i = 0; i < 400; i++) { const v = f(); if (v) return v; await pass(5); await new Promise((r) => nap(r, 5)); } throw new Error(`never happened: ${what}\npage: ${text()}`); }
export const text = (n = document.body) => { const w = (x) => (x.nodeType === 3 ? x.nodeValue : x.childNodes.map(w).join(/^(button|div|p|h1|h2|li|dt|dd|span|b|small)$/.test(x.localName) ? "" : "") + (/^(button|div|p|h1|h2|li|dt|dd|label)$/.test(x.localName) ? "\n" : /^(span|b|small)$/.test(x.localName) ? " " : "")); return w(n).replace(/[ \t]+/g, " ").replace(/\s*\n\s*/g, "\n").trim(); };
export const find = (label, tag = "button") => document.querySelectorAll(tag).find((n) => text(n).replace(/\s+/g, " ").trim() === label || n.getAttribute("aria-label") === label);
export const click = async (n) => { if (!n) throw new Error(`nothing to press\npage: ${text()}`); if (!("disabled" in n.attrs)) n.dispatchEvent({ type: "click", bubbles: true, button: 0, detail: 1 }); await pass(20); };
export const type = async (label, v) => { const l = document.querySelectorAll("label").find((x) => text(x) === label), n = l && document.querySelectorAll("input").find((x) => x.attrs.id === l.attrs.for); if (!n) throw new Error(`no field ${label}\npage: ${text()}`); n.value = v; n.dispatchEvent({ type: "input", bubbles: true }); await pass(20); };
export const calls = [], busy = { n: 0 };
/** Opens the shipped page. `server(method, path, body)` returns [status, json] or throws for a lost connection. */
export async function open(dist, url, server, now = RealDate.now()) {
  clock = now; const g = globalThis;
  g.Date = class extends RealDate { constructor(...a) { super(...(a.length ? a : [clock])); } static now() { return clock; } };
  g.setTimeout = (f, ms, ...a) => add(f, ms, 0, a); g.setInterval = (f, ms, ...a) => add(f, ms, ms, a); g.clearTimeout = g.clearInterval = (id) => timers.delete(id); g.requestAnimationFrame = (f) => add(() => f(clock), 16, 0, []); g.cancelAnimationFrame = g.clearTimeout;
  for (const k of ["on", "addEventListener", "removeEventListener", "dispatchEvent"]) g[k] = Target.prototype[k].bind(g); g.window = g.self = g.top = g;
  Object.assign(g, { Node, Element, HTMLElement: Element, HTMLIFrameElement: class {}, HTMLInputElement: class {}, SVGElement: Element, innerWidth: 390, innerHeight: 800, devicePixelRatio: 1, scrollTo() {}, scrollY: 0, isSecureContext: true, matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} }), getComputedStyle: () => loose(), getSelection: () => null, ResizeObserver: class { observe() {} disconnect() {} unobserve() {} }, IntersectionObserver: class { observe() {} disconnect() {} unobserve() {} }, MutationObserver: class { observe() {} disconnect() {} }, confirm: () => true, localStorage: { getItem: () => null, setItem() {}, removeItem() {} }, Image: class {}, Path2D: class { constructor() { return loose({ moveTo() {}, lineTo() {}, bezierCurveTo() {}, quadraticCurveTo() {}, closePath() {}, arc() {}, addPath() {} }); } } });
  const doc = new Element("#document"); doc.nodeType = 9; Object.assign(doc, { defaultView: g, oninput: null, cookie: "pa_v7_csrf=x", hidden: false, visibilityState: "visible", readyState: "complete", fonts: { ready: Promise.resolve() }, createElement: (n) => new Element(n), createElementNS: (ns, n) => Object.assign(new Element(n), { namespaceURI: ns }), createTextNode: (v) => Object.assign(new Node("#text", 3), { nodeValue: String(v) }), createComment: (v) => Object.assign(new Node("#comment", 8), { nodeValue: v }), createDocumentFragment: () => new Element("#fragment"), getElementById: (id) => doc.all().find((n) => n.attrs.id === id) ?? null }); g.document = doc;
  const html = new Element("html"), root = new Element("div"); doc.documentElement = html; doc.head = new Element("head"); doc.body = new Element("body"); doc.activeElement = doc.body; doc.appendChild(html); html.appendChild(doc.head); html.appendChild(doc.body); root.setAttribute("id", "root"); doc.body.appendChild(root);
  let here = new URL(url, "https://pa.test"); const stack = [[here, null]]; g.origin = here.origin;
  const go = (s, u, rep) => { here = new URL(u ?? here, here); rep ? (stack[stack.length - 1] = [here, s]) : stack.push([here, s]); };
  Object.defineProperty(g, "location", { configurable: true, value: new Proxy({}, { get: (_, k) => (k === "assign" || k === "replace" ? (u) => go(null, u) : k === "reload" ? () => {} : k === "toString" ? () => here.href : here[k]) }) });
  g.history = { get state() { return stack.at(-1)[1]; }, get length() { return stack.length; }, pushState: (s, _, u) => go(s, u), replaceState: (s, _, u) => go(s, u, true), go() {}, back() {} };
  Object.defineProperty(g, "navigator", { configurable: true, value: { userAgent: "Mozilla/5.0 (Linux; Android 15) Chrome/140.0 Mobile", platform: "Linux armv8l", maxTouchPoints: 5, onLine: true, language: "en" } });
  g.fetch = async (u, o = {}) => { const p = new URL(u, here), body = o.body ? JSON.parse(o.body) : undefined; calls.push([o.method || "GET", p.pathname + p.search, body]); await tick(); busy.n++; let status, json; try { [status, json] = await server(o.method || "GET", p.pathname, body, p.searchParams); } finally { busy.n--; } return { ok: status < 400, status, headers: { get: () => "application/json" }, json: async () => structuredClone(json), text: async () => JSON.stringify(json) }; };
  const entry = readdirSync(dist + "/assets").find((n) => /^index-.*\.js$/.test(n));
  await import(pathToFileURL(`${dist}/assets/${entry}`)); for (let i = 0; i < 20; i++) await tick(); await pass(20);
}
export const path = () => location.pathname + location.search;
"""

# What a healthy server says to a signed-in person with one profile. A test replaces single answers.
SITE = r"""
import * as b from "./browser.mjs";
import vm from "node:vm";
import { readFileSync } from "node:fs";
const given = JSON.parse(readFileSync("given.json", "utf8")), DIST = given.dist;
process.on("unhandledRejection", () => {});
const say = (x) => { console.log(JSON.stringify(x)); process.exit(0); };
const lost = () => { throw new TypeError("Failed to fetch"); };
const seen = () => b.text(document.querySelector("main") ?? document.body), toast = () => b.text(document.querySelector(".toasts") ?? document.createElement("p"));
const user = { id: "u1", email: "ada@example.com", username: "ada", display_name: "Ada", role: "user", is_verified: true, is_suspended: false, timezone: "UTC", created_at: "", last_login_at: null };
const home = { id: "p1", name: "Home", is_active: true, latitude: 41.05, longitude: 28.95, radius_km: 15, min_alt_ft: null, max_alt_ft: null, min_elevation_deg: null, notifications_enabled: true, filter: { selected_categories: ["All Aircraft"], custom_aircraft: [], disabled_types: [] }, rules: {}, location_mode: "fixed", location_interval_minutes: 5 };
const healthy = {
  "/api/v7/auth/config": { version: "8", needs_initial_owner_setup: false, public_signups_enabled: true, require_email_verification: true, invite_only_mode: false, maintenance_mode: false, maintenance_message: "", read_only_lockdown: false, exposure_mode: "public", authenticated: true },
  "/api/v7/auth/me": { user, connected_push_devices: 1, paired_nodes: 0 }, "/api/v7/me/onboarding": { needs_onboarding: false },
  "/api/v7/me/profiles": { profiles: [home], available_categories: ["Military"], category_catalog: [] },
  "/api/v7/me/next60": () => [200, { generated_at: new Date().toISOString(), profile: { id: "p1", name: "Home", latitude: 41.05, longitude: 28.95, radius_km: 15 }, rows: [], count: 0 }],
  "/api/v7/me/passes": { items: [] },
};
const serve = (extra = {}) => { const all = { ...healthy, ...extra }; return async (m, p, body, q) => { const a = all[`${m} ${p}`] ?? all[p]; return typeof a === "function" ? a(body, q) : a ? [200, a] : [404, { detail: "Not found" }]; }; };
"""


def page(tmp_path, steps: str, **given):
    """Runs `steps` in the shipped page and returns what they `say`."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is needed to run the page")
    (tmp_path / "browser.mjs").write_text(BROWSER)
    (tmp_path / "given.json").write_text(json.dumps({"dist": str(STATIC_DIST_DIR), **given}))
    (tmp_path / "steps.mjs").write_text(SITE + steps)
    run = subprocess.run([node, "steps.mjs"], cwd=tmp_path, capture_output=True, text=True, timeout=90)
    assert run.returncode == 0 and run.stdout, f"the page could not be driven\n{run.stdout[-1500:]}\n{run.stderr[-3000:]}"
    return json.loads(run.stdout.splitlines()[-1])


PHONE = r"""
// The phone: the service worker gets the message at `now` and hands over the address it opens when tapped.
let now = given.message.timestamp_ms; const RealDate = Date;
const heard = {}, notes = [], posted = []; let opened;
const sw = { addEventListener: (t, f) => { heard[t] = f; }, skipWaiting() {}, location: { origin: "https://pa.test" }, registration: { showNotification: async (title, o) => { notes.push(o); } }, clients: { matchAll: async () => [], openWindow: async (u) => { opened = u; } } };
vm.runInNewContext(readFileSync(DIST + "/sw.js", "utf8"), { self: sw, URL, URLSearchParams, Date: class extends RealDate { static now() { return now; } }, fetch: async (u, o = {}) => { posted.push([o.method || "GET", String(u)]); return { ok: true, status: 200, json: async () => ({}) }; } });
const fire = async (t, e) => { const jobs = []; heard[t]({ ...e, waitUntil: (p) => jobs.push(p) }); await Promise.all(jobs); };
await fire("push", { data: { json: () => given.message } });
const tap = (action = "") => fire("notificationclick", { action, notification: { data: notes[0].data, close() {} } });
"""


async def test_interface_10_countdown_of_an_alert_opened_later_is_right(web, tmp_path, monkeypatch):
    """The link only carries "240 seconds from now", and "now" becomes the moment somebody taps it."""
    message = await _alert(web, monkeypatch, 240.0)
    text = page(tmp_path, PHONE + r"""
now += 180_000; await tap();
const fresh = { "/api/v7/me/plane-info": { plane: { callsign: "THY1AB", icao_hex: "4BB0E6", aircraft_type: "A359", eta_seconds: 60, cpa_km: 2.4 } } };
await b.open(DIST, opened, serve(fresh), now); await b.until(() => document.querySelector(".pi-eta"), "plane details"); await b.pass(300);
say(b.text(document.querySelector(".pi-eta")));
""", message=message)
    assert not re.search(r"\b[2-9] min", text), f"one minute before the plane passes the page says {text!r}"


def test_interface_11_height_typed_with_a_thousands_comma_is_not_cut_to_ten_feet(tmp_path):
    saved = page(tmp_path, r"""
const saved = [];
await b.open(DIST, "/app", serve({ "PATCH /api/v7/me/profiles/p1": (body) => { saved.push(body.max_alt_ft); return [200, { profile: { ...home, ...body } }]; } }));
await b.until(() => b.find("Refresh"), "overview"); await b.click(b.find("Profiles")); await b.until(() => b.text().includes("Highest height"), "profile form");
await b.type("Highest height", "10,000"); await b.click(b.find("Save changes")); await b.pass(100);
say(saved);
""")
    assert saved in ([], [10000]), f"10,000 ft was stored as {saved[0]} ft, so nearly every aircraft is filtered out"


def test_interface_12_failed_load_is_not_shown_as_no_profile(tmp_path):
    text = page(tmp_path, r"""
await b.open(DIST, "/app", serve({ "/api/v7/me/next60": lost, "/api/v7/me/passes": lost }));
await b.until(() => b.text().includes("cannot be reached"), "error message"); say(seen());
""")
    assert "No active profile" not in text and "Add a place" not in text, text


def test_interface_13_short_outage_does_not_send_a_signed_in_person_to_the_sign_in_page(tmp_path):
    where = page(tmp_path, r"""
let down = true; const flaky = (p) => () => (down ? [502, {}] : [200, healthy[p]]);
await b.open(DIST, "/app?tab=profiles", serve({ "/api/v7/auth/config": flaky("/api/v7/auth/config"), "/api/v7/auth/me": flaky("/api/v7/auth/me") }));
await b.pass(500); const during = b.path(); down = false; await b.pass(60_000);
say([during, b.path(), b.text().slice(0, 300)]);
""")
    assert not where[0].startswith("/auth"), where


async def test_interface_14_not_helpful_button_reaches_the_server(web, tmp_path, monkeypatch):
    message = await _alert(web, monkeypatch, 240.0)
    if "not_helpful" not in {a["action"] for a in message["actions"]}:
        return  # not offering it is fine too
    sent = page(tmp_path, PHONE + r"""
posted.length = 0; await tap("not_helpful");
if (opened) { await b.open(DIST, opened, serve(), now); await b.until(() => b.find("Refresh"), "overview"); await b.pass(500); }
say([...posted, ...b.calls].filter(([m]) => m !== "GET").map((c) => c.slice(0, 2)));
""", message=message)
    assert sent, "the button only opens the page, and the answer is thrown away"


def test_interface_15_summary_that_reached_nobody_is_not_called_sent(web, tmp_path):
    _home(web)
    web.patch("/api/v7/me/daily-summary", json={"enabled": True, "deliver_push": True, "deliver_email": True}).raise_for_status()
    answer = web.post("/api/v7/me/daily-summary/preview", json={"deliver": True})
    result = answer.json().get("summary") or {}
    assert "sent" not in {result.get("push_status"), result.get("email_status")}, "nothing could be sent in this test"
    toast = page(tmp_path, r"""
const sum = { settings: { enabled: true, send_local_time: "08:00", timezone: "UTC", deliver_push: true, deliver_email: true, max_planes: 10, include_ai_narrative: false, last_sent_local_date: null } };
const rar = { rarity: { preset: "rare_and_first_time", min_rarity_score: 60, categories: [], always_rare_types: [], always_rare_prefixes: [], ignore_types: [], novelty_window_days: 30 }, available_categories: [] };
await b.open(DIST, "/app", serve({ "/api/v7/me/rarity": rar, "/api/v7/me/daily-summary": sum, "/api/v7/me/daily-summary/history": { items: [] }, "/api/v7/me/daily-summary/preview": () => given.answer }));
await b.until(() => b.find("Refresh"), "overview"); await b.click(b.find("Rarity")); await b.until(() => b.find("Send it now"), "summary page");
await b.click(b.find("Send it now")); await b.until(() => toast(), "an answer"); say(toast());
""", answer=[answer.status_code, answer.json()])
    assert "sent" not in toast.lower(), f"neither push nor email went out, and the page says {toast!r}"


def test_interface_16_profiles_page_opened_directly_does_not_start_with_an_error(tmp_path):
    text = page(tmp_path, r"""
await b.open(DIST, "/app?tab=profiles", serve({ "/api/v7/me/profiles": () => new Promise(() => {}) }));
await b.until(() => b.calls.some((c) => c[1] === "/api/v7/me/profiles"), "profiles requested"); await b.pass(500); say(seen());
""")
    assert "did not load" not in text, f"the list is still loading, but the page says {text!r}"


def test_interface_17_ai_profile_without_a_place_is_not_put_in_the_atlantic(web):
    draft = web.post("/api/v7/me/profiles/ai-draft", json={"prompt": "Only A380 and B747", "profile_name": "Giants", "use_remote_ai": False}).json()
    assert draft["status"] == "ready", draft
    web.post("/api/v7/me/profiles/ai-apply", json={"draft": draft["draft"], "activate": True})
    places = [(p["latitude"], p["longitude"]) for p in web.get("/api/v7/me/profiles").json()["profiles"] if p["is_active"]]
    assert (0.0, 0.0) not in places, "the new profile is switched on and watches the sea south of Ghana"


async def test_interface_18_plane_on_its_way_is_not_listed_as_just_passed(web, monkeypatch):
    await _alert(web, monkeypatch, 240.0)
    passed = web.get("/api/v7/me/passes?limit=25&max_age_minutes=20").json()["items"]
    early = [p["callsign"] for p in passed if datetime.fromisoformat(p["spotted_at_utc"].replace("Z", "+00:00")) <= datetime.now(timezone.utc)]
    assert early == [], "the page lists this under Just passed, although it arrives in four minutes"


def test_interface_22_running_setup_again_keeps_what_was_not_touched(tmp_path):
    """The setup starts from "Heavies and cargo" and a switched-on summary, whatever the person has now."""
    sent = page(tmp_path, r"""
const sent = {}, keep = (k) => (body) => { sent[k] = body; return [200, { profile: { ...home, ...body }, settings: body }]; };
await b.open(DIST, "/app", serve({ "PATCH /api/v7/me/profiles/p1": keep("profile"), "PATCH /api/v7/me/daily-summary": keep("summary"), "PATCH /api/v7/me/onboarding": {} }));
await b.until(() => b.find("Refresh"), "overview"); await b.click(b.find("Run setup again")); await b.until(() => document.querySelector(".su-view"), "setup");
const view = document.querySelector(".su-view"); view.clientHeight = 700; view.scrollHeight = 2800;
document.querySelectorAll("section").filter((s) => s.closest(".su-track")).forEach((s, i) => { s.offsetTop = i * 700; s.offsetHeight = 700; });
view.scrollTo = ({ top }) => { view.scrollTop = top; view.dispatchEvent({ type: "scroll" }); };
for (const label of ["Next", "Next", "Next", "Start watching"]) { await b.until(() => b.find(label), label); await b.click(b.find(label)); await b.pass(500); }
await b.until(() => sent.profile && !document.querySelector(".su-view"), "saved"); say(sent);
""")
    chosen = sent["profile"].get("filter", {}).get("selected_categories", ["All Aircraft"])
    assert chosen == ["All Aircraft"], f"the profile watched every aircraft and is now cut down to {chosen}"
    assert not (sent.get("summary") or {}).get("enabled"), "a daily summary that was off is switched on"


async def test_interface_23_second_person_on_the_same_browser_can_turn_on_alerts(web, tmp_path):
    """A browser has one push address per site, and it stays bound to whoever signed in here first."""
    now = utc_now_iso()
    v7_db.execute("INSERT INTO users (id, email, username, password_hash, role, created_at, updated_at) VALUES ('u0', 'bob@example.com', 'bob', 'x', 'user', ?, ?)", (now, now))
    v7_db.execute("INSERT INTO push_subscriptions (id, user_id, device_label, platform, browser, endpoint, p256dh, auth, is_active, fail_count, last_error, created_at, updated_at)"
                  " VALUES ('s0', 'u0', 'Phone', 'android', 'chrome', ?, ?, ?, 1, 0, '', ?, ?)", (NOWHERE + "shared", KEYS["p256dh"], KEYS["auth"], now, now))
    answers = {}
    for address in ("shared", "fresh"):
        answer = web.post("/api/v7/push/subscribe", json={"endpoint": NOWHERE + address, "keys": KEYS})
        answers[NOWHERE + address] = [answer.status_code, answer.json()]
    result = page(tmp_path, r"""
const answers = [], home0 = given.nowhere + "shared"; let current;
const make = (endpoint) => ({ endpoint, options: { applicationServerKey: null }, toJSON: () => ({ endpoint, keys: given.keys }), unsubscribe: async () => { current = null; return true; } });
current = make(home0);
const reg = { pushManager: { getSubscription: async () => current, subscribe: async () => (current = make(given.nowhere + "fresh")) }, update: async () => {}, addEventListener() {} };
await b.open(DIST, "/app", serve({ "/api/v7/me/telegram": { linked: false }, "/api/v7/push/vapid-public-key": { public_key: "AQID" }, "/api/v7/push/status": { subscriptions: [], active_count: 0, by_platform: {}, recent_deliveries: [] },
  "POST /api/v7/push/subscribe": (body) => { const a = given.answers[body.endpoint]; answers.push(a[0]); return a; } }));
globalThis.PushManager = class {}; globalThis.Notification = { permission: "granted", requestPermission: async () => "granted" };
navigator.serviceWorker = { register: async () => reg, ready: Promise.resolve(reg), addEventListener() {}, removeEventListener() {}, getRegistration: async () => reg };
await b.until(() => b.find("Refresh"), "overview"); await b.click(b.find("Run setup again")); await b.until(() => b.find("Turn on notifications"), "setup"); await b.click(b.find("Turn on notifications"));
await b.until(() => answers.length && (b.text().includes("Notifications are on") || document.querySelector(".su-foot [role=alert], .su-foot .note")), "an answer"); await b.pass(300);
say({ answers, on: b.text().includes("Notifications are on"), said: b.text(document.querySelector(".su-foot")) });
""", answers=answers, keys=KEYS, nowhere=NOWHERE)
    assert result["on"], f"alerts cannot be turned on in this browser any more: {result}"


def test_interface_24_front_page_words_do_not_run_together():
    """"API", "Telegram bot", "GitHub" and "Sign in" stand in the footer with nothing between them; so do station and owner."""
    css = "".join(f.read_text() for f in (STATIC_DIST_DIR / "assets").glob("*.css"))
    rules = [(sel, body) for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css) if ":hover" not in sel]
    apart = {name: any(name in sel and re.search(r"gap|margin|padding|display:(block|grid)", body) for sel, body in rules) for name in ("foot-row", "st-name", "st-sub")}
    assert apart["foot-row"], "nothing keeps the footer links apart"
    assert apart["st-name"] or apart["st-sub"], "nothing keeps a station's name and its owner apart"
