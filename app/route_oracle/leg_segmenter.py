"""Readsb trace JSON parser, flight-leg segmenter, UTC-midnight stitcher & O->D resolver.

Splits each airframe's daily readsb trace into clean, callsign-keyed flight legs so
matching is strictly ROUTE-based (never aircraft/ICAO24-based).
"""
from __future__ import annotations

from collections import Counter
import hashlib
import math
import re
from typing import Any, Callable, Sequence

from .anomaly_detector import AirportLookupFn, detect_historical_anomalies, fast_airport_lookup
from .geo_math import (
    abs_angle_diff_deg,
    bbox_intersects,
    heading_sector,
    haversine_km,
    iata_season_for_ts,
    wind_regime_bucket,
)
from .models import (
    ANOMALY_STITCHED_MIDNIGHT,
    FlightLeg,
    TracePoint,
)
from .track_codec import simplify_leg_points

_CALLSIGN_CLEAN_RE = re.compile(r"[^A-Z0-9]")

# Thresholds for splitting an airframe's daily trace into separate flight legs
_MAX_TIME_GAP_S = 2100.0  # 35 min gap => new flight leg
_GROUND_DWELL_SPLIT_S = 300.0  # 5 min on ground/slow => turnaround boundary
_MIN_LEG_POINTS = 6
_MIN_LEG_SPAN_KM = 5.0
_MIN_LEG_DURATION_S = 120.0


def normalize_callsign(raw: str | None) -> str:
    """Normalize commercial flight callsign (e.g. 'THY1017  ' -> 'THY1017')."""
    key = _CALLSIGN_CLEAN_RE.sub("", str(raw or "").upper())
    if len(key) < 3 or not any(ch.isalpha() for ch in key) or not any(ch.isdigit() for ch in key):
        return ""
    return key[:16]


def _default_airport_lookup(lat: float, lon: float, max_km: float = 18.0) -> tuple[str, float, float, float] | None:
    return fast_airport_lookup(lat, lon, max_km=max_km)


def _prethin_raw_points(raw_points: Sequence[TracePoint]) -> list[TracePoint]:
    """Fast O(n) pre-thinning of high-rate 1-2s straight-line ADS-B jitter before anomaly & DP."""
    n = len(raw_points)
    if n <= 160:
        return list(raw_points)
    out: list[TracePoint] = [raw_points[0]]
    last = raw_points[0]
    for i in range(1, n - 1):
        p = raw_points[i]
        dt = p.timestamp - last.timestamp
        if dt >= 8.0 or p.on_ground != last.on_ground:
            out.append(p)
            last = p
            continue
        if p.track_deg is not None and last.track_deg is not None and abs_angle_diff_deg(p.track_deg, last.track_deg) >= 3.5:
            out.append(p)
            last = p
            continue
        if p.altitude_ft is not None and last.altitude_ft is not None and abs(p.altitude_ft - last.altitude_ft) >= 175.0:
            out.append(p)
            last = p
            continue
    out.append(raw_points[-1])
    return out


def _parse_alt_ft(raw_alt: Any, raw_geom: Any = None) -> tuple[float | None, bool]:
    if isinstance(raw_alt, str):
        if raw_alt.strip().lower() == "ground":
            return (0.0, True)
        try:
            return (float(raw_alt), False)
        except ValueError:
            return (None, False)
    if isinstance(raw_alt, (int, float)) and math.isfinite(raw_alt):
        return (float(raw_alt), False)
    if isinstance(raw_geom, (int, float)) and math.isfinite(raw_geom):
        return (float(raw_geom), False)
    return (None, False)


def _float_or_none(val: Any) -> float | None:
    if isinstance(val, (int, float)) and math.isfinite(val):
        return float(val)
    return None


