"""Where do aircraft usually go from here?

A straight line is a poor guess near airports: departures turn on course and arrivals turn onto
their approach. Aircraft in the same place, on the same heading and at the same height mostly fly
on the way earlier ones did, and above all the way the traffic of the last hours does, because that
uses the same runway. So the recorded tracks that passed through this very state are looked up and
their continuations are used as the forecast.

Checked against recorded traffic (three days, six places, straight line -> with this module):
passes within 15 minutes that were foreseen 33-40% -> 63-83%, forecasts that came true 29-41% -> 73-82%.
Without enough comparable tracks nothing changes and the straight line stays in use.
"""
from __future__ import annotations

import asyncio
from bisect import bisect_left
from dataclasses import dataclass, replace
import logging
import math
from operator import sub
from pathlib import Path
import time
from typing import Any

from .proximity3d_v51 import assess_proximity_3d
from .route_point_index import STRIDE, RoutePointIndex, _Track, route_point_index
from .trajectory import KNOTS_TO_KM_S, ProjectedPoint, TrajectoryPrediction, bearing_deg, haversine_km

logger = logging.getLogger(__name__)

MAX_OFFSET_KM = 3.0
OFFSET_SCALE_KM = 1.2
HEADING_SCALE_DEG = 8.0
ALTITUDE_SCALE_M = 400.0
SPEED_SCALE_KTS = 45.0
MAX_ALTITUDE_GAP_M = 1500.0
MAX_MISMATCH = 12.0
SAME_FLIGHT_FACTOR = 4.0  # the same flight number usually goes to the same place
TODAY_FACTOR = 3.0  # the last three hours show the runway in use
TODAY_S = 3 * 3600.0
DAILY_FADE = 0.85
OWN_TRACK_S = 5400.0  # the aircraft's own positions of this flight are not evidence
SPEED_EXPONENT = 0.3  # speed differences even out: everybody slows down for the same approach
MAX_TRACKS = 60

MIN_EVIDENCE = 0.4
MIN_TRACKS = 3
COMES = 0.60
STILL_COMES = 0.35  # once foreseen, a pass is only given up when the evidence has clearly turned
STILL_S = 300.0  # but a forecast older than this does not count as foreseen any more
STAYS_AWAY = 0.20
MIN_LEAD_TO_RULE_OUT_S = 180.0  # closer than this the aircraft's own motion is the better witness

_KM_PER_DEG_LAT = 110.57
_KM_PER_DEG_LON = 111.32


@dataclass(frozen=True, slots=True)
class Continuation:
    """One recorded track, from the point where it was in the same state as the aircraft."""

    weight: float
    track: _Track
    stretch: int
    fraction: float
    speed_kts: float


@dataclass(frozen=True, slots=True)
class Way:
    """What one group of earlier flights did from here."""

    closest_km: float
    seconds: float
    path: list[tuple[float, float, float, float | None]]  # seconds from now, lat, lon, altitude in metres


@dataclass(frozen=True, slots=True)
class FlowForecast:
    probability: float
    evidence: float
    tracks: int
    coming: Way | None  # the flights that came over
    away: Way | None  # and those that did not

    @property
    def usable(self) -> bool:
        return self.evidence >= MIN_EVIDENCE and self.tracks >= MIN_TRACKS

    @property
    def usual(self) -> Way:
        """What most of them did."""
        return self.coming if self.coming is not None and (self.away is None or self.probability >= 0.5) else self.away  # type: ignore[return-value]

    @property
    def eta_s(self) -> float | None:
        return self.coming.seconds if self.coming is not None else None

    @property
    def closest_km(self) -> float:
        return self.usual.closest_km

    @property
    def path(self) -> list[tuple[float, float, float, float | None]]:
        return self.usual.path


def _state_at(track: _Track, stretch: int, fraction: float) -> tuple[float, float, float, float]:
    p, a = track.points, stretch * STRIDE
    return tuple(p[a + k] + fraction * (p[a + STRIDE + k] - p[a + k]) for k in range(4))  # type: ignore[return-value]


