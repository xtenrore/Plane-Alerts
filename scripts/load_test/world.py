"""A repeatable, physically plausible sky for load tests.

Every aircraft is a pure function of (seed, area, slot, generation, seconds since start), so a
100-user run and a single-user run see exactly the same flights and can be compared alert by alert.
Airports, runways and elevations come from the bundled airport database.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
import math
from pathlib import Path
import random
import sqlite3

R = 6_371_000.0
KT = 0.514444
FT = 0.3048
AIRLINES = ("AFR", "BAW", "DLH", "THY", "KLM", "UAL", "DAL", "AAL", "SWA", "QFA", "SIA", "ANA", "JAL", "UAE", "QTR", "RYR", "EZY", "TAM")
TYPES = ("A20N", "A320", "A321", "A333", "A359", "B738", "B38M", "B77W", "B789", "E190", "AT76", "B748")


def move(lat: float, lon: float, bearing: float, metres: float) -> tuple[float, float]:
    p, l, b, d = math.radians(lat), math.radians(lon), math.radians(bearing), metres / R
    p2 = math.asin(math.sin(p) * math.cos(d) + math.cos(p) * math.sin(d) * math.cos(b))
    l2 = l + math.atan2(math.sin(b) * math.sin(d) * math.cos(p), math.cos(d) - math.sin(p) * math.sin(p2))
    return math.degrees(p2), (math.degrees(l2) + 540.0) % 360.0 - 180.0


def distance(a: float, b: float, c: float, d: float) -> float:
    p, q = math.radians(a), math.radians(c)
    h = math.sin((q - p) / 2) ** 2 + math.cos(p) * math.cos(q) * math.sin(math.radians(d - b) / 2) ** 2
    return 2 * R * math.asin(min(1.0, math.sqrt(h)))


def bearing(a: float, b: float, c: float, d: float) -> float:
    p, q, dl = math.radians(a), math.radians(c), math.radians(d - b)
    y = math.sin(dl) * math.cos(q)
    return math.degrees(math.atan2(y, math.cos(p) * math.sin(q) - math.sin(p) * math.cos(q) * math.cos(dl))) % 360


@dataclass(frozen=True)
class Area:
    index: int
    ident: str
    lat: float
    lon: float
    elev: float
    heading: float
    rwy: tuple[float, float]


@dataclass(frozen=True)
class Flight:
    hex: str
    callsign: str
    type: str
    reg: str
    start: float
    kind: str
    # (seconds after start, lat, lon, altitude m, speed m/s, track, vertical m/s, turn deg/s)
    path: tuple[tuple[float, ...], ...] = field(repr=False)

    def at(self, t: float) -> dict | None:
        s = t - self.start
        if s < 0 or s > self.path[-1][0]:
            return None
        lo, hi = 0, len(self.path) - 1
        while hi - lo > 1:
            mid = (lo + hi) // 2
            lo, hi = (mid, hi) if self.path[mid][0] <= s else (lo, mid)
        a = self.path[lo]
        lat, lon = move(a[1], a[2], a[5] + a[7] * (s - a[0]) / 2, a[4] * (s - a[0]))
        return {"lat": lat, "lon": lon, "alt": a[3] + a[6] * (s - a[0]), "gs": a[4],
                "track": (a[5] + a[7] * (s - a[0])) % 360, "vr": a[6], "turn": a[7]}


def areas(db: Path, count: int, seed: int) -> list[Area]:
    """Large airports at least 900 km apart, so every area needs its own flight-data request."""
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    rows = conn.execute(
        """SELECT a.ident, a.latitude_deg, a.longitude_deg, COALESCE(a.elevation_m, 0),
                  r.le_latitude_deg, r.le_longitude_deg, r.he_latitude_deg, r.he_longitude_deg, MAX(r.length_m)
           FROM airports a JOIN runways r ON r.airport_ident = a.ident
           WHERE a.airport_type = 'large_airport' AND r.le_latitude_deg IS NOT NULL
             AND r.he_latitude_deg IS NOT NULL AND r.length_m >= 2400 AND ABS(a.latitude_deg) < 62
           GROUP BY a.ident ORDER BY a.ident"""
    ).fetchall()
    conn.close()
    random.Random(seed).shuffle(rows)
    out: list[Area] = []
    for ident, lat, lon, elev, a, b, c, d, _ in rows:
        if all(distance(lat, lon, x.lat, x.lon) > 900_000 for x in out):
            out.append(Area(len(out), ident, lat, lon, elev, bearing(a, b, c, d), (a, b)))
            if len(out) == count:
                return out
    raise SystemExit(f"only {len(out)} separated airports found")


class World:
    LOCAL_SLOTS, LOCAL_PERIOD, BG_PERIOD = 6, 720.0, 2400.0

    def __init__(self, area_list: list[Area], seed: int, background: int = 110) -> None:
        self.areas, self.seed, self.background = area_list, seed, background
        self._tick: dict[int, tuple[float, list[tuple[Flight, dict, float]]]] = {}

    @lru_cache(maxsize=60_000)
    def flight(self, area: int, slot: int, gen: int) -> Flight:
        rng = random.Random(f"{self.seed}:{area}:{slot}:{gen}")
        a, local = self.areas[area], slot < self.LOCAL_SLOTS
        period = self.LOCAL_PERIOD if local else self.BG_PERIOD
        slots = self.LOCAL_SLOTS if local else self.background
        start = gen * period + period * (slot % slots) / slots
        cs = f"{rng.choice(AIRLINES)}{rng.randint(10, 9899)}"
        ident = dict(hex=f"{rng.randint(0x380000, 0xE8FFFF):06x}", callsign=cs, type=rng.choice(TYPES),
                     reg=f"T-{rng.randint(1000, 9999)}", start=start)
        if not local:  # long straight cruise legs crossing the wider region
            brg, off = rng.uniform(0, 360), rng.uniform(60, 430) * 1000
            mid = move(a.lat, a.lon, brg, off)
            course, gs = (brg + rng.choice((90, 270)) + rng.uniform(-25, 25)) % 360, rng.uniform(400, 490) * KT
            first = move(*mid, course + 180, gs * period / 2)
            return Flight(**ident, kind="background", path=self._straight(first, course, gs, rng.uniform(8800, 12200), period))
        kind = rng.choices(("overflight", "arrival", "departure", "turning"), (45, 25, 20, 10))[0]
        if kind in ("overflight", "turning"):
            target = move(a.lat, a.lon, rng.uniform(0, 360), rng.uniform(0, 22_000))
            course, gs = rng.uniform(0, 360), rng.uniform(300, 480) * KT
            if kind == "turning":  # terminal-area speed and height, not cruise
                gs = 200 * KT
            alt = a.elev + (rng.uniform(1200, 3500) if kind == "turning" else rng.uniform(3000, 11_000))
            first = move(*target, course + 180, gs * 420)
            if kind == "overflight":
                return Flight(**ident, kind=kind, path=self._straight(first, course, gs, alt, 700.0))
            # A steady standard turn toward the area 90 s before the pass.
            return Flight(**ident, kind=kind, path=self._steer(first, course - 60, gs, alt, 700.0, [(rng.uniform(150, 260), 1.5, 40.0)], 0.0, a))
        if kind == "arrival":
            gs, slope = 160 * KT, math.tan(math.radians(3.0))
            dist = gs * 560
            begin = move(*a.rwy, a.heading + 180, dist)
            pts = [(s, *move(*begin, a.heading, gs * s), a.elev + 15 + (dist - gs * s) * slope, gs, a.heading, -gs * slope, 0.0) for s in range(0, 561, 20)]
            return Flight(**ident, kind=kind, path=tuple(pts))
        return Flight(**ident, kind=kind, path=self._steer(a.rwy, a.heading, 210 * KT, a.elev + 20, 420.0,
                                                          [(rng.uniform(50, 110), rng.choice((-1.8, 1.8)), rng.uniform(20, 70))], 10.5, a))

    @staticmethod
    def _straight(first, course, gs, alt, length):
        pts, (lat, lon), s = [], first, 0.0
        while s <= length:
            pts.append((s, lat, lon, alt, gs, course, 0.0, 0.0))
            nxt = move(lat, lon, course, gs * 60)
            course, (lat, lon), s = (bearing(lat, lon, *nxt) if s == 0 else course), nxt, s + 60
        return tuple(pts)

    @staticmethod
    def _steer(first, course, gs, alt, length, turns, climb, area):
        pts, (lat, lon), s, step = [], first, 0.0, 2.0
        while s <= length:
            turn = next((rate for begin, rate, dur in turns if begin <= s < begin + dur), 0.0)
            vr = climb if alt < area.elev + 5500 else 0.0
            pts.append((s, lat, lon, alt, gs, course % 360, vr, turn))
            lat, lon = move(lat, lon, course + turn * step / 2, gs * step)
            course, alt, s = course + turn * step, alt + vr * step, s + step
        return tuple(pts)

    def live(self, area: int, t: float):
        for slot in range(self.LOCAL_SLOTS + self.background):
            period = self.LOCAL_PERIOD if slot < self.LOCAL_SLOTS else self.BG_PERIOD
            gen = math.floor(t / period)
            for g in (gen - 1, gen):
                yield self.flight(area, slot, g)

    def snapshot(self, area: int, t: float) -> list[tuple[Flight, dict, float]]:
        """Positions as receivers report them: each aircraft 0 to 3 s old."""
        tick = math.floor(t)
        cached = self._tick.get(area)
        if cached is None or cached[0] != tick:
            rows = []
            for f in self.live(area, tick):
                age = (int(f.hex, 16) + tick * 7) % 31 / 10
                pos = f.at(tick - age)
                if pos:
                    rows.append((f, pos, age))
            cached = self._tick[area] = (tick, rows)
        return cached[1]

    def query(self, lat: float, lon: float, radius_m: float, t: float):
        for a in self.areas:
            if distance(lat, lon, a.lat, a.lon) > radius_m + 1_300_000:
                continue
            for f, pos, age in self.snapshot(a.index, t):
                if distance(lat, lon, pos["lat"], pos["lon"]) <= radius_m:
                    yield f, pos, age + (t - math.floor(t))

    def encounters(self, area: int, lat: float, lon: float, radius_m: float, begin: float, end: float) -> list[dict]:
        """Ground truth for one observer: every local flight, how close it really came, and when it entered."""
        out, k = [], math.cos(math.radians(lat)) * 111_195.0
        for f in self.local_flights(area, begin, end):
            enter = best = None
            for s, la, lo, alt in self._track(area, f):
                dx, dy = ((lo - lon + 540.0) % 360.0 - 180.0) * k, (la - lat) * 111_195.0
                d = math.hypot(dx, dy)
                if d <= radius_m and enter is None:
                    enter = s
                if best is None or d < best[0]:
                    best = (d, s, alt)
            out.append({"hex": f.hex, "kind": f.kind, "enter": enter, "cpa": best[1], "cpa_km": round(best[0] / 1000, 2), "alt_m": round(best[2] - self.areas[area].elev)})
        return out

    def local_flights(self, area: int, begin: float, end: float) -> list[Flight]:
        found = {}
        for slot in range(self.LOCAL_SLOTS):
            for gen in range(math.floor(begin / self.LOCAL_PERIOD) - 2, math.floor(end / self.LOCAL_PERIOD) + 1):
                f = self.flight(area, slot, gen)
                if f.start + f.path[-1][0] >= begin and f.start <= end:
                    found[(f.hex, f.start)] = f
        return list(found.values())

    @lru_cache(maxsize=20_000)
    def _track(self, area: int, f: Flight) -> list[tuple[float, float, float, float]]:
        out, s = [], f.start
        while s <= f.start + f.path[-1][0]:
            pos = f.at(s)
            if pos:
                out.append((s, pos["lat"], pos["lon"], pos["alt"]))
            s += 2.0
        return out
