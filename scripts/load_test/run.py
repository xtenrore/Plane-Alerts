"""Load and stress tests for the app in a checkout. Start it with run.sh, which cuts it off from the network.

Minute 0 is when the first person signs up. Examples (minutes on the left of each colon):
  --waves 0:100,6:200,12:400     total users over time
  --spike 10:120:25              from minute 10, for 120 s, 25 extra visitors a second
  --faults "4:*=down;6:"         the internet is gone from minute 4 to 6; also host=hang|slow|429|503|403
  --kill 8,14                    the app is killed without warning and started again 5 s later
  --lock 9:20                    another program holds both databases for 20 s
  --fill-disk 16:18              the data disk is full (use run.sh --tmpfs SIZE)
Writes result.json, one row per stretch between events, plus the raw evidence, to --out.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
from collections import Counter, defaultdict
import json
import math
import os
from pathlib import Path
import random
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time

HERE = Path(__file__).resolve().parent
REPO = Path(os.environ.get("LOAD_TEST_REPO") or HERE.parents[1])
sys.path[:0] = [str(HERE), str(REPO)]

import httpx  # noqa: E402

import world as sky  # noqa: E402

SIM, APP = "http://127.0.0.1:18990", "http://127.0.0.1:18991"
AIRPORTS = REPO / "data/aviation/compiled/global_airports.sqlite3"
SHARED: httpx.AsyncHTTPTransport | None = None


def pct(values, p):
    v = sorted(values)
    return round(v[min(len(v) - 1, int(p * len(v)))], 3) if v else None


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def client(ip: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=APP, timeout=30, transport=SHARED, headers={"cf-connecting-ip": ip, "user-agent": "Mozilla/5.0 (Linux; Android 15) Chrome/140 LoadTest"})


class User:
    def __init__(self, n: int, area: sky.Area, rng: random.Random) -> None:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        self.n, self.area, self.name = n, area, f"loaduser{n:04d}"
        self.lat, self.lon = sky.move(area.lat, area.lon, rng.uniform(0, 360), rng.uniform(4000, 28_000))
        self.radius = rng.choice((10.0, 15.0, 15.0, 20.0))
        self.key, self.auth = ec.generate_private_key(ec.SECP256R1()), os.urandom(16)
        self.pub = b64(self.key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))
        self.http = client(f"81.{n // 250 + 1}.{n % 250 + 1}.9")
        self.ready_at: float | None = None
        self.code_sent = True

    async def join(self, book: "Book") -> None:
        async def call(label, method, url, **kw):
            for _ in range(12):  # "come back in N seconds": the page waits and tries again by itself
                r = await book.call(self.http, "signup:" + label, method, url, **kw)
                if r is None or r.status_code != 503:
                    break
                await asyncio.sleep(float(r.headers.get("retry-after", 5)))
            if r is None or r.status_code >= 400:
                raise RuntimeError(f"{label}: {'no answer' if r is None else f'{r.status_code} {r.text[:160]}'}")
            return r.json()
        mail = f"{self.name}@example.com"
        if "x-csrf-token" in self.http.headers:  # signed in already, only the last steps failed
            return await self.finish(call)
        d = await call("register", "POST", "/api/v7/auth/register", json={"email": mail, "username": self.name, "password": "Load-Test-9173-plane", "display_name": self.name, "timezone": "UTC"})
        if d["status"] == "verification_required":
            self.code_sent = (d.get("email_delivery") or {}).get("status") == "sent"
            d = await call("verify", "POST", "/api/v7/auth/verify-email", json={"email": mail, "code": d["dev_verification_code"]})
        self.http.headers["x-csrf-token"] = d["csrf_token"]
        await self.finish(call)

    async def finish(self, call) -> None:
        await call("place", "POST", "/api/v7/me/profiles", json={"name": "Test place", "latitude": self.lat, "longitude": self.lon, "radius_km": self.radius})
        await call("push", "POST", "/api/v7/push/subscribe", json={"endpoint": f"https://push.sim.test/send/{self.name}", "keys": {"p256dh": self.pub, "auth": b64(self.auth)}, "device_label": "Load test", "platform": "android", "browser": "Chrome"})
        self.ready_at = time.time()


class Book:
    """Every website request: what, when, how long, answer."""

    def __init__(self) -> None:
        self.rows: list[tuple[str, float, float, int]] = []

    async def call(self, http, label, method, url, **kw):
        t, c = time.time(), time.perf_counter()
        try:
            r = await http.request(method, url, **kw)
            self.rows.append((label, t, time.perf_counter() - c, r.status_code))
            return r
        except httpx.HTTPError:
            self.rows.append((label, t, time.perf_counter() - c, 0))
            return None

    def summary(self, lo: float, hi: float) -> dict:
        groups = defaultdict(list)
        for r in self.rows:
            if lo <= r[1] < hi:
                groups[r[0]].append(r)
        return {k: {"n": len(v), "p50": pct([r[2] for r in v], .5), "p95": pct([r[2] for r in v], .95), "max": pct([r[2] for r in v], 1),
                    "failed": sum(r[3] == 0 or r[3] >= 400 for r in v), "answers": dict(Counter(r[3] for r in v if r[3] == 0 or r[3] >= 400))} for k, v in sorted(groups.items())}


async def online(user: User, book: Book, rng: random.Random) -> None:
    """A signed-in person with the overview open: the same calls, at the same pace, as the real page."""
    await asyncio.sleep(rng.uniform(0, 30))
    for url in ("/app", "/api/v7/auth/me", "/api/v7/me/profiles"):
        await book.call(user.http, "page" if url == "/app" else "account", "GET", url)
    while True:
        await asyncio.gather(book.call(user.http, "next60", "GET", "/api/v7/me/next60"), book.call(user.http, "passes", "GET", "/api/v7/me/passes?limit=25&max_age_minutes=20"))
        await asyncio.sleep(30)


async def visit(n: int, place: User, book: Book, files: list[str]) -> None:
    """Someone new opens the front page, and some of them try the live demo and the forecast on it."""
    http = client(f"92.{n // 62500 % 250}.{n // 250 % 250}.{n % 250}")
    await book.call(http, "page", "GET", "/")
    await asyncio.gather(*(book.call(http, "file", "GET", f) for f in files), book.call(http, "public:config", "GET", "/api/v7/auth/config"),
                         book.call(http, "public:leaderboard", "GET", "/api/v7/leaderboard?sort=passes&limit=60"), book.call(http, "public:visibility", "GET", "/api/v1/visibility?lat=0&lon=0"))
    if n % 3 == 0:
        await book.call(http, "public:overhead", "GET", f"/api/v1/overhead?lat={place.lat:.2f}&lon={place.lon:.2f}&radius_km=50")
    if n % 12 == 0:
        await book.call(http, "public:next60", "GET", f"/api/v1/next60?lat={place.lat:.2f}&lon={place.lon:.2f}&radius_km=15")


def usage(pid: int) -> dict:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        status = dict(line.split(":", 1) for line in Path(f"/proc/{pid}/status").read_text().splitlines() if ":" in line)
        return {"cpu_s": (int(stat[11]) + int(stat[12])) / os.sysconf("SC_CLK_TCK"), "rss_mb": int(status["VmRSS"].split()[0]) // 1024, "threads": int(status["Threads"]), "files": len(os.listdir(f"/proc/{pid}/fd"))}
    except (OSError, KeyError):
        return {}


def folder_mb(p: Path) -> float:
    total = 0
    for f in p.rglob("*"):
        try:
            total += f.stat().st_blocks * 512 if f.is_file() else 0
        except OSError:
            pass
    return round(total / 1e6, 1)


def pick_areas(style: str, users: int, count: int, seed: int) -> list[int]:
    """Area number for each user. 'even' deals them out; 'growth' is how places really fill up: every new
    user has a shrinking chance of being the first in their city, and big cities get more people."""
    if style == "even":
        return [n % count for n in range(users)]
    rng, out, known = random.Random(seed), [], 0
    for n in range(users):
        want = min(count, max(1, round(3 * math.sqrt(n + 1))))
        if want > known:
            out.append(known)
            known += 1
        else:
            out.append(min(known - 1, int(rng.paretovariate(1.1)) - 1))
    return out


async def main() -> None:
    global SHARED
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--data", type=Path, required=True)
    ap.add_argument("--waves", default="0:100")
    ap.add_argument("--join-seconds", type=float, default=90, help="how long each wave takes to sign up")
    ap.add_argument("--minutes", type=float, default=15)
    ap.add_argument("--areas", type=int, default=30)
    ap.add_argument("--spread", choices=("even", "growth"), default="even")
    ap.add_argument("--only-user", type=int, help="reference run: sign up just this one of the planned users")
    ap.add_argument("--background", type=int, default=110)
    ap.add_argument("--seed", type=int, default=1224)
    ap.add_argument("--online", type=float, default=0.2, help="share of users with the site open")
    ap.add_argument("--visitors", type=float, default=0.2, help="new visitors a second")
    ap.add_argument("--spike", default="")
    ap.add_argument("--refused", default="api.airplanes.live,api.adsb.one")
    ap.add_argument("--faults", default="")
    ap.add_argument("--kill", default="")
    ap.add_argument("--lock", default="")
    ap.add_argument("--fill-disk", default="")
    ap.add_argument("--env", action="append", default=[], help="extra NAME=VALUE for the app")
    ap.add_argument("--keep-data", action="store_true")
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    a.data.mkdir(parents=True, exist_ok=True)
    SHARED = httpx.AsyncHTTPTransport(limits=httpx.Limits(max_connections=2000, max_keepalive_connections=400))

    waves = [(float(m) * 60, int(n)) for m, n in (w.split(":") for w in a.waves.split(","))]
    rng = random.Random(a.seed)
    area_list = sky.areas(AIRPORTS, a.areas, a.seed)
    where = pick_areas(a.spread, waves[-1][1], a.areas, a.seed)
    planned = [User(n, area_list[where[n]], rng) for n in range(waves[-1][1])]
    if a.only_user is not None:
        planned = [planned[a.only_user]]
        waves = [(0.0, 1)]
    w = sky.World(area_list, a.seed, a.background)
    t0 = time.time()
    sim = subprocess.Popen([sys.executable, str(HERE / "fake_server.py"), "--port", "18990", "--db", str(AIRPORTS), "--areas", str(a.areas), "--seed", str(a.seed),
                            "--background", str(a.background), "--t0", repr(t0), "--refused", a.refused], stdout=open(a.out / "sim.log", "w"), stderr=subprocess.STDOUT)
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG")} | {
        "LOAD_TEST_SIM_URL": SIM, "LOAD_TEST_CYCLES": str(a.out / "cycles.jsonl"), "PYTHONPATH": f"{HERE}:{REPO}", "PYTHONDONTWRITEBYTECODE": "1",
        "PLANE_ALERTS_COMMUNITY_SELF_HOST": "true", "DATABASE_BACKEND": "sqlite", "SQLITE_PATH": str(a.data / "planealerts.db"), "V7_SQLITE_PATH": str(a.data / "v7.db"),
        "PLANE_ALERTS_DATA_DIR": str(a.data), "NOTIFICATION_TELEMETRY_DB_PATH": str(a.data / "notifications.db"), "PREDICTION_LAB_ROOT": str(a.data / "prediction_lab"),
        "ROUTE_ORACLE_LOCAL_DIR": str(a.data / "route_oracle"), "PREDICTION_LAB_MAX_GB": "20", "V7_EXPOSURE_MODE": "hosted", "V7_DEV_RETURN_VERIFICATION_CODE": "1",
        "RESEND_API_KEY": "load-test-not-a-key", "TELEMETRY_ENABLED": "false", "PLANE_ALERTS_AUTO_UPDATE": "false", "POLL_INTERVAL_SECONDS": "5", "SENTINEL_POLL_INTERVAL_SECONDS": "30",
        "SENTINEL_RADIUS_NM": "90", "PLANE_DIAGNOSTICS_V6_MAX_RECORDS": "16384", "PLANE_SHADOW_EVALUATION_ENABLED": "true", "PLANE_SHADOW_V46_LINEAR_ENABLED": "true",
        "PLANE_SHADOW_V46_TURN_ENABLED": "true", "V7_COOKIE_SECURE": "never", "LOG_LEVEL": "INFO", **dict(e.split("=", 1) for e in a.env)}

    def start_app() -> subprocess.Popen:
        return subprocess.Popen([sys.executable, "-m", "uvicorn", "app_under_test:app", "--host", "127.0.0.1", "--port", "18991", "--no-access-log"],
                                cwd=a.data, env=env, stdout=open(a.out / "app.log", "a"), stderr=subprocess.STDOUT)

    async def healthy(limit_s: float) -> float | None:
        began = time.time()
        async with httpx.AsyncClient(base_url=APP, timeout=5) as probe:
            while time.time() - began < limit_s:
                try:
                    if (await probe.get("/health")).status_code == 200:
                        return round(time.time() - began, 1)
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.25)
        return None

    ctl = httpx.AsyncClient(base_url=SIM, timeout=60)
    app = start_app()
    book, samples, events, failures, tasks, own_lag = Book(), [], [], [], set(), []
    marks: list[tuple[float, str]] = []

    def note(text: str, mark: str = "") -> None:
        events.append([round(time.time() - t0, 1), text])
        if mark:
            marks.append((time.time(), mark))
        print(f"[{time.time() - t0:7.1f}s] {text}", flush=True)

    def spawn(coro) -> None:
        t = asyncio.create_task(coro)
        tasks.add(t)
        t.add_done_callback(tasks.discard)

    async def lag_watch() -> None:
        while True:
            due = time.monotonic() + 0.1
            await asyncio.sleep(0.1)
            own_lag.append(time.monotonic() - due)

    died: list[str] = []
    try:
        up = await healthy(150)
        if up is None:
            raise SystemExit(f"app did not start; see {a.out / 'app.log'}")
        note(f"app is up after {up} s")
        index = (await httpx.AsyncClient(base_url=APP).get("/")).text
        files = [p for p in {m.split('"')[1] for m in index.split() if m.startswith(('src="/assets/', 'href="/assets/'))}]
        begin = time.time()
        spawn(lag_watch())

        async def join(u: User, delay: float) -> None:
            await asyncio.sleep(delay)
            for attempt in range(3):  # people try again when a page fails
                try:
                    await u.join(book)
                    break
                except Exception as exc:
                    if attempt == 2 or "409" in str(exc):
                        failures.append(f"{u.name}: {exc}")
                        return
                    await asyncio.sleep(10)
            if u.n % max(1, round(1 / a.online)) == 0:
                spawn(online(u, book, rng))

        async def visitors(rate: float, until: float) -> None:
            n = rng.randrange(10**6)
            while time.time() < until:
                n += 1
                spawn(visit(n, rng.choice(planned), book, files))
                await asyncio.sleep(rng.expovariate(rate))

        async def kill_and_restart() -> None:
            nonlocal app
            app.kill()
            app.wait()
            note("app killed without warning", "after a crash")
            await asyncio.sleep(5)  # systemd's RestartSec
            app = start_app()
            rounds = len((a.out / "cycles.jsonl").read_text().splitlines())
            back = await healthy(150)
            while time.time() - marks[-1][0] < 240 and len((a.out / "cycles.jsonl").read_text().splitlines()) <= rounds:
                await asyncio.sleep(0.5)
            note(f"website back after {back} s, first alert round finished {time.time() - marks[-1][0]:.1f} s after the crash")

        def hold(path: Path, seconds: float) -> None:
            conn = sqlite3.connect(path, timeout=30, isolation_level=None)
            conn.execute("BEGIN IMMEDIATE")
            time.sleep(seconds)
            conn.execute("ROLLBACK")
            conn.close()

        plan: list[tuple[float, str, object]] = []
        previous = 0
        for i, (at, total) in enumerate(waves):
            plan.append((at, "wave", (previous, total)))
            previous = total
        for x in filter(None, a.faults.split(";")):
            at, what = x.split(":", 1)
            plan.append((float(at) * 60, "fault", dict(p.split("=") for p in what.split(",") if p)))
        for x in filter(None, a.spike.split(",")):
            at, seconds, rate = x.split(":")
            plan += [(float(at) * 60, "spike", (float(seconds), float(rate))), (float(at) * 60 + float(seconds), "calm", None)]
        plan += [(float(x) * 60, "kill", None) for x in filter(None, a.kill.split(","))]
        for x in filter(None, a.lock.split(",")):
            plan.append((float(x.split(":")[0]) * 60, "lock", float(x.split(":")[1])))
        if a.fill_disk:
            at, until = a.fill_disk.split(":")
            plan += [(float(at) * 60, "fill", None), (float(until) * 60, "free", None)]
        plan.sort(key=lambda p: p[0])
        spawn(visitors(a.visitors, begin + a.minutes * 60)) if a.visitors else None
        blob, next_sample, restarting = a.data / "FILL", 0.0, None
        while time.time() - begin < a.minutes * 60:
            now = time.time() - begin
            while plan and now >= plan[0][0]:
                _, what, arg = plan.pop(0)
                if what == "wave":
                    batch = planned[arg[0]:arg[1]]
                    note(f"{len(batch)} people start signing up", f"{arg[1]} users")
                    for i, u in enumerate(batch):
                        spawn(join(u, i * a.join_seconds / max(1, len(batch))))
                elif what == "fault":
                    await ctl.post("/__fault", json=arg)
                    note(f"faults now {arg or 'none'}", " ".join(f"{k} {v}" for k, v in arg.items()) or "after the fault")
                elif what == "spike":
                    note(f"{arg[1]:g} extra visitors a second for {arg[0]:g} s", f"rush of {arg[1]:g} visitors/s")
                    spawn(visitors(arg[1], time.time() + arg[0]))
                elif what == "calm":
                    note("rush over", "after the rush")
                elif what == "kill":
                    restarting = asyncio.create_task(kill_and_restart())
                elif what == "lock":
                    note(f"both databases held by another program for {arg:g} s", f"databases held {arg:g} s")
                    for name in ("planealerts.db", "v7.db"):
                        threading.Thread(target=hold, args=(a.data / name, arg), daemon=True).start()
                elif what == "fill":
                    with open(blob, "wb", buffering=0) as f:
                        try:
                            while True:
                                f.write(b"\0" * 1_000_000)
                        except OSError:
                            pass
                    note("data disk is full", "disk full")
                elif what == "free":
                    blob.unlink()
                    note("data disk has room again", "after the full disk")
            if (restarting is None or restarting.done()) and app.poll() is not None:
                died.append(f"{now:.0f} s: exit {app.returncode}")
                note(f"APP DIED BY ITSELF with {app.returncode}; starting it again", "after dying by itself")
                await asyncio.sleep(5)
                app = start_app()
            if now >= next_sample:
                next_sample += 15
                samples.append({"at": time.time(), "pid": app.pid, **usage(app.pid), "data_mb": folder_mb(a.data)})
            await asyncio.sleep(0.25)
        end = time.time()
        if restarting:
            await restarting
        for t in list(tasks):
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        async with httpx.AsyncClient(base_url=APP, timeout=30) as probe:
            try:
                health = (await probe.get("/health")).json()
            except Exception as exc:
                health = {"error": repr(exc)}
        stats, messages, sim_lag = (await ctl.get("/__stats")).json(), (await ctl.get("/__messages")).json(), (await ctl.get("/__lag")).json()
    finally:
        stop_s = None
        if app.poll() is None:
            began = time.time()
            app.send_signal(signal.SIGTERM)
            try:
                app.wait(60)
                stop_s = round(time.time() - began, 1)
            except subprocess.TimeoutExpired:
                app.kill()
        sim.terminate()

    # ---- what happened ------------------------------------------------------------------------
    from app.v7.channels.webpush import decrypt_webpush_payload
    joined = [u for u in planned if u.ready_at]
    who = {u.name: u for u in joined}
    pushes = []
    for p in messages["pushes"]:
        u = who.get(p["to"])
        if u:
            d = json.loads(decrypt_webpush_payload(base64.b64decode(p["body"]), ua_private_key=u.key, auth_secret_b64url=b64(u.auth)))
            pushes.append({"t": p["at"] - t0, "user": u.n, "hex": str(d["data"].get("icao_hex") or "").lower(), "kind": d.get("kind"), "eta": d["data"].get("eta_seconds"), "title": d.get("title"), "body": d.get("body")})
    alerts = [p for p in pushes if p["kind"] == "flight_alert"]
    first: dict[tuple[int, str], float] = {}
    for p in alerts:
        first.setdefault((p["user"], p["hex"]), p["t"])
    truth, false_alerts = [], []
    for u in joined:
        near = w.encounters(u.area.index, u.lat, u.lon, u.radius * 1000, u.ready_at - t0, end - t0)
        for e in near:
            at = first.get((u.n, e["hex"]))
            if e["enter"] is None:
                if at is not None and e["cpa_km"] > u.radius * 1.15:
                    false_alerts.append({"user": u.n, "alert": at, "radius": u.radius, **e})
            elif e["enter"] >= u.ready_at - t0 + 120 and e["cpa"] <= end - t0 - 30:
                truth.append({"user": u.n, "alert": at, **e})

    def lines(name: str) -> list:
        p = a.out / name
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []
    cycles, freezes = lines("cycles.jsonl"), lines("freezes.jsonl")

    def stretch(label: str, lo: float, hi: float) -> dict:
        rounds = [c for c in cycles if lo <= c[0] < hi]
        due = [t for t in truth if lo <= t["cpa"] + t0 < hi]
        caught = [t for t in due if t["alert"] is not None and t["alert"] <= t["cpa"]]
        frozen = [f for f in freezes if lo <= f[0] < hi]
        cpu = [s for s in samples if lo <= s["at"] < hi and "cpu_s" in s]
        same = [(x, y) for x, y in zip(cpu, cpu[1:]) if x["pid"] == y["pid"]]
        return {"stretch": label, "minutes": round((hi - lo) / 60, 1), "users": sum(u.ready_at < hi for u in joined), "areas": len({u.area.index for u in joined if u.ready_at < hi}),
                "rounds": len(rounds), "rounds_due": int((hi - lo) / 5), "round_p50": pct([c[1] for c in rounds], .5), "round_p95": pct([c[1] for c in rounds], .95), "round_max": pct([c[1] for c in rounds], 1),
                "longest_gap": round(max((y[0] - x[0] for x, y in zip(rounds, rounds[1:])), default=0), 1),
                "passes": len(due), "alerted_in_time": len(caught), "alerted_late": sum(t["alert"] is not None and t["alert"] > t["cpa"] for t in due), "not_alerted": sum(t["alert"] is None for t in due),
                "caught_pct": round(100 * len(caught) / len(due), 1) if due else None, "notice_s_p50": pct([t["cpa"] - t["alert"] for t in caught], .5), "notice_s_p10": pct([t["cpa"] - t["alert"] for t in caught], .1),
                "frozen_s": round(sum(f[1] for f in frozen), 1), "longest_freeze": max((f[1] for f in frozen), default=0), "rss_mb": max((s["rss_mb"] for s in cpu), default=None),
                "cpu_pct": round(100 * sum(y["cpu_s"] - x["cpu_s"] for x, y in same) / max(1e-9, sum(y["at"] - x["at"] for x, y in same))) if same else None, "website": book.summary(lo, hi)}
    edges = marks + [(end, "")]
    rows = [stretch(name, lo, edges[i + 1][0]) for i, (lo, name) in enumerate(marks)]
    repeats = Counter((p["user"], p["hex"], p["title"]) for p in alerts)
    databases = {}
    for db in sorted(a.data.rglob("*.db")):
        try:
            conn = sqlite3.connect(db, timeout=5)
            databases[db.name] = conn.execute("PRAGMA integrity_check").fetchone()[0]
            if db.name == "v7.db":
                databases["accounts saved"] = f"{conn.execute('SELECT COUNT(*) FROM users WHERE is_verified = 1').fetchone()[0]} of {len(joined)}"
            conn.close()
        except sqlite3.Error as exc:
            databases[db.name] = f"error: {exc}"
    log = (a.out / "app.log").read_text(errors="replace").splitlines()
    culprits: dict[str, list[float]] = defaultdict(list)
    for f in freezes:
        if f[0] >= begin:
            culprits[f[2]].append(f[1])
    kinds = Counter(x.split("  ", 2)[-1][:90] for x in log if " WARNING" in x or " ERROR" in x)
    result = {"args": {k: str(v) for k, v in vars(a).items()}, "repo": str(REPO), "t0": t0, "events": events, "died_by_itself": died, "stop_s": stop_s, "stretches": rows,
              "signed_up": len(joined), "signup_failures": failures, "no_code_email": sum(not u.code_sent for u in joined),
              "alerts": {"sent": len(alerts), "same_message_again": sum(n - 1 for n in repeats.values()), "planes_that_stayed_out": len(false_alerts)},
              "freezes": sorted(([k, len(v), round(sum(v), 1), max(v)] for k, v in culprits.items()), key=lambda x: -x[2])[:25],
              "flight_data": stats, "databases": databases, "data_mb": samples[-1]["data_mb"] if samples else None,
              "harness_lag_ms": {"driver_p99": round((pct(own_lag, .99) or 0) * 1000, 1), "fake_server_p99": sim_lag["lag_p99_ms"]},
              "log": {"warnings_and_errors": kinds.most_common(25), "tracebacks": sum(x.startswith("Traceback") for x in log)}, "health": health}
    (a.out / "result.json").write_text(json.dumps(result, indent=1, default=str))
    (a.out / "alerts.json").write_text(json.dumps({"pushes": pushes, "truth": truth, "false": false_alerts, "window": [begin - t0 + 120, end - t0 - 30]}))
    (a.out / "samples.json").write_text(json.dumps({"samples": samples, "web": book.rows, "t0": t0}))
    if not a.keep_data:
        shutil.rmtree(a.data, ignore_errors=True)
    show(result)


def show(r: dict) -> None:
    web = lambda s, k: (s["website"].get(k) or {}).get("p95")
    print(f"{'stretch':<26}{'users':>6}{'areas':>6}{'round p95':>10}{'gap':>6}{'passes':>7}{'in time':>8}{'notice':>7}{'frozen s':>9}{'cpu%':>6}{'MB':>6}{'page':>7}{'next60':>7}{'failed':>7}")
    for s in r["stretches"]:
        bad = sum(v["failed"] for v in s["website"].values())
        print(f"{s['stretch'][:25]:<26}{s['users']:>6}{s['areas']:>6}{str(s['round_p95']):>10}{s['longest_gap']:>6}{s['passes']:>7}{str(s['caught_pct']):>8}{str(s['notice_s_p50']):>7}{s['frozen_s']:>9}{str(s['cpu_pct']):>6}{str(s['rss_mb']):>6}{str(web(s, 'page')):>7}{str(web(s, 'next60')):>7}{bad:>7}")
    print(json.dumps({k: r[k] for k in ("signed_up", "no_code_email", "died_by_itself", "alerts", "databases", "harness_lag_ms", "data_mb", "stop_s")}, default=str))
    print("signup failures:", r["signup_failures"][:3], "\nfreezes:", *(r["freezes"][:8]), sep="\n  ")
    print("limits broken:", r["flight_data"]["breaches"], "requests:", r["flight_data"]["requests"])


if __name__ == "__main__":
    asyncio.run(main())