def continuations(
    *,
    latitude: float,
    longitude: float,
    heading_deg: float,
    speed_kts: float,
    altitude_m: float | None,
    now: float,
    callsign: str = "",
    index: RoutePointIndex = route_point_index,
) -> list[Continuation]:
    """Recorded tracks that were once where this aircraft is now, the most alike first."""
    tracks, stretches = index.flying_the_same_way(latitude, longitude, heading_deg, MAX_OFFSET_KM)
    kx, ky = _KM_PER_DEG_LON * math.cos(math.radians(latitude)), _KM_PER_DEG_LAT
    hx, hy = math.sin(math.radians(heading_deg)), math.cos(math.radians(heading_deg))
    best: dict[int, tuple[float, int, float, float]] = {}
    for entry in stretches:
        track = tracks[entry >> 8]
        if track is None:
            continue
        # Hundreds of these fail, so the cheap questions come first: did it fly past abeam of here, and close by?
        p, a = track.points, (entry & 0xFF) * STRIDE
        ax, bx = p[a + 2] - longitude, p[a + 6] - longitude
        if not -180.0 <= ax <= 180.0:
            ax -= math.copysign(360.0, ax)
        if not -180.0 <= bx <= 180.0:
            bx -= math.copysign(360.0, bx)
        ax, ay = ax * kx, (p[a + 1] - latitude) * ky
        dx, dy = bx * kx - ax, (p[a + 5] - latitude) * ky - ay
        square, abeam = dx * dx + dy * dy, -(ax * dx + ay * dy)
        if not 0.0 <= abeam < square or square < 0.01:
            continue
        length, along = math.sqrt(square), dx * hx + dy * hy
        if along < 0.9 * length:
            continue
        fraction = abeam / square
        offset = math.hypot(ax + fraction * dx, ay + fraction * dy)
        if offset > MAX_OFFSET_KM:
            continue
        number, stretch, t1 = entry >> 8, entry & 0xFF, p[a + 4]
        if t1 >= now or (callsign and track.callsign == callsign and now - t1 < OWN_TRACK_S):
            continue
        turn = math.degrees(math.acos(min(1.0, along / length)))
        speed = length / (t1 - p[a]) / KNOTS_TO_KM_S
        mismatch = (
            (offset / OFFSET_SCALE_KM) ** 2
            + (turn / HEADING_SCALE_DEG) ** 2
            + ((speed - speed_kts) / SPEED_SCALE_KTS) ** 2
        )
        if altitude_m is not None:
            gap = p[a + 3] + fraction * (p[a + 7] - p[a + 3]) - altitude_m
            if abs(gap) > MAX_ALTITUDE_GAP_M:
                continue
            if gap == gap:  # not NaN
                mismatch += (gap / ALTITUDE_SCALE_M) ** 2
        if mismatch <= MAX_MISMATCH and (number not in best or mismatch < best[number][0]):
            best[number] = (mismatch, stretch, fraction, speed)
    found = []
    for number, (mismatch, stretch, fraction, speed) in best.items():
        track = tracks[number]
        if track is None:
            continue
        age_s = now - track.points[stretch * STRIDE]
        weight = math.exp(-0.5 * mismatch) * DAILY_FADE ** (age_s / 86400.0)
        if age_s <= TODAY_S:
            weight *= TODAY_FACTOR
        if callsign and track.callsign == callsign:
            weight *= SAME_FLIGHT_FACTOR
        found.append(Continuation(weight, track, stretch, fraction, speed))
    found.sort(key=lambda c: c.weight, reverse=True)
    return found[:MAX_TRACKS]


def _east(longitude: float, origin: float) -> float:
    """Degrees east of the origin, also across the date line."""
    d = longitude - origin
    return d - 360.0 if d > 180.0 else d + 360.0 if d < -180.0 else d


def _recorded_rest(c: Continuation, index: RoutePointIndex) -> list[tuple[_Track, int]]:
    """Tracks and first positions of what was recorded after the matching stretch, over midnight UTC as well."""
    rest = [(c.track, (c.stretch + 1) * STRIDE)]
    following = index.next_day(c.track)
    if following is not None:
        rest.append((following, 0))
    return rest


