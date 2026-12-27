"""One local server that stands in for every outside service the app talks to.

The app under test sends all outgoing requests here (see app_under_test.py), with the real host name in
the x-sim-host header. Flight-data hosts enforce their published limits and count every breach.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import random
import time
import zlib
from collections import Counter, defaultdict, deque
from urllib.parse import parse_qs

from world import World, distance

POINT_HOSTS = {"api.adsb.lol", "opendata.adsb.fi", "api.airplanes.live", "api.adsb.one"}


class FakeInternet:
    def __init__(self, world: World, t0: float, *, refused: set[str], lol_per_day: int = 500, lol_burst: int = 20) -> None:
        self.world, self.t0, self.refused = world, t0, refused
        self.requests: Counter = Counter()
        self.status: dict[str, Counter] = defaultdict(Counter)
        self.breaches: Counter = Counter()
        self.last: dict[str, float] = {}
        self.per_minute: dict[str, Counter] = defaultdict(Counter)
        self.credits = 0
        self.lol = [float(lol_burst), time.monotonic(), lol_per_day / 86400.0, float(lol_burst)]
        self.fault: dict[str, str] = {}
        self.pushes: list[dict] = []
        self.telegram: list[dict] = []
        self.unknown: Counter = Counter()
        self.route_lookups: Counter = Counter()
        self.lag: deque = deque(maxlen=6000)
        self.rng = random.Random(7)
        self._tile: dict[int, bytes] = {}

    # ---- ASGI ---------------------------------------------------------------------------------
    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "lifespan":
            while True:
                m = await receive()
                await send({"type": m["type"] + ".complete"})
                if m["type"] == "lifespan.shutdown":
                    return
        body = b""
        while True:
            m = await receive()
            body += m.get("body", b"")
            if not m.get("more_body"):
                break
        head = {k.decode(): v.decode("latin1") for k, v in scope["headers"]}
        host = head.get("x-sim-host", "")
        path, query = scope["path"], {k: v[0] for k, v in parse_qs(scope["query_string"].decode()).items()}
        extra: list[tuple[bytes, bytes]] = []
        try:
            status, payload = await self.route(host, path, query, body, scope["method"])
        except Exception as exc:  # a broken fake must be visible, not look like a broken app
            status, payload = 599, {"sim_error": f"{type(exc).__name__}: {exc}"}
        if host:
            self.status[host][status] += 1
        if status == 0:
            extra, status, payload = [(b"x-sim-drop", b"1")], 503, {}
        if status == 429:
            extra.append((b"retry-after", b"5"))
        raw = payload if isinstance(payload, bytes) else json.dumps(payload, separators=(",", ":")).encode()
        kind = b"image/png" if isinstance(payload, bytes) else b"application/json"
        await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", kind), (b"content-length", str(len(raw)).encode()), *extra]})
        await send({"type": "http.response.body", "body": raw})

    async def route(self, host: str, path: str, q: dict, body: bytes, method: str):
        if path == "/__fault":
            self.fault = json.loads(body)
            return 200, self.fault
        if path == "/__stats":
            return 200, {"requests": self.requests, "status": self.status, "breaches": self.breaches, "opensky_credits": self.credits,
                         "peak_per_minute": {h: max(c.values()) for h, c in self.per_minute.items()}, "route_lookups": self.route_lookups, "unknown": self.unknown}
        if path == "/__messages":
            return 200, {"pushes": self.pushes, "telegram": self.telegram}
        if path == "/__lag":
            return 200, {"lag_p99_ms": round(sorted(self.lag)[int(0.99 * (len(self.lag) - 1))] * 1000, 1) if self.lag else None}
        self.requests[host] += 1
        self.per_minute[host][int(time.monotonic() // 60)] += 1
        mode = self.fault.get(host) or self.fault.get("*")
        if mode == "down":
            return 0, {}
        if mode == "hang":
            await asyncio.sleep(30)
        elif mode == "slow":
            await asyncio.sleep(4)
        elif mode and mode.isdigit():
            return int(mode), {}
        if host in POINT_HOSTS and "/routeset" not in path and "/route/" not in path:
            return await self.flight_data(host, path)
        if host == "opensky-network.org":
            return await self.opensky(q)
        if host == "auth.opensky-network.org":
            return 200, {"access_token": "sim", "expires_in": 1800}
        await asyncio.sleep(0.05)
        if host == "push.sim.test":
            self.pushes.append({"at": time.time(), "to": path.rsplit("/", 1)[-1], "body": base64.b64encode(body).decode()})
            return 201, {}
        if host == "api.telegram.org":
            return await self.telegram_api(path, body)
        if host.endswith("open-meteo.com"):
            return 200, self.weather(q)
        if "elevation-tiles" in path or "terrarium" in path:
            return 200, self.tile(path)
        if path == "/v1/evaluate-route":
            d = json.loads(body)
            return 200, {"action": "FALLBACK_LIVE_ETA", "callsign": d.get("callsign", ""), "tier_used": "none", "match_mode": "none",
                         "matched_leg_count": 0, "excluded_active_legs": 0, "isolated_go_around_count": 0, "live_go_around_detected": False,
                         "fused_eta_to_cpa_s": d.get("live_eta_to_cpa_s"), "fused_cpa_km": d.get("live_projected_cpa_km"), "confidence_delta": 0.0,
                         "reason_code": "NO_HISTORY", "explanation": "", "telegram_hint": "", "oracle_source": "sim"}
        if path == "/v1/next60-project":  # a reachable archive that knows no history for these invented flights
            return 200, {"projections": [], "corridor_cadences": []}
        if host == "api.resend.com":
            return 200, {"id": "sim"}
        if "/api/0/route/" in path or host == "api.adsbdb.com":
            self.route_lookups[host] += 1
            return 404, {}
        if "routeset" in path:
            return 200, []
        self.unknown[f"{method} {host}{path.split('?')[0][:60]}"] += 1
        return 404, {}

    # ---- flight data --------------------------------------------------------------------------
    async def flight_data(self, host: str, path: str):
        if host in self.refused:
            return 403, {"error": "forbidden"}
        now = time.monotonic()
        if host == "opendata.adsb.fi":
            gap, self.last[host] = now - self.last.get(host, -9.0), now
            if gap < 0.95:
                self.breaches[host] += 1
                return 429, {"error": "1 request per second"}
        elif host == "api.adsb.lol":
            tokens, then, rate, burst = self.lol
            tokens = min(burst, tokens + (now - then) * rate)
            ok = tokens >= 1.0
            self.lol = [tokens - ok, now, rate, burst]
            if not ok:
                self.breaches[host] += 1
                return 429, {"error": "daily quota"}
        await asyncio.sleep(min(1.5, self.rng.lognormvariate(-1.4, 0.45)))
        parts, t = path.strip("/").split("/"), time.time() - self.t0
        if "callsign" in parts or "icao" in parts:
            want, field = set(parts[-1].split(",")), "callsign" if "callsign" in parts else "hex"
            rows = [(f, p, a) for area in self.world.areas for f, p, a in self.world.snapshot(area.index, t) if getattr(f, field) in want]
        else:
            if "lat" in parts:
                lat, lon, nm = float(parts[parts.index("lat") + 1]), float(parts[parts.index("lon") + 1]), float(parts[parts.index("dist") + 1])
            else:
                lat, lon, nm = (float(x) for x in parts[-3:])
            rows = list(self.world.query(lat, lon, min(nm, 250.0) * 1852, t))
        ac = [{"hex": f.hex, "flight": f.callsign.ljust(8), "r": f.reg, "t": f.type, "lat": round(p["lat"], 6), "lon": round(p["lon"], 6),
               "alt_baro": round(p["alt"] / 0.3048 / 25) * 25, "gs": round(p["gs"] / 0.514444, 1), "track": round(p["track"], 2),
               "track_rate": p["turn"], "baro_rate": round(p["vr"] / 0.00508 / 64) * 64, "seen_pos": round(a, 1), "seen": round(a, 1), "type": "adsb_icao"}
              for f, p, a in rows]
        return 200, {"ac": ac, "total": len(ac), "now": round(time.time() * 1000), "msg": "No error"}

    async def opensky(self, q: dict):
        box = [float(q[k]) for k in ("lamin", "lomin", "lamax", "lomax")] if "lamin" in q else None
        size = (box[2] - box[0]) * (box[3] - box[1]) if box else 99999
        self.credits += 1 if size <= 25 else 2 if size <= 100 else 3 if size <= 400 else 4
        if self.credits > 4000:
            self.breaches["opensky-network.org"] += 1
            return 429, {}
        await asyncio.sleep(0.6)
        t, states = time.time() - self.t0, []
        for area in self.world.areas:
            for f, p, a in self.world.snapshot(area.index, t):
                # As recorded on 2026-12-26: one in seven positions is minutes old, and low aircraft are often not heard at all.
                if zlib.crc32(f.hex.encode()) % 100 < (25 if p["alt"] < 1000 else 3):
                    continue
                late = 300 if zlib.crc32(f"{f.hex}{int(t // 90)}".encode()) % 100 < 14 else 5
                if box is None or (box[0] <= p["lat"] <= box[2] and box[1] <= p["lon"] <= box[3]):
                    seen = int(time.time() - a - late)
                    states.append([f.hex, f.callsign, "", seen, seen, p["lon"], p["lat"], p["alt"], False, p["gs"], p["track"], p["vr"], None, p["alt"], None, False, 0])
        return 200, {"time": int(time.time()), "states": states}

    # ---- everything else ----------------------------------------------------------------------
    def ground(self, lat: float, lon: float) -> float:
        return min(self.world.areas, key=lambda a: distance(lat, lon, a.lat, a.lon)).elev

    def tile(self, path: str) -> bytes:
        from PIL import Image
        z, x, y = (int(p.split(".")[0]) for p in path.strip("/").split("/")[-3:])
        lon = (x + 0.5) / 2**z * 360 - 180
        lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (y + 0.5) / 2**z))))
        elev = round(self.ground(lat, lon))
        if elev not in self._tile:
            v, buf = elev + 32768, io.BytesIO()
            Image.new("RGB", (256, 256), (v // 256, v % 256, 0)).save(buf, "PNG")
            self._tile[elev] = buf.getvalue()
        return self._tile[elev]

    def weather(self, q: dict) -> dict:
        lats, lons = [float(x) for x in q["latitude"].split(",")], [float(x) for x in q["longitude"].split(",")]
        elev = [self.ground(a, b) for a, b in zip(lats, lons)]
        if "current" not in q and "hourly" not in q:
            return {"elevation": elev}
        value = {"visibility": 24000, "cloud_cover": 20, "temperature_2m": 14, "relative_humidity_2m": 55, "surface_pressure": 1010}
        now, out = time.time() // 3600 * 3600, {"latitude": lats[0], "longitude": lons[0], "elevation": elev[0], "utc_offset_seconds": 0, "timezone": "UTC"}
        stamp = lambda s: time.strftime("%Y-%m-%dT%H:%M", time.gmtime(s))
        if "current" in q:
            out["current"] = {"time": stamp(now), "interval": 900, **{k: value.get(k, 5) for k in q["current"].split(",")}}
        if "hourly" in q:
            hours = int(q.get("forecast_hours", 24))
            out["hourly"] = {"time": [stamp(now + 3600 * h) for h in range(hours)], **{k: [value.get(k, 5)] * hours for k in q["hourly"].split(",")}}
        return out

    async def telegram_api(self, path: str, body: bytes):
        method = path.rsplit("/", 1)[-1]
        if method == "getMe":
            return 200, {"ok": True, "result": {"id": 1, "is_bot": True, "first_name": "Sim", "username": "sim_bot"}}
        if method == "getUpdates":
            await asyncio.sleep(5)
            return 200, {"ok": True, "result": []}
        if method in ("sendMessage", "editMessageText"):
            form = {k: v[0] for k, v in parse_qs(body.decode()).items()}
            self.telegram.append({"at": time.time(), "method": method, "chat": form.get("chat_id"), "text": form.get("text", "")[:400]})
            return 200, {"ok": True, "result": {"message_id": len(self.telegram), "date": int(time.time()), "chat": {"id": int(form.get("chat_id") or 1), "type": "private"}, "text": "x"}}
        return 200, {"ok": True, "result": True}


async def _watch(net: FakeInternet) -> None:
    """How late this process itself runs. A slow fake would make the app look slow."""
    while True:
        due = time.monotonic() + 0.1
        await asyncio.sleep(0.1)
        net.lag.append(time.monotonic() - due)


async def main() -> None:
    import argparse
    from pathlib import Path

    import uvicorn

    from world import areas
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--db", type=Path, required=True)
    ap.add_argument("--areas", type=int, required=True)
    ap.add_argument("--seed", type=int, required=True)
    ap.add_argument("--background", type=int, required=True)
    ap.add_argument("--t0", type=float, required=True)
    ap.add_argument("--refused", default="")
    a = ap.parse_args()
    net = FakeInternet(World(areas(a.db, a.areas, a.seed), a.seed, a.background), a.t0, refused=set(filter(None, a.refused.split(","))))
    asyncio.get_running_loop().create_task(_watch(net))
    await uvicorn.Server(uvicorn.Config(net, host="127.0.0.1", port=a.port, log_level="error", access_log=False)).serve()


if __name__ == "__main__":
    asyncio.run(main())