def parse_readsb_trace_points(
    payload: dict[str, Any],
    *,
    spatial_bbox: tuple[float, float, float, float] | None = None,
) -> tuple[str, list[tuple[TracePoint, str]]]:
    """Parse a readsb `trace_full_<hex>.json` object into `(icao24, [(TracePoint, callsign)])`.

    If `spatial_bbox` is given `(min_lat, max_lat, min_lon, max_lon)`, performs a fast
    pre-scan so traces that never intersect the regional box are skipped immediately.
    """
    icao24 = str(payload.get("icao") or "").strip().lower()
    base_ts = _float_or_none(payload.get("timestamp"))
    raw_trace = payload.get("trace")
    if base_ts is None or not isinstance(raw_trace, list) or len(raw_trace) < _MIN_LEG_POINTS:
        return (icao24, [])

    if spatial_bbox is not None:
        b_min_lat, b_max_lat, b_min_lon, b_max_lon = spatial_bbox
        hits_box = False
        for row in raw_trace:
            if not isinstance(row, list) or len(row) < 3:
                continue
            lat = row[1]
            lon = row[2]
            if (
                isinstance(lat, (int, float))
                and isinstance(lon, (int, float))
                and b_min_lat <= lat <= b_max_lat
                and b_min_lon <= lon <= b_max_lon
            ):
                hits_box = True
                break
        if not hits_box:
            return (icao24, [])

    out: list[tuple[TracePoint, str]] = []
    last_cs = ""
    for row in raw_trace:
        if not isinstance(row, list) or len(row) < 4:
            continue
        dt_s = _float_or_none(row[0])
        lat = _float_or_none(row[1])
        lon = _float_or_none(row[2])
        if dt_s is None or lat is None or lon is None:
            continue
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            continue

        alt_geom = _float_or_none(row[10]) if len(row) > 10 else None
        alt_ft, on_ground = _parse_alt_ft(row[3], alt_geom)
        gs_kt = _float_or_none(row[4]) if len(row) > 4 else None
        trk_deg = _float_or_none(row[5]) if len(row) > 5 else None
        flags = int(row[6]) if len(row) > 6 and isinstance(row[6], int) else 0
        vrate_fpm = _float_or_none(row[7]) if len(row) > 7 else None
        if vrate_fpm is None and len(row) > 11:
            vrate_fpm = _float_or_none(row[11])

        extra = row[8] if len(row) > 8 and isinstance(row[8], dict) else None
        wind_dir = None
        wind_spd = None
        row_cs = ""
        if extra is not None:
            raw_flight = extra.get("flight")
            if raw_flight:
                row_cs = normalize_callsign(raw_flight)
                if row_cs:
                    last_cs = row_cs
            wind_dir = _float_or_none(extra.get("wd"))
            wind_spd = _float_or_none(extra.get("ws"))

        tp = TracePoint(
            timestamp=base_ts + dt_s,
            latitude=lat,
            longitude=lon,
            altitude_ft=alt_ft,
            ground_speed_kt=gs_kt,
            track_deg=(trk_deg % 360.0) if trk_deg is not None else None,
            vertical_rate_fpm=vrate_fpm,
            on_ground=on_ground,
            stale=bool(flags & 1),
            new_leg_flag=bool(flags & 2),
            wind_dir_deg=wind_dir,
            wind_speed_kt=wind_spd,
        )
        out.append((tp, row_cs or last_cs))
    return (icao24, out)


def _infer_endpoint_airport(
    points: Sequence[TracePoint],
    *,
    is_origin: bool,
    airport_lookup: AirportLookupFn,
) -> str:
    """Infer origin or destination ICAO if the endpoint is low-altitude near an airport."""
    subset = points[:8] if is_origin else points[-8:]
    if not subset:
        return ""
    pt = subset[0] if is_origin else subset[-1]
    # Only infer origin/dest when trace starts/ends low enough to be near terminal phase
    if pt.altitude_ft is not None and pt.altitude_ft > 6500.0 and not pt.on_ground:
        return ""
    ap = airport_lookup(pt.latitude, pt.longitude, 18.0)
    if ap is None:
        return ""
    code, ap_lat, ap_lon, ap_elev_ft = ap
    if not code:
        return ""
    dist = haversine_km(pt.latitude, pt.longitude, ap_lat, ap_lon)
    agl = (pt.altitude_ft - ap_elev_ft) if pt.altitude_ft is not None else 0.0
    if dist <= 16.0 and agl <= 5500.0:
        return code
    return ""


def _dominant_heading_sector(points: Sequence[TracePoint]) -> str:
    counts: Counter[str] = Counter()
    for p in points:
        if p.track_deg is not None and not p.on_ground:
            counts[heading_sector(p.track_deg)] += 1
    if not counts:
        return "UNK"
    return counts.most_common(1)[0][0]