@dataclass(frozen=True, slots=True)
class _Onwards:
    """How one earlier flight went on. Prepared once, because everybody who watches the aircraft asks about it."""

    flight: Continuation
    latitude: float  # where it was in the same state
    longitude: float
    way: list[tuple[float, float, float]]  # seconds later, degrees north and east of there
    longest_km: float  # at most, between two of these points
    end: tuple[_Track, int] | None
    seconds: float  # how long it was seen from there on
    open: bool  # still under way


def _onwards(c: Continuation, horizon_s: float, now: float, index: RoutePointIndex) -> _Onwards:
    t0, lat0, lon0, _ = _state_at(c.track, c.stretch, c.fraction)
    until = min(now, t0 + horizon_s * 1.3)
    seconds: list[float] = [0.0]
    norths: list[float] = [0.0]
    easts: list[float] = [0.0]
    end: tuple[_Track, int] | None = None
    for track, first in _recorded_rest(c, index):
        times = track.points[first::STRIDE]
        count = bisect_left(times, until)
        if count:
            last = first + count * STRIDE
            seconds += [t - t0 for t in times[:count]]
            norths += [latitude - lat0 for latitude in track.points[first + 1 : last : STRIDE]]
            easts += [_east(longitude, lon0) for longitude in track.points[first + 2 : last : STRIDE]]
            end = track, last - STRIDE
    longest_km = math.hypot(
        max(map(abs, map(sub, norths[1:], norths)), default=0.0) * _KM_PER_DEG_LAT, max(map(abs, map(sub, easts[1:], easts)), default=0.0)
        * _KM_PER_DEG_LON * math.cos(math.radians(lat0)),
    )
    return _Onwards(
        c, lat0, lon0, list(zip(seconds[1:], norths[1:], easts[1:])), longest_km, end, seconds[-1],
        seconds[-1] < horizon_s and now - (t0 + seconds[-1]) <= 240.0,
    )


def _closest_approach(
    o: _Onwards, latitude: float, longitude: float, radius_km: float, horizon_s: float, index: RoutePointIndex
) -> tuple[float, float] | None:
    """Closest distance and seconds until then, or None when nobody knows whether that flight came over.

    That is so while it is still under way, and also when it was lost in the air while it was still coming closer.
    """
    kx, ky = _KM_PER_DEG_LON * math.cos(math.radians(latitude)), _KM_PER_DEG_LAT
    d_lon, d_lat = _east(o.longitude, longitude), o.latitude - latitude
    px, py, ps = d_lon * kx, d_lat * ky, 0.0
    best_km, best_s = math.hypot(px, py), 0.0
    # A stretch whose end is further away than this cannot come closer than what was found already.
    slack = 1.1 * o.longest_km + 0.1
    far = (best_km + slack) ** 2
    for seconds, north, east in o.way:
        x, y = (d_lon + east) * kx, (d_lat + north) * ky
        if x * x + y * y <= far:
            dx, dy = x - px, y - py
            square = dx * dx + dy * dy
            if square > 1e-6:
                f = max(0.0, min(1.0, -(px * dx + py * dy) / square))
                km = math.hypot(px + f * dx, py + f * dy)
                if km < best_km:
                    best_km, best_s = km, ps + f * (seconds - ps)
                    far = (best_km + slack) ** 2
        px, py, ps = x, y, seconds
    receding = math.hypot(px, py) >= best_km + 0.5
    if best_km <= radius_km and receding:
        return best_km, best_s
    if o.open:
        return None
    if best_km > radius_km and not receding and o.seconds < horizon_s:
        landed = index.landing(*o.end) if o.end is not None else None
        if landed is None:
            return None
        # The last bit from there to the runway was not recorded. It may have led past the user.
        dx, dy = _east(landed[1], longitude) * kx - px, (landed[0] - latitude) * ky - py
        square = dx * dx + dy * dy
        f = max(0.0, min(1.0, -(px * dx + py * dy) / square)) if square > 1e-6 else 0.0
        if math.hypot(px + f * dx, py + f * dy) <= radius_km:
            return None
    return best_km, best_s


def weighted_median(values: list[tuple[float, float]]) -> float:
    values = sorted(values)
    half, reached = sum(w for _, w in values) / 2.0, 0.0
    for value, weight in values:
        reached += weight
        if reached >= half:
            return value
    return values[-1][0]


