"""Resilient ADS-B providers and deterministic multi-provider normalization."""
from __future__ import annotations

import abc
import asyncio
from collections import deque
import heapq
import itertools
import logging
import math
import os
import time
from typing import Any, Awaitable, Callable

import httpx

from app.aircraft.airframe_age import parse_built_year
from app.aircraft.api_keys import opensky_key_manager
from app.aircraft.models import NormalizedAircraft
from app.config import settings
from app.version import VERSION

logger = logging.getLogger(__name__)
_http_client: httpx.AsyncClient | None = None

# Who goes first when several want to ask the same source: alerts, somebody looking at a page,
# look-ups of single flights and routes, and last the Prediction Lab.
ALERTS, PAGES, LOOKUPS, LAB = range(4)
_KEPT_BACK = (0.0, 0.25, 0.4, 0.9)  # share of a daily allowance that each of them leaves to the ones before
_tickets = itertools.count()
TURN_WAIT_S = 2.0
REGION_SHARED_S = 10.0
_PARSE_IN_THREAD_BYTES = 40_000
_PUBLIC_PROVIDER_NAMES = ("adsb.lol", "adsb.fi", "airplanes.live", "adsb.one")
_STALE_POSITION_S = 30.0
_DYNAMIC_FIELD_SKEW_S = 8.0
_METADATA_MAX_AGE_S = 120.0


def _switched_on(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


class ProviderRateLimited(RuntimeError):
    def __init__(self, retry_after_s: float | None = None) -> None:
        super().__init__("provider rate limited")
        self.retry_after_s = retry_after_s


class MalformedProviderResponse(RuntimeError):
    pass


async def get_http_client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None or _http_client.is_closed:
        _http_client = httpx.AsyncClient(headers={"User-Agent": f"Plane-Alerts/{VERSION}", "Accept": "application/json, text/plain, */*"}, timeout=httpx.Timeout(connect=2.0, read=2.0, write=2.0, pool=2.0), limits=httpx.Limits(max_connections=100, max_keepalive_connections=20, keepalive_expiry=60.0), follow_redirects=True)
    return _http_client


async def close_http_client() -> None:
    global _http_client
    if _http_client is not None and not _http_client.is_closed:
        await _http_client.aclose()
    _http_client = None


def _percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(math.ceil(q * len(ordered))) - 1))
    return round(ordered[index], 1)


class DailyAllowance:
    """So many requests a day, spent evenly: a small store for bad moments that fills up again all day long."""

    def __init__(self, per_day: int) -> None:
        self.per_day = max(1, int(per_day))
        self.size = max(1.0, min(20.0, self.per_day / 24.0))
        self.left = self.size / 2.0
        self._at = time.monotonic()

    def wait_s(self, priority: int = ALERTS) -> float:
        """Seconds until a caller of this importance may take one."""
        now = time.monotonic()
        self.left = min(self.size, self.left + (now - self._at) * self.per_day / 86400.0)
        self._at = now
        missing = min(self.size, 1.0 + self.size * _KEPT_BACK[priority]) - self.left
        return missing * 86400.0 / self.per_day if missing > 1e-6 else 0.0