def _dominant_wind_regime(points: Sequence[TracePoint]) -> str:
    dirs: list[float] = []
    spds_kmh: list[float] = []
    for p in points:
        if p.wind_dir_deg is not None and p.wind_speed_kt is not None:
            dirs.append(p.wind_dir_deg)
            spds_kmh.append(p.wind_speed_kt * 1.852)
    if not dirs:
        return "UNK"
    # Circular mean for wind direction
    sx = sum(math.sin(math.radians(d)) for d in dirs)
    cx = sum(math.cos(math.radians(d)) for d in dirs)
    mean_dir = (math.degrees(math.atan2(sx, cx)) + 360.0) % 360.0
    mean_spd = sum(spds_kmh) / len(spds_kmh)
    return wind_regime_bucket(mean_dir, mean_spd)


def _make_leg_id(utc_date: str, callsign: str, icao24: str, start_ts: float, end_ts: float) -> str:
    raw = f"{utc_date}|{callsign}|{icao24}|{int(round(start_ts))}|{int(round(end_ts))}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def build_flight_leg(
    *,
    utc_date: str,
    callsign: str,
    icao24: str,
    raw_points: Sequence[TracePoint],
    airport_lookup: AirportLookupFn | None = None,
    extra_anomaly_flags: int = 0,
) -> FlightLeg | None:
    """Validate, detect anomalies, simplify, and build a compact FlightLeg."""
    if not callsign or len(raw_points) < _MIN_LEG_POINTS:
        return None
    start_ts = float(raw_points[0].timestamp)
    end_ts = float(raw_points[-1].timestamp)
    if end_ts - start_ts < _MIN_LEG_DURATION_S:
        return None

    min_lat = min(p.latitude for p in raw_points)
    max_lat = max(p.latitude for p in raw_points)
    min_lon = min(p.longitude for p in raw_points)
    max_lon = max(p.longitude for p in raw_points)
    if haversine_km(min_lat, min_lon, max_lat, max_lon) < _MIN_LEG_SPAN_KM:
        return None

    thinned_points = _prethin_raw_points(raw_points)
    lookup = airport_lookup or _default_airport_lookup
    anomalies = detect_historical_anomalies(thinned_points, airport_lookup=lookup)

    preserve: set[int] = set()
    if anomalies.go_around_idx is not None:
        preserve.add(anomalies.go_around_idx)
    if anomalies.holding_start_idx is not None:
        preserve.add(anomalies.holding_start_idx)
    if anomalies.holding_end_idx is not None:
        preserve.add(anomalies.holding_end_idx)

    simplified, idx_map = simplify_leg_points(thinned_points, preserve_indices=preserve)
    if len(simplified) < 3:
        return None

    mapped_ga_idx = idx_map.get(anomalies.go_around_idx) if anomalies.go_around_idx is not None else None
    mapped_hs_idx = idx_map.get(anomalies.holding_start_idx) if anomalies.holding_start_idx is not None else None
    mapped_he_idx = idx_map.get(anomalies.holding_end_idx) if anomalies.holding_end_idx is not None else None

    origin_icao = _infer_endpoint_airport(simplified, is_origin=True, airport_lookup=lookup)
    dest_icao = _infer_endpoint_airport(simplified, is_origin=False, airport_lookup=lookup)

    mid_ts = 0.5 * (start_ts + end_ts)
    return FlightLeg(
        leg_id=_make_leg_id(utc_date, callsign, icao24, start_ts, end_ts),
        utc_date=utc_date,
        callsign=callsign,
        origin_icao=origin_icao,
        dest_icao=dest_icao,
        start_ts=start_ts,
        end_ts=end_ts,
        min_lat=min_lat,
        max_lat=max_lat,
        min_lon=min_lon,
        max_lon=max_lon,
        iata_season=iata_season_for_ts(mid_ts),
        dominant_heading_sector=_dominant_heading_sector(simplified),
        wind_regime=_dominant_wind_regime(simplified),
        anomaly_flags=anomalies.flags | extra_anomaly_flags,
        go_around_idx=mapped_ga_idx,
        go_around_lat=anomalies.go_around_lat,
        go_around_lon=anomalies.go_around_lon,
        go_around_airport_icao=anomalies.go_around_airport_icao,
        holding_start_idx=mapped_hs_idx,
        holding_end_idx=mapped_he_idx,
        holding_loops=anomalies.holding_loops,
        points=simplified,
        icao24_hint=icao24,
    )