def _path(
    c: Continuation, latitude: float, longitude: float, pace: float, until_s: float, index: RoutePointIndex
) -> list[tuple[float, float, float, float | None]]:
    """The recorded way onwards, moved over to where the aircraft really is."""
    t0, lat0, lon0, alt0 = _state_at(c.track, c.stretch, c.fraction)
    out = [(0.0, latitude, longitude, None if alt0 != alt0 else alt0)]
    for track, first in _recorded_rest(c, index):
        p = track.points
        for a in range(first, len(p), STRIDE):
            seconds = (p[a] - t0) * pace
            shift = max(0.0, 1.0 - seconds / 120.0)
            out.append((
                seconds,
                p[a + 1] + (latitude - lat0) * shift,
                p[a + 2] + (longitude - lon0) * shift,
                None if p[a + 3] != p[a + 3] else p[a + 3],
            ))
            if seconds > until_s:
                return out
    return out


def _way(
    flights: list[tuple[Continuation, float, float]], latitude: float, longitude: float, radius_km: float, index: RoutePointIndex
) -> Way | None:
    """What these flights did, shown by the most typical one of them."""
    if not flights:
        return None
    closest = weighted_median([(km, c.weight) for c, km, _ in flights])
    seconds = weighted_median([(s, c.weight) for c, _, s in flights])
    typical, _, own_s = min(
        flights, key=lambda row: abs(row[1] - closest) / radius_km + abs(row[2] - seconds) / (60.0 + seconds) - 0.2 * min(1.0, row[0].weight)
    )
    pace = min(1.4, max(0.7, seconds / own_s)) if own_s > 20.0 else 1.0
    return Way(closest, seconds, _path(typical, latitude, longitude, pace, seconds + 240.0, index))


def traffic_from_here(
    *,
    latitude: float,
    longitude: float,
    heading_deg: float,
    speed_kts: float,
    altitude_m: float | None,
    now: float,
    callsign: str = "",
    horizon_s: float = 900.0,
    index: RoutePointIndex = route_point_index,
) -> list[_Onwards]:
    """How comparable flights went on from here: the part of a forecast that does not depend on who watches."""
    return [
        _onwards(c, horizon_s, now, index) for c in continuations(
            latitude=latitude, longitude=longitude, heading_deg=heading_deg, speed_kts=speed_kts, altitude_m=altitude_m, now=now,
            callsign=callsign, index=index,
        )
    ]


def forecast(
    *,
    latitude: float,
    longitude: float,
    heading_deg: float,
    speed_kts: float,
    altitude_m: float | None,
    observer_lat: float,
    observer_lon: float,
    radius_km: float,
    now: float,
    callsign: str = "",
    horizon_s: float = 900.0,
    index: RoutePointIndex = route_point_index,
    traffic: list[_Onwards] | None = None,
) -> FlowForecast | None:
    """Forecast one aircraft's closest approach to one place from comparable recorded tracks.

    ``traffic`` is the result of ``traffic_from_here`` when it is known already.
    """
    if traffic is None:
        traffic = traffic_from_here(
            latitude=latitude, longitude=longitude, heading_deg=heading_deg, speed_kts=speed_kts, altitude_m=altitude_m, now=now,
            callsign=callsign, horizon_s=horizon_s, index=index,
        )
    comes: list[tuple[Continuation, float, float]] = []
    misses: list[tuple[Continuation, float, float]] = []
    for onwards in traffic:
        c = onwards.flight
        outcome = _closest_approach(onwards, observer_lat, observer_lon, radius_km, horizon_s, index)
        if outcome is None:
            continue
        km, seconds = outcome
        seconds *= (c.speed_kts / max(speed_kts, 60.0)) ** SPEED_EXPONENT
        (comes if km <= radius_km and seconds <= horizon_s else misses).append((c, km, seconds))
    if not comes and not misses:
        return None
    hit, miss = sum(c.weight for c, _, _ in comes), sum(c.weight for c, _, _ in misses)
    return FlowForecast(
        probability=hit / (hit + miss),
        evidence=hit + miss,
        tracks=len(comes) + len(misses),
        coming=_way(comes, latitude, longitude, radius_km, index),
        away=_way(misses, latitude, longitude, radius_km, index),
    )