class AircraftDataProvider(abc.ABC):
    """One flight-data source and its gate. Whoever wants to ask books a turn first, and there is no way around it."""

    name = "base"
    is_unlimited = True
    enabled = True
    _min_interval = 0.0
    failure_threshold = 3
    base_cooldown_s = 10.0
    max_cooldown_s = 120.0
    outage_cooldown_s = 10.0
    auth_base_cooldown_s = 600.0
    auth_max_cooldown_s = 6 * 3600.0
    request_timeout_s = 8.0
    slowest_interval_s = 1.5

    def __init__(self) -> None:
        self.request_count = 0
        self.error_count = 0
        self.timeout_count = 0
        self.rate_limit_count = 0
        self.malformed_response_count = 0
        self.last_request_time = 0.0
        self.last_success_time = 0.0
        self.last_error = ""
        self.last_latency_ms: float | None = None
        self.last_aircraft_count = 0
        self.consecutive_failures = 0
        self.circuit_state = "closed"
        self.allowance: DailyAllowance | None = None
        self._last_request_mono = 0.0
        self._cooldown_until_mono = 0.0
        self._probe_until_mono = 0.0
        self._unsent: object | None = None
        self._line: list[tuple[int, int]] = []
        self._latencies_ms: deque[float] = deque(maxlen=64)
        self._recent_requests: deque[bool] = deque(maxlen=64)
        self._recent_position_stale: deque[bool] = deque(maxlen=512)
        self.unknown_freshness_count = 0

    @abc.abstractmethod
    async def get_aircraft_in_area(self, latitude: float, longitude: float, radius_nm: int = 250) -> list[NormalizedAircraft]: ...

    def _health_allows_request(self) -> bool:
        now = time.monotonic()
        if self.circuit_state == "open":
            if now < self._cooldown_until_mono:
                return False
            self.circuit_state = "half_open"
        # After trouble one question tries the way; the others wait for its answer.
        return self.circuit_state != "half_open" or now >= self._probe_until_mono

    def can_request_now(self, priority: int = ALERTS) -> bool:
        return self.time_until_ready_s(priority) <= 0.0

    def time_until_ready_s(self, priority: int = ALERTS) -> float:
        """Seconds until this source may be asked, or inf while it is switched off, refusing or out of order."""
        if not self.enabled or not self._health_allows_request():
            return math.inf
        wait = 0.0
        if self._min_interval and self._last_request_mono:
            wait = max(0.05 if self._unsent else 0.0, float(self._min_interval) - (time.monotonic() - self._last_request_mono))
        return max(wait, self.allowance.wait_s(priority)) if self.allowance is not None else wait

    def reserve(self, priority: int = ALERTS) -> bool:
        """Book the next turn if it is free. Checking and booking are one step, so two callers never go at once."""
        if not self.can_request_now(priority):
            return False
        if self.allowance is not None:
            self.allowance.left -= 1.0
        if self.circuit_state == "half_open":
            self._probe_until_mono = time.monotonic() + self.request_timeout_s
        self._record_request_started()
        return True

    async def take_turn(self, priority: int = ALERTS, max_wait_s: float = 2.0) -> bool:
        """Stand in line for a turn: the most important caller goes first, then whoever came first. True: it is booked."""
        ticket = (priority, next(_tickets))
        heapq.heappush(self._line, ticket)
        try:
            waited = 0.0
            while True:
                if self._line[0] == ticket and self.reserve(priority):
                    return True
                pause = max(0.02, self.time_until_ready_s(priority) + 0.003)
                if waited + pause > max_wait_s:
                    return False
                await asyncio.sleep(pause)
                waited += pause
        finally:
            self._line.remove(ticket)
            heapq.heapify(self._line)

    def _record_request_started(self) -> None:
        self.request_count += 1
        self.last_request_time = time.time()
        self._last_request_mono = time.monotonic()

    def record_success(self, latency_ms: float, aircraft: list[NormalizedAircraft]) -> None:
        self.last_success_time = time.time()
        self.last_error = ""
        self.last_latency_ms = round(latency_ms, 1)
        self.last_aircraft_count = len(aircraft)
        self.consecutive_failures = 0
        self.circuit_state = "closed"
        self._cooldown_until_mono = 0.0
        self._probe_until_mono = 0.0
        self._latencies_ms.append(latency_ms)
        self._recent_requests.append(True)
        for ac in aircraft:
            if not ac.has_position:
                continue
            age = _effective_age(ac)
            if math.isfinite(age):
                self._recent_position_stale.append(age > _STALE_POSITION_S)
            else:
                self.unknown_freshness_count += 1

    def record_failure(self, reason: str, *, timeout: bool = False, malformed: bool = False, rate_limited: bool = False, auth_rejected: bool = False, retry_after_s: float | None = None) -> None:
        self.error_count += 1
        self.last_error = reason
        self.consecutive_failures += 1
        self._recent_requests.append(False)
        if timeout:
            self.timeout_count += 1
        if malformed:
            self.malformed_response_count += 1
        if rate_limited:
            self.rate_limit_count += 1
        self._probe_until_mono = 0.0
        should_open = rate_limited or auth_rejected or self.consecutive_failures >= self.failure_threshold
        if not should_open:
            return
        # Refusals are answered with ever longer pauses. When the source just cannot be reached, a try
        # every few seconds harms nobody and the picture is back as soon as the connection is.
        if auth_rejected:
            cap, base, times = self.auth_max_cooldown_s, self.auth_base_cooldown_s, self.consecutive_failures - 1
        else:
            cap = self.max_cooldown_s if rate_limited else self.outage_cooldown_s
            base, times = self.base_cooldown_s, self.consecutive_failures - self.failure_threshold
        cooldown = min(cap, base * 2 ** max(0, min(10, times)))
        if rate_limited and 0.0 < self._min_interval < self.slowest_interval_s:
            self._min_interval += 0.05  # requests can bunch up on the way, so what is allowed on paper may be too fast
        if retry_after_s is not None:
            cooldown = max(cooldown, min(max(cap, self.max_cooldown_s), max(1.0, retry_after_s)))
        self.circuit_state = "open"
        self._cooldown_until_mono = time.monotonic() + cooldown

    @property
    def cooldown_remaining_s(self) -> float:
        return max(0.0, self._cooldown_until_mono - time.monotonic())

    def get_status(self) -> dict[str, Any]:
        stale_rate = sum(self._recent_position_stale) / len(self._recent_position_stale) if self._recent_position_stale else None
        recent_failures = sum(1 for ok in self._recent_requests if not ok)
        return {"name": self.name, "is_unlimited": self.is_unlimited, "request_count": self.request_count, "error_count": self.error_count, "timeout_count": self.timeout_count, "rate_limit_count": self.rate_limit_count, "malformed_response_count": self.malformed_response_count, "last_request_time": self.last_request_time, "last_success_time": self.last_success_time, "last_error": self.last_error, "last_latency_ms": self.last_latency_ms, "latency_p50_ms": _percentile(list(self._latencies_ms), 0.50), "latency_p95_ms": _percentile(list(self._latencies_ms), 0.95), "last_aircraft_count": self.last_aircraft_count, "recent_requests": len(self._recent_requests), "recent_failures": recent_failures, "stale_position_rate": round(stale_rate, 4) if stale_rate is not None else None, "unknown_freshness_count": self.unknown_freshness_count, "consecutive_failures": self.consecutive_failures, "circuit_state": self.circuit_state, "cooldown_remaining_s": round(self.cooldown_remaining_s, 1), "can_request_now": self.can_request_now()}


