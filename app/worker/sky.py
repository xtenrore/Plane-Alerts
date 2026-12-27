"""The newest known state of every aircraft, fed by every answer from every source.

Areas overlap and flights are also followed by number, so the same aircraft arrives more than once.
Whatever is newest counts, for everybody. An aircraft that is missing from one answer stays known for a while.
"""
from __future__ import annotations

from dataclasses import dataclass
import logging
import math
from typing import TYPE_CHECKING, Any, Iterable

if TYPE_CHECKING:
    from app.worker.scale_v53 import SpatialIndex

logger = logging.getLogger(__name__)

KEEP_S = 75.0  # an aircraft without a new report stays known this long
MAX_AIRCRAFT = 40_000
MAIN_SOURCE = "adsb.fi"
SOURCE_SILENT_S = 10.0  # another source is believed at once when the usual one has said nothing for this long
MAIN_SOURCE_BACK_S = 4.0
SOURCE_CONFIRMATIONS = 3
MAX_CARRY_S = 60.0
MAX_TURN_S = 20.0

_KM_PER_DEG = 111.2


def flat_km(latitude: float, longitude: float, from_latitude: float, from_longitude: float) -> tuple[float, float]:
    """East and north distance. Good to half a percent within a few hundred kilometres, and cheap."""
    east = ((longitude - from_longitude + 180.0) % 360.0 - 180.0) * _KM_PER_DEG * math.cos(math.radians((latitude + from_latitude) / 2.0))
    return east, (latitude - from_latitude) * _KM_PER_DEG


def closest_seen_km(samples: list[Any], latitude: float, longitude: float, *, since: float, default: float) -> float:
    """How close an aircraft came after ``since``. Between two reports it flew the line between them."""
    if since <= 0.0:
        return default
    track = [flat_km(s.latitude, s.longitude, latitude, longitude) for s in samples if s.timestamp > since]
    if not track:
        return default
    before = [s for s in samples if s.timestamp <= since]
    if before:
        track.insert(0, flat_km(before[-1].latitude, before[-1].longitude, latitude, longitude))
    closest = math.hypot(*track[-1])
    for (x, y), (x1, y1) in zip(track, track[1:]):
        dx, dy = x1 - x, y1 - y
        length = dx * dx + dy * dy
        part = max(0.0, min(1.0, -(x * dx + y * dy) / length)) if length > 1e-9 else 0.0
        closest = min(closest, math.hypot(x + part * dx, y + part * dy))
    return closest


def carried(latitude: float, longitude: float, course_deg: float, km: float) -> tuple[float, float]:
    """The point that many kilometres further on this course."""
    course = math.radians(course_deg)
    ahead = max(-90.0, min(90.0, latitude + km * math.cos(course) / _KM_PER_DEG))
    east = km * math.sin(course) / (_KM_PER_DEG * max(0.01, math.cos(math.radians((latitude + ahead) / 2.0))))
    return ahead, (longitude + east + 180.0) % 360.0 - 180.0


def moved_forward(aircraft: Any, now: float, most_s: float = MAX_CARRY_S) -> Any:
    """The aircraft where it should be by now. Under load a report can be half a minute old."""
    if aircraft.timestamp is None:
        return aircraft
    age = max(0.0, now - float(aircraft.timestamp))
    update: dict[str, Any] = {"position_age_s": age}
    if aircraft.velocity is not None and aircraft.heading is not None and aircraft.on_ground is not True and age >= 0.5:
        seconds = min(age, most_s)
        course = aircraft.heading + 0.5 * (aircraft.turn_rate or 0.0) * min(seconds, MAX_TURN_S)
        update["latitude"], update["longitude"] = carried(aircraft.latitude, aircraft.longitude, course, aircraft.velocity * seconds / 1000.0)
        if aircraft.altitude is not None and aircraft.vertical_rate_mps is not None:
            update["altitude"] = max(0.0, aircraft.altitude + aircraft.vertical_rate_mps * seconds)
    return aircraft.model_copy(update=update)