def _projected_points(
    way: Way, observer_lat: float, observer_lon: float, observer_altitude_m: float | None, step_s: int = 3
) -> list[ProjectedPoint]:
    points: list[ProjectedPoint] = []
    second = 0
    for (t0, lat0, lon0, alt0), (t1, lat1, lon1, alt1) in zip(way.path, way.path[1:]):
        if t1 <= t0:
            continue
        heading = bearing_deg(lat0, lon0, lat1, lon1)
        while second <= t1:
            f = max(0.0, (second - t0) / (t1 - t0))
            lat, lon = lat0 + f * (lat1 - lat0), lon0 + f * _east(lon1, lon0)
            altitude = alt0 + f * (alt1 - alt0) if alt0 is not None and alt1 is not None else None
            km = haversine_km(lat, lon, observer_lat, observer_lon)
            slant = math.hypot(km, abs(altitude - (observer_altitude_m or 0.0)) / 1000.0) if altitude is not None else km
            points.append(ProjectedPoint(float(second), lat, lon, km, slant, altitude, heading))
            second += step_s
    return points


class LiveFlow:
    """Applies the forecast to live predictions, at a cost the five-second alert loop can afford."""

    REUSE_S = 15.0
    REFRESH_S = 60.0

    def __init__(self, index: RoutePointIndex = route_point_index) -> None:
        self._index = index
        self._known: dict[tuple[Any, str], tuple[float, FlowForecast | None, bool]] = {}
        self._traffic: dict[str, tuple[float, list[_Onwards]]] = {}  # by aircraft, for everybody who watches it
        self._refreshed = self._tidied = -math.inf
        self._task: asyncio.Task | None = None

    def keep_fresh(self, path: Path) -> None:
        """Read new positions in a thread, at most once a minute. Called from the alert loop."""
        now = time.monotonic()
        if now - self._refreshed < self.REFRESH_S or (self._task is not None and not self._task.done()) or not path.is_file():
            return
        self._refreshed = now
        self._task = asyncio.create_task(asyncio.to_thread(self._refresh, path), name="traffic-flow-refresh")

    def _tidy(self, now: float) -> None:
        """What was prepared for one report of an aircraft is large and of no use once the next one is there."""
        self._tidied = now
        for name in [name for name, (at, _) in self._traffic.items() if now - at > 2.0 * self.REUSE_S]:
            del self._traffic[name]
        for key, (at, flow, expected) in list(self._known.items()):
            if now - at > STILL_S:
                del self._known[key]
            elif flow is not None and now - at > 2.0 * self.REUSE_S:
                self._known[key] = at, None, expected

    def _refresh(self, path: Path) -> None:
        try:
            self._index.refresh(path)
        except Exception as exc:
            logger.warning("traffic_flow_refresh_failed error=%s", type(exc).__name__)

    def refine(
        self,
        prediction: TrajectoryPrediction,
        samples: list[Any],
        *,
        aircraft_id: str,
        callsign: str,
        observer: Any,
        observer_lat: float,
        observer_lon: float,
        radius_km: float,
        observer_altitude_m: float | None = None,
        altitude_relevance: bool = True,
        now: float | None = None,
    ) -> TrajectoryPrediction:
        now = time.time() if now is None else now
        if (
            prediction.stale or prediction.already_passed or prediction.time_to_cpa_s is None or len(samples) < 3
            or prediction.current_distance_km <= radius_km + 3.0
        ):
            return prediction
        latest = samples[-1]
        speed = latest.speed_kts
        if latest.heading_deg is None or speed is None or speed < 110.0:
            return prediction
        key = (observer, aircraft_id)
        looked_at, flow, expected = self._known.get(key, (-math.inf, None, False))
        if now - looked_at > self.REUSE_S:
            if not 0.0 <= now - self._tidied < self.REUSE_S:
                self._tidy(now)
            here = {
                "latitude": latest.latitude, "longitude": latest.longitude, "heading_deg": latest.heading_deg, "speed_kts": speed,
                "altitude_m": latest.altitude_m, "now": now, "callsign": callsign, "index": self._index,
            }
            seen_at, traffic = self._traffic.get(aircraft_id, (math.nan, []))
            if seen_at != latest.timestamp:
                traffic = traffic_from_here(**here)
                self._traffic[aircraft_id] = latest.timestamp, traffic
            flow = forecast(**here, observer_lat=observer_lat, observer_lon=observer_lon, radius_km=radius_km, traffic=traffic)
            enough = STILL_COMES if expected and now - looked_at < STILL_S else COMES
            expected = bool(flow and flow.usable and flow.probability >= enough)
            looked_at = latest.timestamp
            self._known[key] = (looked_at, flow, expected)
        if flow is None or not flow.usable:
            return prediction
        elapsed = max(0.0, now - looked_at)
        if expected and flow.coming is not None:
            return self._coming(prediction, samples, flow, elapsed, observer_lat, observer_lon, radius_km, observer_altitude_m, altitude_relevance, now)
        if (
            flow.probability <= STAYS_AWAY and prediction.enters_alert_radius
            and prediction.time_to_cpa_s > MIN_LEAD_TO_RULE_OUT_S and flow.away is not None and flow.away.closest_km > radius_km
        ):
            return replace(
                prediction, state="Will not approach", enters_alert_radius=False, radius_entry_s=None,
                projected_closest_km=flow.away.closest_km, projected_closest_slant_km=None, projected_closest_3d_km=None,
                projected_closest_3d_lower_bound_km=None, time_to_3d_cpa_s=None,
                confidence_score=max(prediction.confidence_score, 0.60),
                reason=f"{flow.tracks} earlier flights from this position turned off before the alert radius",
            )
        return prediction

    @staticmethod
    def _coming(prediction, samples, flow, elapsed, observer_lat, observer_lon, radius_km, observer_altitude_m, altitude_relevance, now):
        path = [p for p in _projected_points(flow.coming, observer_lat, observer_lon, observer_altitude_m) if p.seconds >= elapsed]
        for p in path:
            p.seconds -= elapsed
        if len(path) < 3:
            return prediction
        eta = max(0.0, flow.coming.seconds - elapsed)
        entry = next((p.seconds for p in path if p.horizontal_km <= radius_km), max(0.0, eta - radius_km / (samples[-1].speed_kts * KNOTS_TO_KM_S)))
        nearest = min(path, key=lambda p: p.horizontal_km)
        near = assess_proximity_3d(
            path=path, samples=samples, alert_radius_km=radius_km, age_s=max(0.0, now - samples[-1].timestamp),
            observer_altitude_m=observer_altitude_m, step_s=3.0,
        )
        too_high = bool(altitude_relevance and near.suppress_horizontal_entry)
        score = min(0.95, max(prediction.confidence_score if prediction.enters_alert_radius else 0.0, 0.30 + 0.60 * flow.probability))
        return replace(
            prediction,
            state="Will not approach" if too_high else "Passing nearby" if eta <= 30 else "Approaching",
            confidence="High" if score >= 0.78 else "Medium" if score >= 0.58 else "Low",
            confidence_score=score,
            projected_closest_km=flow.coming.closest_km,
            projected_closest_slant_km=nearest.slant_km,
            time_to_cpa_s=eta,
            radius_entry_s=min(entry, eta),
            enters_alert_radius=not too_high,
            turning_away=False,
            reason=near.reason if too_high else f"{flow.tracks} earlier flights from this position show the way it usually continues",
            path=path,
            current_vertical_separation_m=near.current_vertical_separation_m,
            projected_closest_3d_km=near.projected_closest_3d_km,
            projected_closest_3d_lower_bound_km=near.projected_closest_3d_lower_bound_km,
            time_to_3d_cpa_s=near.time_to_3d_cpa_s,
            horizontal_at_3d_cpa_km=near.horizontal_at_3d_cpa_km,
            vertical_at_3d_cpa_m=near.vertical_at_3d_cpa_m,
            three_d_available=near.available,
            observer_altitude_known=near.observer_altitude_known,
            altitude_confidence=near.altitude_confidence,
            altitude_uncertainty_m=near.altitude_uncertainty_m,
            altitude_relevance_applied=too_high,
            altitude_relevance_reason=near.reason,
        )


live_flow = LiveFlow()