async def _parsed(parse: Callable[[Any], list[NormalizedAircraft]], response: httpx.Response, complaint: str) -> list[NormalizedAircraft]:
    """Read an answer. A busy region has a thousand aircraft, too much to work through on the event loop."""

    def read() -> list[NormalizedAircraft]:
        try:
            data = response.json()
        except Exception as exc:
            raise MalformedProviderResponse(f"invalid {complaint}JSON") from exc
        if not isinstance(data, dict):
            raise MalformedProviderResponse(f"{complaint}JSON root is not an object")
        return parse(data)

    return await asyncio.to_thread(read) if len(response.content) > _PARSE_IN_THREAD_BYTES else read()


class _V2Provider(AircraftDataProvider):
    base_url_setting = ""
    path_style = "point"

    def _base_url(self) -> str:
        return str(getattr(settings, self.base_url_setting)).rstrip("/")

    def _headers(self) -> dict[str, str]:
        return {}

    async def fetch(self, url: str, timeout_s: float) -> httpx.Response:
        """Send one request whose turn has been booked.

        A source counts requests when they arrive. Connecting or a busy server can delay one, so the pause runs
        from the moment it is really sent, and until then nobody else gets a turn.
        """
        this_one = self._unsent = object()

        async def on_the_wire(event: str, _info: Any) -> None:
            if event.endswith("send_request_headers.started") and self._unsent is this_one:
                self._unsent, self._last_request_mono = None, time.monotonic()

        try:
            client = await get_http_client()
            return await client.get(url, headers=self._headers(), timeout=timeout_s, extensions={"trace": on_the_wire})
        finally:
            if self._unsent is this_one:
                self._unsent = None

    async def _get(self, path: str) -> list[NormalizedAircraft]:
        response = await self.fetch(f"{self._base_url()}/{path}", self.request_timeout_s)
        if response.status_code == 429:
            raise ProviderRateLimited(_retry_after_seconds(response))
        response.raise_for_status()
        return await _parsed(lambda data: parse_adsb_response(data, source=self.name), response, "")

    async def get_aircraft_in_area(self, latitude: float, longitude: float, radius_nm: int = 250) -> list[NormalizedAircraft]:
        style = "lat/{}/lon/{}/dist/{}" if self.path_style == "latlon" else "point/{}/{}/{}"
        return await self._get(style.format(latitude, longitude, radius_nm))


class ADSBLolProvider(_V2Provider):
    """Without a key adsb.lol takes 500 requests a day from one address: a small backup, not a second source."""

    name = "adsb.lol"
    base_url_setting = "adsb_lol_base_url"
    _min_interval = 1.1

    def __init__(self) -> None:
        super().__init__()
        self._key = os.getenv("ADSB_LOL_API_KEY", "").strip()
        self.allowance = DailyAllowance(int(os.getenv("ADSB_LOL_REQUESTS_PER_DAY", "").strip() or 500))

    def _headers(self) -> dict[str, str]:
        return {"x-api-key": self._key} if self._key else {}


class ADSBFiProvider(_V2Provider):
    """The main source. adsb.fi takes one request a second from one address, whatever it is for."""

    name = "adsb.fi"
    base_url_setting = "adsb_fi_base_url"
    path_style = "latlon"
    base_cooldown_s = 5.0
    auth_base_cooldown_s = 60.0
    auth_max_cooldown_s = 1800.0
    _min_interval = 1.2  # a question can arrive a little earlier or later than it was sent

    def __init__(self) -> None:
        super().__init__()
        self._newer_address = False

    def _base_url(self) -> str:
        base = super()._base_url()
        return base.replace("/api/v2", "/api/v3") if self._newer_address else base

    async def get_aircraft_in_area(self, latitude: float, longitude: float, radius_nm: int = 250) -> list[NormalizedAircraft]:
        try:
            return await super().get_aircraft_in_area(latitude, longitude, radius_nm)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:  # moved: the next question goes to the other address
                self._newer_address = not self._newer_address
            raise

    async def get_flights(self, addresses: list[str]) -> list[NormalizedAircraft]:
        """Where are these aircraft, by their 24-bit addresses? One question covers many, anywhere in the world."""
        return await self._get(f"icao/{','.join(addresses)}")


class AirplanesLiveProvider(_V2Provider):
    """Off unless the owner switches it on: it refuses servers like ours, and its terms ask for users of 18 and over."""

    name = "airplanes.live"
    base_url_setting = "airplanes_live_base_url"
    _min_interval = 2.0

    def __init__(self) -> None:
        super().__init__()
        self.enabled = _switched_on("AIRPLANES_LIVE_ENABLED")


class ADSBOneProvider(_V2Provider):
    name = "adsb.one"
    base_url_setting = "adsb_one_base_url"
    _min_interval = 2.0


