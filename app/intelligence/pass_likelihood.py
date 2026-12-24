"""How likely is a predicted pass to really happen?

Next 60 used to list a flight as soon as its number had been seen near the observer once or twice,
and drew every distant aircraft's current track as a straight line. Checked against recorded
traffic, about one learned row in four came true. This module gives each row a probability so
that only rows that usually come true are shown.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
from typing import Any

DAY_S = 86400.0
SAME_FLIGHT_S = 2700.0  # a pass this close to the usual time counts as the same daily flight
COVERED_WINDOW_S = 3600.0
COVERED_MIN_PASSES = 3  # fewer passes than this at that hour means the receiver feed was down
TODAY_LOOKBACK_S = 10800.0
ALREADY_FLOWN_S = 8 * 3600.0
SETTLED_S = 900.0  # give a flight this long after its usual time before calling it absent
ALIKE_SPAN = 0.25  # flights whose records differ by less than this are comparable
MIN_LEARNED_PROBABILITY = 0.50
MIN_LINE_PROBABILITY = 0.40


def circular_gap_s(a: float, b: float) -> float:
    """Shortest distance between two times of day."""
    return abs((a - b + DAY_S / 2) % DAY_S - DAY_S / 2)


@dataclass(frozen=True, slots=True)
class PassLikelihood:
    probability: float
    days_passed: int
    days_covered: int

    @property
    def worth_showing(self) -> bool:
        return self.probability >= MIN_LEARNED_PROBABILITY


class PassHistory:
    """Earlier passes at one place, checked against how today has gone so far.

    Which side of a city the traffic uses changes with the runway in use, and timetables change on
    holidays. So each earlier day counts by how many of its flights also came in the last three
    hours, and a flight's chance is what flights with a similar record actually did in those hours.
    A day on which nothing was received at that hour is not held against a flight.
    """

    def __init__(self, passes: list[dict[str, Any]], *, now: datetime, radius_km: float | None = None) -> None:
        now_utc = now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
        midnight = datetime(now_utc.year, now_utc.month, now_utc.day, tzinfo=timezone.utc)
        self._now_sod = (now_utc - midnight).total_seconds()
        self._by_day: dict[str, list[tuple[str, float]]] = defaultdict(list)
        self._by_callsign: dict[str, dict[str, float]] = defaultdict(dict)
        self._flown: set[str] = set()
        self._recent: set[str] = set()
        for row in passes:
            callsign, day = str(row.get("callsign") or ""), str(row.get("utc_date") or "")
            try:
                sod = float(row["sod_seconds"])
                observed = datetime.fromisoformat(day).replace(tzinfo=timezone.utc) + timedelta(seconds=sod)
            except (KeyError, TypeError, ValueError):
                continue
            age_s = (now_utc - observed).total_seconds()
            if not callsign or age_s < 0:
                continue
            inside = radius_km is None or float(row.get("closest_km") or 0.0) <= radius_km
            if age_s <= ALREADY_FLOWN_S:
                self._flown.add(callsign)
            if age_s <= TODAY_LOOKBACK_S and inside:
                self._recent.add(callsign)
            if observed >= midnight:
                continue  # today is what we compare with, not evidence about earlier days
            self._by_day[day].append((callsign, sod))
            if inside:
                self._by_callsign[callsign][day] = sod
        self._day_weight = {day: self._came_again(rows) for day, rows in self._by_day.items()}
        self._outcomes = self._recent_outcomes()

    def _due_recently(self, sod: float) -> bool:
        """Was a flight with this usual time due in the last three hours, delays aside?"""
        return SETTLED_S <= (self._now_sod - sod) % DAY_S <= TODAY_LOOKBACK_S

    def _came_again(self, rows: list[tuple[str, float]]) -> float | None:
        due = {cs for cs, sod in rows if self._due_recently(sod)}
        if len(due) < COVERED_MIN_PASSES or len(self._recent) < COVERED_MIN_PASSES:
            return None
        return max(0.02, len(due & self._recent) / len(due))

    def _record(self, callsign: str, sod: float) -> tuple[float, int, int]:
        """Weighted share of covered days on which the flight came, with the plain day counts."""
        nearby = {
            day: sum(circular_gap_s(other, sod) <= COVERED_WINDOW_S for _, other in rows)
            for day, rows in self._by_day.items()
        }
        needed = min(COVERED_MIN_PASSES, max(nearby.values(), default=0))  # quiet places see one flight an hour
        covered = [day for day, count in nearby.items() if count and count >= needed]
        days = self._by_callsign.get(callsign, {})
        passed = [day for day in covered if day in days and circular_gap_s(days[day], sod) <= SAME_FLIGHT_S]
        weights = {day: self._day_weight[day] or 0.5 for day in covered}
        share = sum(weights[day] for day in passed) / sum(weights.values()) if covered else 0.0
        return share, len(passed), len(covered)

    def _recent_outcomes(self) -> list[tuple[float, bool]]:
        """For flights due in the last three hours: how regular they were, and whether they came."""
        if len(self._recent) < COVERED_MIN_PASSES:
            return []
        out = []
        for callsign, days in self._by_callsign.items():
            sods = sorted(days.values())
            sod = sods[len(sods) // 2]
            if len(sods) >= 2 and self._due_recently(sod):
                out.append((self._record(callsign, sod)[0], callsign in self._recent))
        return out

    def already_flown(self, callsign: str) -> bool:
        return callsign in self._flown

    def likelihood(self, callsign: str, predicted_sod: float) -> PassLikelihood:
        share, passed, covered = self._record(callsign, predicted_sod)
        if not passed:
            return PassLikelihood(0.0, passed, covered)
        # What flights with a similar record did in the last three hours decides, the most similar
        # first. On a quiet day there are few of them, so the plain share of days counts as two more.
        alike = [(1.0 - abs(other - share) / ALIKE_SPAN, came) for other, came in self._outcomes if abs(other - share) < ALIKE_SPAN]
        plain = passed / (covered + 1.0)
        chance = (sum(w for w, came in alike if came) + 2.0 * plain) / (sum(w for w, _ in alike) + 2.0)
        return PassLikelihood(chance, passed, covered)


def _normal_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def straight_track_probability(
    *,
    cross_track_km: float,
    along_track_km: float,
    radius_km: float,
    altitude_m: float | None,
    vertical_rate_mps: float | None,
) -> float:
    """Chance that an aircraft holding its present track still passes inside the radius.

    The sideways error grows with the distance left to fly. Cruising aircraft hold their track
    best. A descending aircraft is being turned towards a runway, so its present heading says
    very little: in recorded traffic one in seven such lines came true at any distance.
    """
    if vertical_rate_mps is not None and vertical_rate_mps <= -2.0:
        return 0.15
    drift = 0.15 if altitude_m is not None and altitude_m > 8000.0 else 0.30
    spread = 2.0 + drift * max(0.0, along_track_km)
    return _normal_cdf((radius_km - cross_track_km) / spread) - _normal_cdf((-radius_km - cross_track_km) / spread)


def confidence_label(probability: float) -> str:
    """Turn the chance of a live row into the three words the interfaces show."""
    return "High" if probability >= 0.70 else "Medium" if probability >= 0.50 else "Low"


def learned_confidence_label(probability: float) -> str:
    """Rows based only on the usual timetable are never called high confidence."""
    return "Medium" if probability >= 0.65 else "Low"
