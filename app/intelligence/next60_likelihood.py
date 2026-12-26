"""How likely is a predicted pass to really happen?

Next 60 used to list a flight as soon as its number had been seen near the observer once or twice,
and drew every distant aircraft's current track as a straight line. Checked against recorded
traffic, about one learned row in four came true. This module gives each row a probability so
that only rows that usually come true are shown.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
import math

from .next60_clock import LocalClock
from .next60_passes import FEED_FLIGHTS, Pass, corridor_km

DAY_S = 86400.0
SAME_FLIGHT_S = 2700.0  # a pass this close to the usual time counts as the same daily flight
COVERED_WINDOW_S = 7200.0  # checked on recorded traffic against one, one and a half and three hours
COVERED_MIN_PASSES = 3  # fewer passes than this at that hour means the receiver feed was down
TODAY_LOOKBACK_S = 10800.0
ALREADY_FLOWN_S = 8 * 3600.0
SETTLED_S = 900.0  # give a flight this long after its usual time before calling it absent
ALIKE_SPAN = 0.25  # flights whose records differ by less than this are comparable
# On recorded traffic (126 forecasts) flights given 50 to 60 % came in only 42 % of cases, the next step up in 53 %.
MIN_LEARNED_PROBABILITY = 0.60
MIN_LINE_PROBABILITY = 0.40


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

    A day here is the 24 hours around the present moment, one, two or more days ago. It does not
    matter where midnight falls. ``receivers_worked`` says that flights were recorded in the area
    in the last hours, so that when none of the usual ones came over, they really stayed away.
    """

    def __init__(
        self, passes: Iterable[Pass], *, now: datetime, radius_km: float = math.inf, clock: LocalClock | None = None,
        receivers_worked: bool = False,
    ) -> None:
        self.now = now.timestamp()
        corridor = corridor_km(radius_km)
        self.of: dict[str, dict[int, list[tuple[float, Pass]]]] = defaultdict(dict)  # flight, day, seconds from now with the pass
        by_day: dict[int, list[float]] = defaultdict(list)
        due: dict[int, set[str]] = defaultdict(set)
        self._recent: set[str] = set()
        for p in passes:
            age_s = self.now - p.at
            if age_s < 0.0 or p.km > corridor:
                continue
            inside = p.km <= radius_km
            if inside and age_s <= TODAY_LOOKBACK_S:
                self._recent.add(p.callsign)
            age_s -= clock.shift(p.at) if clock is not None else 0.0
            day = int((age_s + DAY_S / 2.0) // DAY_S)
            if day <= 0:
                continue  # today is what we compare with, not evidence about earlier days
            offset = day * DAY_S - age_s
            by_day[day].append(offset)
            if self._due_recently(offset):
                due[day].add(p.callsign)
            self.of[p.callsign].setdefault(day, []).append((offset, p))
        self._radius_km = radius_km
        self._by_day = {day: sorted(offsets) for day, offsets in by_day.items()}
        self._today_counts = receivers_worked or len(self._recent) >= FEED_FLIGHTS
        self._day_weight = {day: self._came_again(due.get(day, set())) for day in self._by_day}
        self._outcomes = self._recent_outcomes()

    @staticmethod
    def _due_recently(offset: float) -> bool:
        """Was a flight with this usual time due in the last three hours, delays aside?"""
        return SETTLED_S <= -offset <= TODAY_LOOKBACK_S

    def _came_again(self, due: set[str]) -> float:
        if len(due) < COVERED_MIN_PASSES or not self._today_counts:
            return 0.5
        return max(0.02, len(due & self._recent) / len(due))

    def _record(self, callsign: str, offset: float) -> tuple[float, int, int]:
        """Weighted share of covered days on which the flight came, with the plain day counts."""
        nearby = {
            day: bisect_right(offsets, offset + COVERED_WINDOW_S) - bisect_left(offsets, offset - COVERED_WINDOW_S)
            for day, offsets in self._by_day.items()
        }
        needed = min(COVERED_MIN_PASSES, max(nearby.values(), default=0))  # quiet places see one flight an hour
        covered = [day for day, count in nearby.items() if count and count >= needed]
        days = self.of.get(callsign, {})
        passed = [
            day for day in covered
            if any(abs(other - offset) <= SAME_FLIGHT_S and p.km <= self._radius_km for other, p in days.get(day, ()))
        ]
        share = sum(self._day_weight[day] for day in passed) / sum(self._day_weight[day] for day in covered) if covered else 0.0
        return share, len(passed), len(covered)

    def _recent_outcomes(self) -> list[tuple[float, bool]]:
        """For flights due in the last three hours: how regular they were, and whether they came."""
        if not self._today_counts:
            return []
        out = []
        for callsign, days in self.of.items():
            offsets = sorted(offset for rows in days.values() for offset, p in rows if p.km <= self._radius_km)
            if len(offsets) >= 2 and self._due_recently(usual := offsets[len(offsets) // 2]):
                out.append((self._record(callsign, usual)[0], callsign in self._recent))
        return out

    def likelihood(self, callsign: str, offset: float) -> PassLikelihood:
        """The chance that this flight passes about that many seconds from now."""
        share, passed, covered = self._record(callsign, offset)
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