class LocalADSBProvider(AircraftDataProvider):
    name = "local"
    is_unlimited = True
    failure_threshold = 2
    base_cooldown_s = 5.0
    max_cooldown_s = 60.0
    _min_interval = 1.0

    def __init__(self) -> None:
        super().__init__()
        self._resolved_url = ""
        self.request_timeout_s = max(0.2, min(1.5, float(settings.local_adsb_timeout_seconds)))

    @property
    def configured(self) -> bool:
        return bool(str(settings.local_adsb_url or "").strip())

    def time_until_ready_s(self, priority: int = ALERTS) -> float:
        return super().time_until_ready_s(priority) if self.configured else math.inf

    def _candidate_urls(self) -> list[str]:
        configured = str(settings.local_adsb_url or "").strip().rstrip("/")
        if not configured:
            return []
        if configured.lower().endswith(".json"):
            return [configured]
        if self._resolved_url:
            return [self._resolved_url]
        return [f"{configured}/data/aircraft.json", f"{configured}/tar1090/data/aircraft.json", f"{configured}/aircraft.json"]

    async def get_aircraft_in_area(self, latitude: float, longitude: float, radius_nm: int = 250) -> list[NormalizedAircraft]:
        if not self.configured:
            return []
        client = await get_http_client()
        headers: dict[str, str] = {}
        auth = str(settings.local_adsb_auth_header or "").strip()
        if auth:
            headers["Authorization"] = auth
        last_status: int | None = None
        for url in self._candidate_urls():
            resp = await client.get(url, headers=headers, timeout=self.request_timeout_s)
            last_status = resp.status_code
            if resp.status_code == 404 and not str(settings.local_adsb_url).lower().strip().endswith(".json"):
                continue
            if resp.status_code == 429:
                raise ProviderRateLimited(_retry_after_seconds(resp))
            resp.raise_for_status()
            observations = await _parsed(lambda data: parse_local_receiver_response(data, source=self.name), resp, "local receiver ")
            self._resolved_url = url
            radius_km = max(0.0, float(radius_nm)) * 1.852
            return [
                ac
                for ac in observations
                if ac.has_position
                and _haversine_km(latitude, longitude, float(ac.latitude), float(ac.longitude)) <= radius_km
            ]
        if last_status == 404:
            request = httpx.Request("GET", str(settings.local_adsb_url))
            raise httpx.HTTPStatusError("local receiver aircraft JSON not found", request=request, response=httpx.Response(404, request=request))
        return []

    def get_status(self) -> dict[str, Any]:
        status = super().get_status()
        status.update({"configured": self.configured, "receiver_type": settings.local_adsb_receiver_type, "endpoint_resolved": bool(self._resolved_url)})
        return status


def opensky_bounding_boxes(latitude: float, longitude: float, radius_nm: int | float) -> list[dict[str, float]]:
    lat = float(latitude)
    lon = float(longitude)
    radius = max(0.0, float(radius_nm))
    if not math.isfinite(lat) or not -90.0 <= lat <= 90.0:
        raise ValueError("latitude must be between -90 and 90 degrees")
    if not math.isfinite(lon):
        raise ValueError("longitude must be finite")
    lon = ((lon + 180.0) % 360.0) - 180.0
    lat_offset = min(180.0, radius / 60.0)
    lamin = max(-90.0, lat - lat_offset)
    lamax = min(90.0, lat + lat_offset)
    if lamin <= -90.0 or lamax >= 90.0:
        return [{"lamin": lamin, "lamax": lamax, "lomin": -180.0, "lomax": 180.0}]
    cos_lat = abs(math.cos(math.radians(lat)))
    lon_offset = 180.0 if cos_lat < 1e-6 else min(180.0, lat_offset / cos_lat)
    if lon_offset >= 180.0:
        return [{"lamin": lamin, "lamax": lamax, "lomin": -180.0, "lomax": 180.0}]
    left = lon - lon_offset
    right = lon + lon_offset
    if left >= -180.0 and right <= 180.0:
        return [{"lamin": lamin, "lamax": lamax, "lomin": left, "lomax": right}]
    if right > 180.0:
        return [{"lamin": lamin, "lamax": lamax, "lomin": left, "lomax": 180.0}, {"lamin": lamin, "lamax": lamax, "lomin": -180.0, "lomax": right - 360.0}]
    return [{"lamin": lamin, "lamax": lamax, "lomin": left + 360.0, "lomax": 180.0}, {"lamin": lamin, "lamax": lamax, "lomin": -180.0, "lomax": right}]


def opensky_credits(box: dict[str, float]) -> int:
    """What OpenSky charges for one question, by its size in square degrees. The whole world costs four."""
    if not box:
        return 4
    size = (box["lamax"] - box["lamin"]) * (box["lomax"] - box["lomin"])
    return 1 if size <= 25.0 else 2 if size <= 100.0 else 3 if size <= 400.0 else 4