def segment_readsb_trace(
    payload: dict[str, Any],
    *,
    utc_date: str,
    spatial_bbox: tuple[float, float, float, float] | None = None,
    airport_lookup: AirportLookupFn | None = None,
) -> list[FlightLeg]:
    """Segment a single aircraft's daily readsb trace JSON into 0..N callsign-keyed FlightLegs."""
    icao24, tagged = parse_readsb_trace_points(payload, spatial_bbox=spatial_bbox)
    if not tagged:
        return []

    raw_segments: list[list[tuple[TracePoint, str]]] = []
    current: list[tuple[TracePoint, str]] = []
    ground_start_ts: float | None = None
    active_cs = ""

    for tp, row_cs in tagged:
        if not current:
            current = [(tp, row_cs)]
            active_cs = row_cs
            ground_start_ts = tp.timestamp if (tp.on_ground or (tp.ground_speed_kt is not None and tp.ground_speed_kt < 45.0)) else None
            continue

        prev_tp = current[-1][0]
        dt = tp.timestamp - prev_tp.timestamp
        is_slow_ground = tp.on_ground or (
            tp.altitude_ft is not None
            and tp.altitude_ft <= 350.0
            and tp.ground_speed_kt is not None
            and tp.ground_speed_kt <= 45.0
        )

        split_now = False
        if tp.new_leg_flag:
            split_now = True
        elif dt >= _MAX_TIME_GAP_S:
            split_now = True
        elif row_cs and active_cs and row_cs != active_cs:
            split_now = True
        elif not is_slow_ground and ground_start_ts is not None and (tp.timestamp - ground_start_ts) >= _GROUND_DWELL_SPLIT_S:
            # Aircraft sat on ground/taxi >= 5 min and is now taking off on a new leg
            split_now = True

        if split_now:
            raw_segments.append(current)
            current = [(tp, row_cs)]
            active_cs = row_cs
            ground_start_ts = tp.timestamp if is_slow_ground else None
        else:
            current.append((tp, row_cs))
            if row_cs and not active_cs:
                active_cs = row_cs
            if is_slow_ground:
                if ground_start_ts is None:
                    ground_start_ts = tp.timestamp
            else:
                ground_start_ts = None

    if current:
        raw_segments.append(current)

    legs: list[FlightLeg] = []
    for seg in raw_segments:
        cs_votes = Counter(cs for _, cs in seg if cs)
        if not cs_votes:
            continue
        callsign = cs_votes.most_common(1)[0][0]
        pts = [tp for tp, _ in seg]
        if spatial_bbox is not None:
            min_lat = min(p.latitude for p in pts)
            max_lat = max(p.latitude for p in pts)
            min_lon = min(p.longitude for p in pts)
            max_lon = max(p.longitude for p in pts)
            if not bbox_intersects(min_lat, max_lat, min_lon, max_lon, *spatial_bbox):
                continue
        leg = build_flight_leg(
            utc_date=utc_date,
            callsign=callsign,
            icao24=icao24,
            raw_points=pts,
            airport_lookup=airport_lookup,
        )
        if leg is not None:
            legs.append(leg)
    return legs


def stitch_midnight_legs(
    prev_tail: FlightLeg,
    next_head: FlightLeg,
    *,
    airport_lookup: AirportLookupFn | None = None,
) -> FlightLeg | None:
    """Stitch an airborne leg crossing 23:59:59 UTC into the next day's continuation."""
    if not prev_tail.points or not next_head.points:
        return None
    if prev_tail.callsign != next_head.callsign:
        return None
    if prev_tail.icao24_hint and next_head.icao24_hint and prev_tail.icao24_hint != next_head.icao24_hint:
        return None
    dt = next_head.points[0].timestamp - prev_tail.points[-1].timestamp
    if not (-60.0 <= dt <= 900.0):
        return None
    gap_km = haversine_km(
        prev_tail.points[-1].latitude,
        prev_tail.points[-1].longitude,
        next_head.points[0].latitude,
        next_head.points[0].longitude,
    )
    if gap_km > 65.0:
        return None

    combined_pts = list(prev_tail.points) + [
        p for p in next_head.points if p.timestamp > prev_tail.points[-1].timestamp
    ]
    return build_flight_leg(
        utc_date=next_head.utc_date,
        callsign=next_head.callsign,
        icao24=next_head.icao24_hint or prev_tail.icao24_hint,
        raw_points=combined_pts,
        airport_lookup=airport_lookup,
        extra_anomaly_flags=ANOMALY_STITCHED_MIDNIGHT,
    )