@dataclass(slots=True)
class Known:
    aircraft: Any
    reported_at: float
    source: str
    rival: str = ""
    rival_reports: int = 0


class Sky:
    def __init__(self) -> None:
        self.known: dict[str, Known] = {}
        self.news: dict[str, Known] = {}  # new since the last round, near somebody
        self._types: dict[str, str] = {}

    def take(self, aircraft: Iterable[Any], now: float, index: SpatialIndex) -> list[Any]:
        """Keep the reports that are new and believable. Returns those.

        Only aircraft near somebody get a track. Far more of them are in the pictures.
        """
        from app.worker import monitor

        accepted = []
        for ac in aircraft:
            key = str(getattr(ac, "icao24", "") or "").lower().strip()
            if not key or not ac.has_position or (ac.timestamp is None and ac.position_age_s is None):
                continue
            sample = monitor._sample(ac, now)
            if now - sample.timestamp > KEEP_S:
                continue
            known = self.known.get(key)
            if known is not None and (sample.timestamp <= known.reported_at + 0.2 or not self._source_believed(key, known, ac, sample.timestamp)):
                continue
            near = index.watched(ac.latitude, ac.longitude)
            if near:
                before = monitor._history.get(key)
                if not monitor._accepted_latest(sample, monitor._history.add(key, sample)):
                    self._log_outlier(key, before, sample)
                    continue
            ac = self._with_known_type(key, ac, sample.timestamp)
            self.known[key] = Known(ac, sample.timestamp, str(ac.source or ""))
            if near:
                self.news[key] = self.known[key]
            accepted.append(ac)
        return accepted

    def start_tracks(self, keys: Iterable[str]) -> None:
        """Somebody new is watching: aircraft that nobody was near to before get their first track point."""
        from app.worker import monitor

        for key in keys:
            if key in self.known and not monitor._history.get(key):
                monitor._history.add(key, monitor._sample(self.known[key].aircraft, self.known[key].reported_at))

    def take_news(self) -> list[Any]:
        news, self.news = self.news, {}
        return [known.aircraft for known in news.values()]

    def _with_known_type(self, key: str, ac: Any, reported_at: float) -> Any:
        update = {} if ac.timestamp == reported_at else {"timestamp": reported_at}
        if ac.aircraft_type not in ("", "UNKNOWN"):
            self._types.pop(key, None)
            self._types[key] = ac.aircraft_type
            if len(self._types) > MAX_AIRCRAFT:
                del self._types[next(iter(self._types))]
        elif key in self._types:
            update["aircraft_type"] = self._types[key]
        return ac.model_copy(update=update) if update else ac

    @staticmethod
    def _source_believed(key: str, known: Known, ac: Any, reported_at: float) -> bool:
        """Sources differ a little in place and time, and hopping between them looks like a turn.

        So an aircraft stays with its source until that one has gone quiet or another one was there three times in a row.
        A receiver of our own is always believed.
        """
        source = str(ac.source or "")
        if source in (known.source, "local", "") or not known.source:
            known.rival, known.rival_reports = "", 0
            return True
        if reported_at - known.reported_at >= (MAIN_SOURCE_BACK_S if source == MAIN_SOURCE and known.source != "local" else SOURCE_SILENT_S):
            return True
        if known.source == "local":
            return False
        known.rival_reports = known.rival_reports + 1 if known.rival == source else 1
        known.rival = source
        return known.rival_reports >= SOURCE_CONFIRMATIONS

    @staticmethod
    def _log_outlier(key: str, before: list[Any], sample: Any) -> None:
        from app.worker.geo import haversine

        jump = haversine(before[-1].latitude, before[-1].longitude, sample.latitude, sample.longitude) if before else -1.0
        logger.warning("adsb_outlier_rejected icao=%s jump_km=%.2f sample_age=%.1f", key, jump, sample.position_age_s)

    def prune(self, now: float) -> None:
        for key in [key for key, known in self.known.items() if now - known.reported_at > KEEP_S]:
            del self.known[key]
        while len(self.known) > MAX_AIRCRAFT:
            del self.known[next(iter(self.known))]