class OpenSkyProvider(AircraftDataProvider):
    name = "opensky"
    is_unlimited = False
    _min_interval = 5.0
    base_cooldown_s = 20.0
    max_cooldown_s = 180.0
    request_timeout_s = 20.0

    def time_until_ready_s(self, priority: int = ALERTS) -> float:
        if opensky_key_manager.all_exhausted or not opensky_key_manager.has_keys:
            return math.inf
        return super().time_until_ready_s(priority)

    async def _request_box(self, client: httpx.AsyncClient, url: str, params: dict[str, float], token: str) -> list[NormalizedAircraft]:
        resp = await client.get(url, params=params, headers={"Authorization": f"Bearer {token}"}, timeout=self.request_timeout_s)
        if resp.status_code == 401:
            new_token = await opensky_key_manager.refresh_current_token(token)
            if not new_token:
                raise httpx.HTTPStatusError("OpenSky token refresh failed", request=resp.request, response=resp)
            token = new_token
            resp = await client.get(url, params=params, headers={"Authorization": f"Bearer {token}"}, timeout=self.request_timeout_s)
        if resp.status_code == 429:
            opensky_key_manager.mark_rate_limited(token)
            raise ProviderRateLimited(_retry_after_seconds(resp))
        resp.raise_for_status()
        opensky_key_manager.record_request(token, opensky_credits(params))
        return await _parsed(self._parse, resp, "OpenSky ")

    async def _ask_boxes(self, boxes: list[dict[str, float]]) -> list[NormalizedAircraft]:
        token = await opensky_key_manager.get_bearer_token()
        if token is None:
            raise ConnectionError("no OpenSky token")
        client = await get_http_client()
        url = f"{settings.opensky_base_url}/states/all"
        newest: dict[str, NormalizedAircraft] = {}
        for rows in await asyncio.gather(*(self._request_box(client, url, box, token) for box in boxes)):
            for ac in rows:
                current = newest.get(ac.icao24)
                if current is None or _effective_age(ac) < _effective_age(current):
                    newest[ac.icao24] = ac
        return list(newest.values())

    async def get_aircraft_in_area(self, latitude: float, longitude: float, radius_nm: int = 250) -> list[NormalizedAircraft]:
        return await self._ask_boxes(opensky_bounding_boxes(latitude, longitude, radius_nm))

    async def get_world(self) -> list[NormalizedAircraft]:
        return await self._ask_boxes([{}])

    @staticmethod
    def _parse(data: dict[str, Any]) -> list[NormalizedAircraft]:
        out: list[NormalizedAircraft] = []
        received_at = time.time()
        for sv in data.get("states") or []:
            if not isinstance(sv, (list, tuple)) or len(sv) < 17:
                continue
            try:
                latitude = _number(sv[6]); longitude = _number(sv[5])
                if not _valid_coordinates(latitude, longitude, allow_missing=True):
                    continue
                observed_at = _epoch_seconds(sv[3])
                if observed_at is not None and observed_at > received_at + 5.0:
                    observed_at = None
                age = max(0.0, received_at - observed_at) if observed_at is not None else None
                raw_alt = _number(sv[7])
                on_ground = sv[8] if isinstance(sv[8], bool) else (False if raw_alt is not None else None)
                values = {"callsign": sv[1], "origin_country": sv[2], "latitude": latitude, "longitude": longitude, "altitude": sv[7], "on_ground": on_ground, "velocity": sv[9], "heading": sv[10], "vertical_rate_mps": sv[11]}
                out.append(NormalizedAircraft(icao24=(sv[0] or "").lower().strip(), callsign=(sv[1] or "").strip(), origin_country=sv[2] or "", latitude=latitude, longitude=longitude, altitude=raw_alt, on_ground=on_ground, velocity=_number(sv[9]), heading=_number(sv[10]), vertical_rate_mps=_number(sv[11]), position_age_s=age, source_freshness_s=age, data_quality=_quality(age, sv[9], sv[10]), aircraft_type="", timestamp=observed_at, observed_at=observed_at, received_at=received_at, source="opensky", field_provenance=_provenance_for_values("opensky", values), source_candidates=["opensky"]))
            except Exception:
                logger.debug("Skipping malformed OpenSky vector: %s", sv[:4])
        return out

    def get_status(self) -> dict[str, Any]:
        status = super().get_status(); key_status = opensky_key_manager.get_status()
        status["key_rotation"] = {"total_keys": key_status.total_keys, "active_key_index": key_status.active_key_index, "all_exhausted": key_status.all_exhausted, "keys": key_status.keys}
        return status


class ProviderManager:
    def __init__(self) -> None:
        self.local = LocalADSBProvider(); self.adsb_lol = ADSBLolProvider(); self.adsb_fi = ADSBFiProvider(); self.opensky = OpenSkyProvider(); self.airplanes_live = AirplanesLiveProvider(); self.adsb_one = ADSBOneProvider()
        self._public_providers: list[AircraftDataProvider] = [self.adsb_lol, self.adsb_fi, self.airplanes_live, self.adsb_one]
        self._all_providers: list[AircraftDataProvider] = [self.local, *self._public_providers]
        self._provider_by_name = {p.name: p for p in [*self._all_providers, self.opensky]}
        self._type_cache: dict[str, tuple[str, str]] = {}
        self._regions: dict[tuple[float, float, int], tuple[float, asyncio.Task]] = {}
        self.shared_picture: Callable[..., list[NormalizedAircraft] | None] | None = None  # what the alert loop knows, see lookout.py

    def get_providers_by_names(self, names: list[str] | None = None) -> list[AircraftDataProvider]:
        if names is None:
            providers = list(self._all_providers)
        else:
            wanted = set(names)
            providers = [p for p in [*self._all_providers, self.opensky] if p.name in wanted]
            if self.local.configured and any(name in _PUBLIC_PROVIDER_NAMES for name in wanted) and self.local not in providers:
                providers.insert(0, self.local)
        return providers

    async def query_providers(self, latitude: float, longitude: float, radius_nm: int = 250, provider_names: list[str] | None = None, *, priority: int = PAGES) -> tuple[list[NormalizedAircraft], dict[str, list[NormalizedAircraft]]]:
        """One merged picture of a region, for pages and tools. ``([], {})`` means that nobody answered."""
        if provider_names is not None:
            answers = await self._ask_each(self.get_providers_by_names(provider_names), latitude, longitude, radius_nm, priority)
            return self._merge_results(answers), answers
        shared = self.shared_picture(latitude, longitude, radius_nm) if self.shared_picture is not None else None
        if shared is not None:
            return shared, {"shared": shared}
        # Several people look at the same city at the same moment. They share one question, and it runs to
        # its end even when the page that asked first has been closed.
        key = (round(float(latitude), 1), round(float(longitude), 1), int(radius_nm))
        known = self._regions.get(key)
        if known is None or known[0] <= time.monotonic():
            task = asyncio.create_task(self._ask_region(latitude, longitude, radius_nm, priority), name="region-picture")
            known = self._regions[key] = (time.monotonic() + REGION_SHARED_S, task)
            while len(self._regions) > 256:
                del self._regions[next(iter(self._regions))]
        merged, answers = await asyncio.shield(known[1])
        if not answers:
            self._regions.pop(key, None)
        return list(merged), dict(answers)

    async def _ask_region(self, latitude: float, longitude: float, radius_nm: int, priority: int) -> tuple[list[NormalizedAircraft], dict[str, list[NormalizedAircraft]]]:
        answers = await self._ask_each([self.local], latitude, longitude, radius_nm, priority)
        for provider in (self.adsb_fi, self.adsb_lol, self.adsb_one, self.airplanes_live, self.opensky):
            answer = await self._ask_each([provider], latitude, longitude, radius_nm, priority)
            if answer:
                answers.update(answer)
                break
        if not answers:
            logger.warning("adsb_no_provider_available requested=default")
        return self._merge_results(answers), answers

    async def _ask_each(self, providers: list[AircraftDataProvider], latitude: float, longitude: float, radius_nm: int, priority: int) -> dict[str, list[NormalizedAircraft]]:
        async def ask(provider: AircraftDataProvider) -> list[NormalizedAircraft] | None:
            if not await provider.take_turn(priority, TURN_WAIT_S):
                return None
            return await self._safe_query(provider, latitude, longitude, radius_nm)

        rows = await asyncio.gather(*(ask(provider) for provider in providers))
        return {provider.name: row for provider, row in zip(providers, rows) if row is not None}

    async def _safe_query(self, provider: AircraftDataProvider, latitude: float, longitude: float, radius_nm: int) -> list[NormalizedAircraft] | None:
        return await self.answer(provider, provider.get_aircraft_in_area(latitude, longitude, radius_nm))

    async def answer(self, provider: AircraftDataProvider, question: Awaitable[list[NormalizedAircraft]]) -> list[NormalizedAircraft] | None:
        """Wait for the answer to one question and keep the books of its source. None: there was no answer."""
        started = time.monotonic()
        try:
            result = await asyncio.wait_for(question, timeout=provider.request_timeout_s)
            provider.record_success((time.monotonic() - started) * 1000.0, result)
            return result
        except asyncio.TimeoutError:
            provider.record_failure(f"Timeout (>{provider.request_timeout_s:.1f}s)", timeout=True)
        except ProviderRateLimited as exc:
            provider.record_failure("Rate limited", rate_limited=True, retry_after_s=exc.retry_after_s)
        except MalformedProviderResponse as exc:
            provider.record_failure(str(exc), malformed=True)
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            provider.record_failure(f"HTTP {status_code}", auth_rejected=status_code in (401, 403))
        except Exception as exc:
            provider.record_failure(type(exc).__name__)
        logger.warning(
            "adsb_source_failed source=%s reason=%s failures=%d circuit=%s pause_s=%.1f",
            provider.name, provider.last_error, provider.consecutive_failures, provider.circuit_state, provider.cooldown_remaining_s,
        )
        return None

    def _provider_rank(self, ac: NormalizedAircraft) -> tuple[Any, ...]:
        age = _effective_age(ac)
        local_fresh = ac.source == "local" and math.isfinite(age) and age <= float(settings.local_adsb_max_position_age_seconds)
        freshness_bucket = 0 if local_fresh else (1 if age <= _STALE_POSITION_S else 2)
        provider = self._provider_by_name.get(ac.source); failures = provider.consecutive_failures if provider else 0
        priority = {"local": 0, "adsb.lol": 1, "adsb.fi": 2, "airplanes.live": 3, "adsb.one": 4, "opensky": 5}.get(ac.source, 99)
        return freshness_bucket, age, failures, priority, ac.source

    @staticmethod
    def _positions_compatible(a: NormalizedAircraft, b: NormalizedAircraft) -> bool:
        if not a.has_position or not b.has_position:
            return True
        ta, tb = a.observed_at, b.observed_at
        dt = abs(float(ta) - float(tb)) if ta is not None and tb is not None else 0.0
        allowed_km = 2.0 + 0.75 * dt
        return _haversine_km(float(a.latitude), float(a.longitude), float(b.latitude), float(b.longitude)) <= allowed_km

    def _merge_results(self, results_by_provider: dict[str, list[NormalizedAircraft]]) -> list[NormalizedAircraft]:
        grouped: dict[str, list[NormalizedAircraft]] = {}
        for provider_name in sorted(results_by_provider):
            for original in results_by_provider[provider_name]:
                key = (original.icao24 or "").lower().strip()
                if not key:
                    continue
                source = original.source or provider_name
                ac = original if original.source else original.model_copy(update={"source": source, "source_candidates": [source]})
                grouped.setdefault(key, []).append(ac)
                if ac.aircraft_type and ac.aircraft_type != "UNKNOWN":
                    self._type_cache[key] = (ac.aircraft_type.upper(), source)
                    while len(self._type_cache) > 8192:
                        self._type_cache.pop(next(iter(self._type_cache)))
        merged: list[NormalizedAircraft] = []
        for icao24 in sorted(grouped):
            records = grouped[icao24]
            position_candidates = [ac for ac in records if ac.has_position and math.isfinite(_effective_age(ac))]
            if not position_candidates:
                logger.warning("adsb_merge_reject icao=%s reason=no_position_with_known_freshness sources=%s", icao24, ",".join(sorted({ac.source for ac in records})))
                continue
            position_candidates.sort(key=self._provider_rank); primary = position_candidates[0]
            sources = sorted({ac.source for ac in records if ac.source}); notes: list[str] = []
            for candidate in position_candidates[1:]:
                if not self._positions_compatible(primary, candidate):
                    notes.append(f"rejected-position:{candidate.source}:conflict")
                    logger.warning("adsb_merge_reject icao=%s source=%s selected=%s reason=position_conflict selected_age=%.1f rejected_age=%.1f", icao24, candidate.source, primary.source, _effective_age(primary), _effective_age(candidate))
                elif _effective_age(candidate) > _STALE_POSITION_S:
                    notes.append(f"rejected-position:{candidate.source}:stale")
            provenance = dict(primary.field_provenance)
            for field_name in ("latitude", "longitude", "altitude", "on_ground", "velocity", "heading", "vertical_rate_mps", "callsign", "origin_country", "aircraft_type"):
                value = getattr(primary, field_name, None)
                if value not in (None, "", "UNKNOWN"):
                    provenance.setdefault(field_name, primary.source)
            updates: dict[str, Any] = {"source": primary.source, "source_candidates": sources, "field_provenance": provenance, "merge_notes": notes}
            sorted_records = sorted(records, key=self._provider_rank)
            for field_name in ("altitude", "on_ground", "velocity", "heading", "vertical_rate_mps"):
                if getattr(primary, field_name) is not None:
                    continue
                for candidate in sorted_records:
                    value = getattr(candidate, field_name)
                    if value is None or not self._positions_compatible(primary, candidate):
                        continue
                    if primary.observed_at is not None and candidate.observed_at is not None and abs(primary.observed_at - candidate.observed_at) > _DYNAMIC_FIELD_SKEW_S:
                        continue
                    updates[field_name] = value; provenance[field_name] = candidate.source; break
            for field_name in ("callsign", "origin_country", "aircraft_type", "registration", "operator"):
                if getattr(primary, field_name) not in (None, "", "UNKNOWN"):
                    continue
                for candidate in sorted_records:
                    value = getattr(candidate, field_name)
                    if value in (None, "", "UNKNOWN") or _effective_age(candidate) > _METADATA_MAX_AGE_S:
                        continue
                    updates[field_name] = value; provenance[field_name] = candidate.source; break
            if updates.get("aircraft_type", primary.aircraft_type) in ("", "UNKNOWN") and icao24 in self._type_cache:
                cached_type, cached_source = self._type_cache[icao24]; updates["aircraft_type"] = cached_type; provenance["aircraft_type"] = cached_source
            updates["field_provenance"] = provenance
            merged.append(primary.model_copy(update=updates))
        return merged

    def get_all_provider_status(self) -> list[dict[str, Any]]:
        return [p.get_status() for p in [self.local, *self._public_providers, self.opensky]]


def parse_adsb_response(data: dict[str, Any], *, source: str = "public") -> list[NormalizedAircraft]:
    received_at = time.time(); generated_at = _epoch_seconds(data.get("now"))
    if generated_at is None or generated_at > received_at + 5.0:
        generated_at = received_at
    records = data.get("ac") if data.get("ac") is not None else data.get("aircraft")
    return _parse_readsb_records(records or [], reference_time=generated_at, received_at=received_at, source=source)


def parse_local_receiver_response(data: dict[str, Any], *, source: str = "local") -> list[NormalizedAircraft]:
    received_at = time.time(); generated_at = _epoch_seconds(data.get("now"))
    if generated_at is None or generated_at > received_at + 5.0:
        generated_at = received_at
    records = data.get("aircraft") if data.get("aircraft") is not None else data.get("ac")
    if not isinstance(records, list):
        raise MalformedProviderResponse("local receiver payload has no aircraft list")
    return _parse_readsb_records(records, reference_time=generated_at, received_at=received_at, source=source)


def _parse_readsb_records(records: list[Any], *, reference_time: float, received_at: float, source: str) -> list[NormalizedAircraft]:
    out: list[NormalizedAircraft] = []
    for raw in records:
        if not isinstance(raw, dict):
            continue
        try:
            latitude, longitude = _number(raw.get("lat")), _number(raw.get("lon"))
            if not _valid_coordinates(latitude, longitude, allow_missing=True):
                continue
            if (raw.get("lat") is not None and latitude is None) or (raw.get("lon") is not None and longitude is None):
                continue
            seen_pos = _number(raw.get("seen_pos")); observed_at: float | None = None
            if seen_pos is not None:
                if seen_pos > 1_000_000_000:
                    observed_at = _epoch_seconds(seen_pos)
                elif -2.0 <= seen_pos < 0:
                    observed_at = min(received_at, reference_time)
                elif seen_pos >= 0:
                    observed_at = reference_time - seen_pos
            age = max(0.0, received_at - observed_at) if observed_at is not None else None
            raw_alt_baro = raw.get("alt_baro")
            alt_baro_m = _feet_to_metres(raw_alt_baro)
            if isinstance(raw_alt_baro, str) and raw_alt_baro.strip().lower() == "ground":
                on_ground: bool | None = True
            elif alt_baro_m is not None:
                on_ground = False
            elif isinstance(raw.get("on_ground"), bool):
                on_ground = raw.get("on_ground")
            else:
                on_ground = None
            vertical_fpm = raw.get("baro_rate") if raw.get("baro_rate") is not None else raw.get("geom_rate")
            aircraft_type = str(raw.get("t") or "").strip().upper()
            values = {"callsign": raw.get("flight"), "latitude": latitude, "longitude": longitude, "altitude": raw_alt_baro, "on_ground": on_ground, "velocity": raw.get("gs"), "heading": raw.get("track"), "vertical_rate_mps": vertical_fpm, "aircraft_type": aircraft_type, "registration": raw.get("r"), "operator": raw.get("ownOp")}
            out.append(NormalizedAircraft(icao24=str(raw.get("hex") or "").lower().strip(), callsign=str(raw.get("flight") or "").strip(), origin_country="", latitude=latitude, longitude=longitude, altitude=alt_baro_m, on_ground=on_ground, velocity=_knots_to_ms(raw.get("gs")), heading=_number(raw.get("track")), turn_rate=_number(raw.get("track_rate")) or 0.0, vertical_rate_mps=_fpm_to_mps(vertical_fpm), position_age_s=age, source_freshness_s=age, data_quality=_quality(age, raw.get("gs"), raw.get("track")), aircraft_type=aircraft_type, registration=str(raw.get("r") or "").strip().upper()[:16], operator=str(raw.get("ownOp") or "").strip()[:80], built_year=parse_built_year(raw.get("year")), timestamp=observed_at, observed_at=observed_at, received_at=received_at, source=source, field_provenance=_provenance_for_values(source, values), source_candidates=[source]))
        except Exception:
            logger.debug("Skipping malformed aircraft record: %s", raw)
    return out


def _provenance_for_values(source: str, values: dict[str, Any]) -> dict[str, str]:
    return {name: source for name, value in values.items() if value not in (None, "", "UNKNOWN")}


def _effective_age(ac: NormalizedAircraft) -> float:
    if ac.position_age_s is not None:
        try:
            return max(0.0, float(ac.position_age_s))
        except (TypeError, ValueError):
            pass
    if ac.observed_at is not None and ac.received_at is not None:
        try:
            return max(0.0, float(ac.received_at) - float(ac.observed_at))
        except (TypeError, ValueError):
            pass
    return math.inf


def _valid_coordinates(latitude: float | None, longitude: float | None, *, allow_missing: bool) -> bool:
    if latitude is None or longitude is None:
        return allow_missing
    return -90.0 <= latitude <= 90.0 and -180.0 <= longitude <= 180.0


def _epoch_seconds(value: Any) -> float | None:
    number = _number(value)
    if number is None:
        return None
    if number > 10_000_000_000:
        number /= 1000.0
    return number if number > 0 else None


def _retry_after_seconds(response: httpx.Response) -> float | None:
    return _number(response.headers.get("Retry-After"))


def _number(value: Any) -> float | None:
    try:
        number = float(value)
        return None if math.isnan(number) or math.isinf(number) else number
    except (TypeError, ValueError):
        return None


def _feet_to_metres(feet: Any) -> float | None:
    value = _number(feet); return None if value is None else round(value * 0.3048, 1)


def _knots_to_ms(knots: Any) -> float | None:
    value = _number(knots); return None if value is None else round(value * 0.514444, 1)


def _fpm_to_mps(fpm: Any) -> float | None:
    value = _number(fpm); return None if value is None else round(value * 0.00508, 2)


def _quality(age: float | None, speed: Any, heading: Any) -> str:
    if age is None: return "unknown"
    if age <= 5 and _number(speed) is not None and _number(heading) is not None: return "high"
    if age <= 15: return "medium"
    if age <= 30: return "low"
    return "stale"


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2); dp = p2 - p1; dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371.0088 * 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))