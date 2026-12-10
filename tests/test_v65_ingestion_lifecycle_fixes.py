"""Deterministic regression tests for Plane Alerts v6.5.0 ingestion & lifecycle fixes."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import time
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app import prediction_lab_audit as pla
from app import sentinel_network as sn
from app.aircraft.models import NormalizedAircraft
import app.aircraft.providers as providers_mod
from app.aircraft.providers import (
    ADSBFiProvider,
    ADSBLolProvider,
    ADSBOneProvider,
    AirplanesLiveProvider,
    OpenSkyProvider,
    ProviderManager,
    parse_adsb_response,
    parse_local_receiver_response,
)
from app.config import settings
from app.intelligence.camera import frame_occupancy, recommend_camera
from app.intelligence.route_history import RouteGateResult
from app.intelligence.trajectory import HistorySample, TrajectoryPrediction, predict_trajectory
from app.worker import monitor, runtime_recovery_hotfix as recovery, v35


class _MemCollection:
    def __init__(self, docs: list[dict[str, Any]] | None = None) -> None:
        self.docs: list[dict[str, Any]] = [dict(d) for d in (docs or [])]

    async def find_one(self, query: dict[str, Any]) -> dict[str, Any] | None:
        for doc in self.docs:
            if all(doc.get(k) == v for k, v in query.items()):
                return dict(doc)
        return None

    async def update_one(self, query: dict[str, Any], update: dict[str, Any], upsert: bool = False) -> None:
        target = None
        for doc in self.docs:
            if all(doc.get(k) == v for k, v in query.items()):
                target = doc
                break
        if target is None:
            if not upsert:
                return
            target = {"_id": f"doc-{len(self.docs) + 1}", **query}
            self.docs.append(target)
        for k, v in (update.get("$set") or {}).items():
            target[k] = v
        for k in (update.get("$unset") or {}).keys():
            target.pop(k, None)


class _MemDb:
    def __init__(self) -> None:
        self.collections: dict[str, _MemCollection] = {
            "approach_states": _MemCollection(),
            "camera_profiles": _MemCollection(),
        }

    def __getitem__(self, name: str) -> _MemCollection:
        return self.collections.setdefault(name, _MemCollection())


# ---------------------------------------------------------------------------
# Bug [1]: Sentinel GCD lockstep, healthy-provider preference, fallback, 401/403
# ---------------------------------------------------------------------------


def test_sentinel_region_rotation_breaks_gcd_lockstep_across_all_europe_sentinels() -> None:
    """Every sentinel region must rotate across all healthy providers, never pinned by GCD=4."""
    manager = ProviderManager()
    cursors: dict[str, int] = {}
    seen_by_region: dict[str, list[str]] = {r.id: [] for r in sn.EUROPE_SENTINELS}

    for cycle in range(len(sn.PUBLIC_PROVIDERS)):
        for idx, region in enumerate(sn.EUROPE_SENTINELS):
            candidates = sn._region_provider_candidates(
                region.id,
                manager,
                region_cursors=cursors,
                default_offset=idx,
            )
            assert candidates
            seen_by_region[region.id].append(candidates[0])

    for region in sn.EUROPE_SENTINELS:
        assert set(seen_by_region[region.id]) == set(sn.PUBLIC_PROVIDERS), (
            f"Region {region.id} only saw {seen_by_region[region.id]}"
        )


@pytest.mark.asyncio
async def test_sentinel_poll_skips_open_circuit_and_falls_back_on_error_or_empty() -> None:
    manager = ProviderManager()
    # Mark airplanes.live and adsb.one open-circuit so they must be skipped cleanly
    manager.airplanes_live.circuit_state = "open"
    manager.airplanes_live._cooldown_until_mono = 10_000_000.0
    manager.adsb_one.circuit_state = "open"
    manager.adsb_one._cooldown_until_mono = 10_000_000.0

    queried: list[str] = []
    now = 1_796_751_000.0
    ac_lol = NormalizedAircraft(
        icao24="400774",
        callsign="BAW293",
        latitude=50.05,
        longitude=8.55,
        altitude=3500.0,
        velocity=200.0,
        heading=90.0,
        position_age_s=1.0,
        source_freshness_s=1.0,
        observed_at=now - 1.0,
        received_at=now,
        source="adsb.lol",
    )

    async def fake_query_providers(
        self: ProviderManager,
        *,
        latitude: float,
        longitude: float,
        radius_nm: int = 250,
        provider_names: list[str] | None = None,
    ):
        name = (provider_names or [""])[0]
        queried.append(name)
        if name == "adsb.fi":
            return [], {"adsb.fi": []}
        if name == "adsb.lol":
            return [ac_lol], {"adsb.lol": [ac_lol]}
        return [], {}

    manager.query_providers = fake_query_providers.__get__(manager, ProviderManager)
    # Start Frankfurt cursor on adsb.fi (which returns empty) -> must skip open 403 feeds & fall back to adsb.lol
    cursors = {"frankfurt": sn.PUBLIC_PROVIDERS.index("adsb.fi")}
    frankfurt = next(r for r in sn.EUROPE_SENTINELS if r.id == "frankfurt")

    aircraft, selected, _ = await sn._poll_sentinel_region(
        frankfurt,
        manager,
        region_cursors=cursors,
    )
    assert aircraft == [ac_lol]
    assert selected == "adsb.lol"
    assert "airplanes.live" not in queried
    assert "adsb.one" not in queried
    assert queried == ["adsb.fi", "adsb.lol"]


@pytest.mark.asyncio
async def test_sentinel_poll_falls_back_if_provider_raises_unexpected_exception() -> None:
    manager = ProviderManager()
    ac_fi = NormalizedAircraft(
        icao24="400775",
        callsign="DLH100",
        latitude=50.05,
        longitude=8.55,
        altitude=3500.0,
        velocity=200.0,
        heading=90.0,
        position_age_s=1.0,
        source_freshness_s=1.0,
        source="adsb.fi",
    )

    async def flaky_query_providers(
        self: ProviderManager,
        *,
        latitude: float,
        longitude: float,
        radius_nm: int = 250,
        provider_names: list[str] | None = None,
    ):
        name = (provider_names or [""])[0]
        if name == "adsb.lol":
            raise RuntimeError("unexpected transport failure")
        if name == "adsb.fi":
            return [ac_fi], {"adsb.fi": [ac_fi]}
        return [], {}

    manager.query_providers = flaky_query_providers.__get__(manager, ProviderManager)
    cursors = {"frankfurt": sn.PUBLIC_PROVIDERS.index("adsb.lol")}
    frankfurt = next(r for r in sn.EUROPE_SENTINELS if r.id == "frankfurt")
    aircraft, selected, _ = await sn._poll_sentinel_region(frankfurt, manager, region_cursors=cursors)
    assert aircraft == [ac_fi]
    assert selected == "adsb.fi"


@pytest.mark.asyncio
async def test_provider_http_401_403_logs_without_secrets_and_trips_extended_cooldown(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_token = "SECRET-TOKEN-998877"
    monkeypatch.setattr(settings, "airplanes_live_base_url", "https://api.airplanes.live/v2")
    manager = ProviderManager()
    provider = manager.airplanes_live

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            json={"message": f"Missing or invalid API key {secret_token}"},
            request=request,
        )

    old_client = providers_mod._http_client
    providers_mod._http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    caplog.set_level(logging.WARNING, logger="app.aircraft.providers")
    try:
        # First 403 logs clearly (without leaking response body secrets) and opens circuit
        res1 = await manager._safe_query(provider, 50.05, 8.55, 90)
        assert res1 == []
        assert provider.circuit_state == "open"
        assert provider.cooldown_remaining_s > 0.0
        assert any("403" in rec.getMessage() and "airplanes.live" in rec.getMessage() for rec in caplog.records)
        assert all(secret_token not in rec.getMessage() for rec in caplog.records)

        # Simulate cooldown expiry and persistent 403 rejection -> extended cooldown > normal 120s cap
        provider._cooldown_until_mono = 0.0
        provider._last_request_mono = 0.0
        assert provider.can_request_now() is True
        res2 = await manager._safe_query(provider, 50.05, 8.55, 90)
        assert res2 == []
        assert provider.circuit_state == "open"
        assert provider.cooldown_remaining_s >= 240.0
    finally:
        await providers_mod._http_client.aclose()
        providers_mod._http_client = old_client


# ---------------------------------------------------------------------------
# Bug [2]: v35 SharedRegionPoller stickiness, circuit filter, full fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v35_poller_stays_sticky_per_region_with_source_guard_no_blackout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pm = ProviderManager()
    now = 1_796_751_000.0
    ac_lol = NormalizedAircraft(
        icao24="400774",
        callsign="BAW293",
        latitude=51.47,
        longitude=-0.32,
        altitude=1500.0,
        velocity=100.0,
        heading=270.0,
        position_age_s=1.0,
        source_freshness_s=1.0,
        observed_at=now - 1.0,
        received_at=now,
        source="adsb.lol",
    )
    ac_fi = ac_lol.model_copy(update={"source": "adsb.fi"})

    async def fake_query_providers(
        self: ProviderManager,
        *,
        latitude: float,
        longitude: float,
        radius_nm: int = 250,
        provider_names: list[str] | None = None,
    ):
        name = (provider_names or [""])[0]
        if name == "adsb.lol":
            merged = recovery._guard_source_switches(self, [ac_lol], now=now)
            return merged, {"adsb.lol": [ac_lol]}
        if name == "adsb.fi":
            merged = recovery._guard_source_switches(self, [ac_fi], now=now)
            return merged, {"adsb.fi": [ac_fi]}
        return [], {}

    monkeypatch.setattr(pm, "query_providers", fake_query_providers.__get__(pm, ProviderManager))
    monkeypatch.setattr(v35.monitor, "_provider_manager", pm)

    poller = v35.SharedRegionPoller()
    region = v35.SharedPollRegion(
        "r-london",
        [{"user_id": 1, "location": {"latitude": 51.47, "longitude": -0.32, "radius_km": 10.0}}],
        51.47,
        -0.32,
        90,
    )
    poller._provider_cursor[region.key] = 0

    for cycle in range(6):
        poller._snapshots.clear()
        res = await poller.poll(region, cycle_number=cycle, stagger_new_regions=False)
        assert res.provider_name == "adsb.lol", f"cycle {cycle} switched to {res.provider_name}"
        assert len(res.aircraft) == 1, f"cycle {cycle} suffered blackout"


@pytest.mark.asyncio
async def test_v35_poller_skips_open_circuit_and_recovers_past_two_broken_providers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pm = ProviderManager()
    # Case A: airplanes.live & adsb.one already open-circuit, cursor starts on airplanes.live (index 2)
    pm.airplanes_live.circuit_state = "open"
    pm.airplanes_live._cooldown_until_mono = 10_000_000.0
    pm.adsb_one.circuit_state = "open"
    pm.adsb_one._cooldown_until_mono = 10_000_000.0

    now = 1_796_751_000.0
    ac_lol = NormalizedAircraft(
        icao24="400774",
        callsign="BAW293",
        latitude=51.47,
        longitude=-0.32,
        altitude=1500.0,
        velocity=100.0,
        heading=270.0,
        position_age_s=1.0,
        source_freshness_s=1.0,
        observed_at=now - 1.0,
        received_at=now,
        source="adsb.lol",
    )

    calls: list[str] = []

    async def fake_query_providers(
        self: ProviderManager,
        *,
        latitude: float,
        longitude: float,
        radius_nm: int = 250,
        provider_names: list[str] | None = None,
    ):
        name = (provider_names or [""])[0]
        calls.append(name)
        if name == "adsb.lol":
            return [ac_lol], {"adsb.lol": [ac_lol]}
        return [], {}

    monkeypatch.setattr(pm, "query_providers", fake_query_providers.__get__(pm, ProviderManager))
    monkeypatch.setattr(v35.monitor, "_provider_manager", pm)

    poller = v35.SharedRegionPoller()
    region = v35.SharedPollRegion(
        "r-recover",
        [{"user_id": 1, "location": {"latitude": 51.47, "longitude": -0.32, "radius_km": 10.0}}],
        51.47,
        -0.32,
        90,
    )
    poller._provider_cursor[region.key] = v35.PUBLIC_PROVIDERS.index("airplanes.live")

    res = await poller.poll(region, cycle_number=0, stagger_new_regions=False)
    assert len(res.aircraft) == 1
    assert res.provider_name == "adsb.lol"
    assert "airplanes.live" not in calls
    assert "adsb.one" not in calls

    # Case B: airplanes.live & adsb.one are NOT yet open-circuit, both fail with errors during poll -> must still try adsb.lol
    pm2 = ProviderManager()
    calls2: list[str] = []

    async def fake_query_providers_b(
        self: ProviderManager,
        *,
        latitude: float,
        longitude: float,
        radius_nm: int = 250,
        provider_names: list[str] | None = None,
    ):
        name = (provider_names or [""])[0]
        calls2.append(name)
        prov = self._provider_by_name[name]
        if name in {"airplanes.live", "adsb.one"}:
            prov.record_failure("HTTP 403")
            return [], {name: []}
        if name == "adsb.lol":
            return [ac_lol], {"adsb.lol": [ac_lol]}
        return [], {name: []}

    monkeypatch.setattr(pm2, "query_providers", fake_query_providers_b.__get__(pm2, ProviderManager))
    monkeypatch.setattr(v35.monitor, "_provider_manager", pm2)

    poller2 = v35.SharedRegionPoller()
    poller2._provider_cursor[region.key] = v35.PUBLIC_PROVIDERS.index("airplanes.live")
    res2 = await poller2.poll(region, cycle_number=0, stagger_new_regions=False)
    assert len(res2.aircraft) == 1
    assert res2.provider_name == "adsb.lol"
    assert calls2 == ["airplanes.live", "adsb.one", "adsb.lol"]


# ---------------------------------------------------------------------------
# Bug [3a, 3b, 3c]: source_freshness_s, dedup on icao24, 80-row fairness, seen_pos
# ---------------------------------------------------------------------------


def test_source_freshness_s_is_preserved_in_sentinel_and_audit_snapshots() -> None:
    now = 1_796_751_000.0
    ac = NormalizedAircraft(
        icao24="407e60",
        callsign="EZY82YK",
        latitude=51.15,
        longitude=-0.18,
        source="adsb.fi",
        position_age_s=1.2,
        source_freshness_s=1.2,
    )
    ac_zero = ac.model_copy(update={"position_age_s": 0.0, "source_freshness_s": 0.0})
    pred = SimpleNamespace(
        three_d_available=False,
        observer_altitude_known=False,
        current_vertical_separation_m=None,
        projected_closest_3d_km=None,
        projected_closest_3d_lower_bound_km=None,
        time_to_3d_cpa_s=None,
        horizontal_at_3d_cpa_km=None,
        vertical_at_3d_cpa_m=None,
        altitude_confidence="Unavailable",
        altitude_uncertainty_m=None,
        altitude_relevance_applied=False,
        altitude_relevance_reason="",
        stale=False,
    )

    pt = sn._sample_point(ac, now)
    pt_zero = sn._sample_point(ac_zero, now)
    assert pt["source_freshness"] == "1.2"
    assert pt_zero["source_freshness"] == "0.0"

    diag = pla._snapshot_diagnostics(ac, pred, None)
    diag_zero = pla._snapshot_diagnostics(ac_zero, pred, None)
    assert diag["observation"]["source_freshness"] == "1.2"
    assert diag_zero["observation"]["source_freshness"] == "0.0"


def test_sentinel_dedup_keys_on_icao24_and_falls_back_to_callsign() -> None:
    sn._last_saved.clear()
    try:
        pt1 = {"t": 1000.0, "lat": 51.47, "lon": -0.45, "icao24": "40822e"}
        pt2 = {"t": 1005.0, "lat": 51.471, "lon": -0.451, "icao24": "40832c"}
        pt1_dup = {"t": 1010.0, "lat": 51.47, "lon": -0.45, "icao24": "40822e"}

        # Two distinct aircraft sharing callsign TOM39X must NOT drop each other
        assert sn._should_store("london", "TOM39X", pt1) is True
        assert sn._should_store("london", "TOM39X", pt2) is True
        # Same aircraft within 45s & <1.2km is deduplicated
        assert sn._should_store("london", "TOM39X", pt1_dup) is False

        # Fallback to callsign when icao24 is missing
        no_icao_1 = {"t": 1000.0, "lat": 51.47, "lon": -0.45, "icao24": ""}
        no_icao_2 = {"t": 1005.0, "lat": 51.47, "lon": -0.45, "icao24": ""}
        assert sn._should_store("london", "FALLBACK1", no_icao_1) is True
        assert sn._should_store("london", "FALLBACK1", no_icao_2) is False
    finally:
        sn._last_saved.clear()


@pytest.mark.asyncio
async def test_sentinel_record_region_eliminates_icao24_hex_sort_starvation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sn._last_saved.clear()
    if hasattr(sn, "_region_sample_cursors"):
        sn._region_sample_cursors.clear()

    recorded_batches: list[list[str]] = []

    async def fake_append_evidence(payload: dict[str, Any]) -> None:
        recorded_batches.append([p["icao24"] for p in payload["points"]])

    async def fake_legacy(*_a, **_kw) -> int:
        return 0

    monkeypatch.setattr(sn, "append_evidence", fake_append_evidence)
    monkeypatch.setattr(sn, "_legacy_record_region", fake_legacy)

    region = next(r for r in sn.EUROPE_SENTINELS if r.id == "london")
    # Build 160 airborne aircraft sorted lexicographically from 000000 to f00050
    aircraft: list[NormalizedAircraft] = []
    for i in range(160):
        prefix = f"{(i * 16) // 160:x}"
        icao = f"{prefix}{i:05x}"
        aircraft.append(
            NormalizedAircraft(
                icao24=icao,
                callsign=f"FLT{i:03d}",
                latitude=51.35 + (i % 10) * 0.02,
                longitude=-0.20 + (i // 10) * 0.02,
                altitude=5000.0,
                velocity=210.0,
                heading=90.0,
                position_age_s=1.0,
                source_freshness_s=1.0,
                on_ground=False,
                source="adsb.fi",
            )
        )
    aircraft.sort(key=lambda ac: ac.icao24)

    try:
        for poll_idx in range(4):
            await sn._record_region(region, aircraft, "adsb.fi", 1000.0 + poll_idx * 60.0)
        assert len(recorded_batches) == 4
        assert all(len(batch) == sn.MAX_POINTS_PER_POLL for batch in recorded_batches)
        all_seen = {icao for batch in recorded_batches for icao in batch}
        # High-hex tail (e.g. 'e...' / 'f...') must NOT be starved
        assert any(icao.startswith("f") for icao in all_seen), (
            f"High-hex tail starved; max icao seen={max(all_seen)}"
        )
        assert len(all_seen) >= 140
    finally:
        sn._last_saved.clear()


def test_parse_adsb_clamps_bounded_negative_seen_pos_and_preserves_none() -> None:
    now = time_now = time.time()
    # Missing seen_pos remains None (preserves test_v45_provider_resilience.py)
    missing = parse_local_receiver_response({"aircraft": [{"hex": "4b1801", "lat": 41.0, "lon": 29.0}]})
    assert missing[0].position_age_s is None
    assert missing[0].observed_at is None
    assert missing[0].timestamp is None

    # Bounded negative skew (-2.0 <= seen_pos < 0) is clamped cleanly and accepted by _merge_results
    skewed = parse_adsb_response(
        {"now": time_now, "ac": [{"hex": "abc123", "lat": 51.5, "lon": -0.1, "seen_pos": -0.2}]}
    )
    assert len(skewed) == 1
    assert skewed[0].position_age_s == pytest.approx(0.0, abs=0.05)
    assert skewed[0].observed_at is not None
    assert skewed[0].timestamp is not None

    pm = ProviderManager()
    merged = pm._merge_results({"adsb.lol": skewed})
    assert len(merged) == 1
    assert merged[0].icao24 == "abc123"

    # Wildly negative seen_pos (< -2.0) remains untrusted/rejected
    bogus = parse_adsb_response(
        {"now": now, "ac": [{"hex": "bad999", "lat": 51.5, "lon": -0.1, "seen_pos": -12.0}]}
    )
    assert bogus[0].position_age_s is None
    assert bogus[0].observed_at is None


# ---------------------------------------------------------------------------
# Bug [4]: on_ground preserved from alt_baro="ground" into NormalizedAircraft & HistorySample
# ---------------------------------------------------------------------------


def test_on_ground_preserved_across_parsing_merge_and_monitor_sample(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_796_751_000.0
    parsed = parse_adsb_response(
        {
            "now": now,
            "ac": [
                {"hex": "484204", "flight": "KV2 ", "lat": 52.32, "lon": 4.76, "alt_baro": "ground", "gs": 23.5, "track": 8.4, "seen_pos": 1.0},
                {"hex": "484205", "flight": "KLM1 ", "lat": 52.35, "lon": 4.78, "alt_baro": 3500, "gs": 180.0, "track": 90.0, "seen_pos": 1.0},
                {"hex": "484206", "flight": "UNK1 ", "lat": 52.38, "lon": 4.80, "gs": 150.0, "track": 120.0, "seen_pos": 1.0},
            ],
        },
        source="adsb.lol",
    )
    by_hex = {ac.icao24: ac for ac in parsed}
    assert by_hex["484204"].altitude is None
    assert by_hex["484204"].on_ground is True
    assert by_hex["484205"].altitude == pytest.approx(1066.8)
    assert by_hex["484205"].on_ground is False
    assert by_hex["484206"].on_ground is None

    # OpenSky state vector preserves sv[8] on_ground
    os_parsed = OpenSkyProvider._parse(
        {"states": [["484204", "KV2 ", "NL", int(now), int(now), 4.76, 52.32, None, True, 12.0, 8.0, 0.0, None, None, None, False, 0]]}
    )
    assert len(os_parsed) == 1
    assert os_parsed[0].on_ground is True

    # ProviderManager._merge_results enriches on_ground deterministically when primary lacks it
    pm = ProviderManager()
    primary_missing_gnd = by_hex["484206"].model_copy(
        update={
            "icao24": "484204",
            "latitude": 52.32,
            "longitude": 4.76,
            "source": "local",
            "position_age_s": 0.5,
            "observed_at": now - 0.5,
            "received_at": now,
        }
    )
    secondary_with_gnd = by_hex["484204"].model_copy(update={"position_age_s": 1.0, "observed_at": now - 1.0, "received_at": now})
    merged = pm._merge_results({"local": [primary_missing_gnd], "adsb.lol": [secondary_with_gnd]})
    assert len(merged) == 1
    assert merged[0].on_ground is True
    assert merged[0].field_provenance["on_ground"] == "adsb.lol"

    # Monitor _sample propagates on_ground into real HistorySample directly
    real_ground_sample = monitor._sample(by_hex["484204"], now)
    real_air_sample = monitor._sample(by_hex["484205"], now)
    assert getattr(real_ground_sample, "on_ground", None) is True
    assert getattr(real_air_sample, "on_ground", None) is False

    # Monitor _sample also propagates on_ground when HistorySample supports it explicitly
    @dataclass(slots=True)
    class _SampleWithOnGround:
        timestamp: float
        latitude: float
        longitude: float
        altitude_m: float | None = None
        speed_kts: float | None = None
        heading_deg: float | None = None
        vertical_rate_mps: float | None = None
        position_age_s: float = 0.0
        on_ground: bool | None = None

    monkeypatch.setattr(monitor, "HistorySample", _SampleWithOnGround)
    sample = monitor._sample(by_hex["484204"], now)
    assert sample.on_ground is True
    sample_air = monitor._sample(by_hex["484205"], now)
    assert sample_air.on_ground is False


# ---------------------------------------------------------------------------
# Bug [3d], [10], [11]: Monitor jitter acceptance, pending route hold, camera zero slant
# ---------------------------------------------------------------------------


def test_monitor_accepted_latest_aligns_with_250ms_jitter_window() -> None:
    t = 1_700_000_000.0
    s1 = HistorySample(t + 0.22, 51.5000, -0.1000, 3000.0, 450.0, 90.0, 0.0, 0.0)
    # 0.22s earlier with ~50m displacement from fast cross-provider jitter
    s2 = HistorySample(t, 51.5000, -0.1007, 3000.0, 450.0, 90.0, 0.0, 0.0)
    assert monitor._accepted_latest(s2, [s1]) is True

    # Rejected stale duplicate (-1.0s) and large spatial jump (> 0.25km)
    stale_dup = HistorySample(t - 1.0, 51.5000, -0.1000, 3000.0, 450.0, 90.0, 0.0, 0.0)
    jump = HistorySample(t + 0.1, 51.5200, -0.1000, 3000.0, 450.0, 90.0, 0.0, 0.0)
    assert monitor._accepted_latest(stale_dup, [s1]) is False
    assert monitor._accepted_latest(jump, [s1]) is False

    # Integration with TrajectoryHistoryStore.add() for -0.22s cross-provider jitter
    store = monitor.TrajectoryHistoryStore(max_age_s=120.0, max_samples=64)
    store.add("4b1801", s1)
    hist_after = store.add("4b1801", s2)
    assert monitor._accepted_latest(s2, hist_after) is True


@pytest.mark.asyncio
async def test_monitor_preserves_initial_confirmation_count_during_pending_route_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_db = _MemDb()
    local_history = monitor.TrajectoryHistoryStore(max_age_s=120, max_samples=64)
    sent: list[tuple[str, str]] = []

    async def fake_send(_uid: int, ac, _pred, stage: str, _nid: str, msgid=None, **_kw) -> int:
        sent.append((ac.icao24, stage))
        return msgid or 901

    route_responses = iter([
        RouteGateResult(False, "THY222", "destination unavailable; live trajectory authoritative"),
        RouteGateResult(False, "THY222", "destination unavailable; live trajectory authoritative"),
        RouteGateResult(True, "THY222", "destination lookup pending in background; initial alert held without blocking"),
        RouteGateResult(False, "THY222", "destination unavailable; live trajectory authoritative"),
    ])

    async def fake_route_eval(*_a, **_kw):
        return next(route_responses)

    async def fake_env(*_a, **_kw):
        return {}

    async def fake_cam(*_a, **_kw):
        return None

    monkeypatch.setattr(monitor, "get_db", lambda: fake_db)
    monkeypatch.setattr(monitor, "_history", local_history)
    monkeypatch.setattr(monitor, "send_or_update_approach", fake_send)
    monkeypatch.setattr(monitor.route_history_service, "evaluate", fake_route_eval)
    monkeypatch.setattr(monitor, "enqueue_snapshot", lambda **_kw: None)
    monkeypatch.setattr(monitor, "enqueue_outcome", lambda **_kw: None)
    monkeypatch.setattr(monitor, "_environment", fake_env)
    monkeypatch.setattr(monitor, "_camera", fake_cam)
    monkeypatch.setattr(
        monitor,
        "predict_trajectory",
        lambda *_a, **_kw: TrajectoryPrediction(
            state="Approaching",
            confidence="High",
            confidence_score=0.92,
            current_distance_km=22.0,
            current_slant_km=22.2,
            distance_trend_km_s=-0.2,
            projected_closest_km=2.5,
            projected_closest_slant_km=3.0,
            time_to_cpa_s=85.0,
            radius_entry_s=45.0,
            enters_alert_radius=True,
            already_passed=False,
            turning_away=False,
            stale=False,
            turn_rate_deg_s=0.0,
            acceleration_kts_s=0.0,
            heading_stability_deg=0.5,
            speed_stability_kts=1.0,
            reason="approaching",
        ),
    )
    monkeypatch.setattr(
        monitor,
        "evaluate_pass_terrain_visibility",
        lambda **_kw: SimpleNamespace(
            status="clear",
            reason_code="TERRAIN_CLEAR_FLAT",
            terrain_data_version="v1",
            terrain_data_quality="verified",
            terrain_quality="verified",
        ),
    )

    user = {
        "user_id": 501,
        "location": {"latitude": 51.50, "longitude": -0.10, "radius_km": 10.0, "elevation_m": 25.0},
        "preferences": {
            "custom_aircraft": ["A320"],
            "selected_categories": [],
            "disabled_types": [],
            "spotting": {"approach_alerts": True, "min_confidence": "Low"},
        },
    }

    t0 = 1_796_751_000.0
    for step in range(4):
        ts = t0 + step * 5.0
        monkeypatch.setattr(monitor.time, "time", lambda cur=ts: cur)
        ac = NormalizedAircraft(
            icao24="4ba222",
            callsign="THY222",
            aircraft_type="A320",
            latitude=51.50 + 0.19 - step * 0.01,
            longitude=-0.10,
            altitude=3000.0,
            velocity=200.0,
            heading=180.0,
            position_age_s=0.5,
            observed_at=ts - 0.5,
            received_at=ts,
            source="adsb.lol",
        )
        local_history.add(ac.icao24, monitor._sample(ac, ts))
        await monitor._match_user_aircraft(user, [ac], {})
        state_doc = fake_db["approach_states"].docs[0]
        if step == 0:
            assert state_doc["initial_confirmation_count"] == 1
            assert sent == []
        elif step == 1:
            assert state_doc["initial_confirmation_count"] == 2
            assert sent == []
        elif step == 2:
            # Held on pending route lookup -> MUST NOT send, MUST preserve count=2
            assert sent == []
            assert state_doc["initial_confirmation_count"] == 2
            assert state_doc["initial_candidate_projected_closest_km"] == pytest.approx(2.5)
        elif step == 3:
            # Lookup resolved -> confirms 3/3 immediately without restarting from 0
            assert len(sent) == 1
            assert state_doc["message_id"] == 901


@pytest.mark.asyncio
async def test_camera_and_monitor_handle_zero_slant_km_overhead_pass_without_aborting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_796_751_000.0
    cam = SimpleNamespace(sensor_width_mm=22.3, sensor_height_mm=14.9, sensor_megapixels=32.5, crop_factor=1.6, model="EOS R7")
    lens = SimpleNamespace(min_focal_mm=200, max_focal_mm=800, model="RF 200-800mm")
    pred = predict_trajectory(
        [HistorySample(now, 51.5, -0.1, None, 250.0, 90.0, 0.0, 0.0)],
        51.5,
        -0.1,
        10.0,
        now=now,
    )
    rec = recommend_camera(
        camera=cam,
        lens=lens,
        aircraft_type="A320",
        prediction=pred,
        observer_lat=51.5,
        observer_lon=-0.1,
    )
    assert rec.focal_length.startswith("~")
    assert rec.frame_fill_pct is None
    assert rec.clipping_risk == "Unknown"

    # Also handle matching altitude == observer_altitude_m with horizontal_km=0 -> slant_km=0.0
    pred_same_alt = predict_trajectory(
        [HistorySample(now, 51.5, -0.1, 100.0, 250.0, 90.0, 0.0, 0.0)],
        51.5,
        -0.1,
        10.0,
        now=now,
        user_altitude_m=100.0,
    )
    rec_same_alt = recommend_camera(
        camera=cam,
        lens=lens,
        aircraft_type="A320",
        prediction=pred_same_alt,
        observer_lat=51.5,
        observer_lon=-0.1,
    )
    assert rec_same_alt.focal_length.startswith("~")

    # Direct frame_occupancy on distance_km=0.0 degrades safely without raising; negative still raises
    zero_est = frame_occupancy(22.3, 14.9, 200.0, 0.0, 35.8, 37.57)
    assert zero_est.clipping_risk == "High"
    with pytest.raises(ValueError):
        frame_occupancy(22.3, 14.9, 200.0, -1.0, 35.8, 37.57)

    # Even if _camera raises unexpectedly in monitor._match_user_aircraft, user cycle continues
    fake_db = _MemDb()
    local_history = monitor.TrajectoryHistoryStore(max_age_s=120, max_samples=64)
    sent: list[str] = []

    async def exploding_cam(*_a, **_kw):
        raise RuntimeError("boom camera")

    async def fake_route_eval(*_a, **_kw):
        return RouteGateResult(False, "BAW1", "inside radius")

    async def fake_send(_uid: int, ac, _pred, stage: str, _nid: str, msgid=None, **_kw) -> int:
        sent.append(ac.icao24)
        return msgid or 777

    monkeypatch.setattr(monitor, "get_db", lambda: fake_db)
    monkeypatch.setattr(monitor, "_history", local_history)
    monkeypatch.setattr(monitor, "_camera", exploding_cam)
    monkeypatch.setattr(monitor.route_history_service, "evaluate", fake_route_eval)
    monkeypatch.setattr(monitor, "send_or_update_approach", fake_send)
    monkeypatch.setattr(monitor, "enqueue_snapshot", lambda **_kw: None)
    monkeypatch.setattr(monitor, "enqueue_outcome", lambda **_kw: None)
    monkeypatch.setattr(
        monitor,
        "evaluate_pass_terrain_visibility",
        lambda **_kw: SimpleNamespace(
            status="clear",
            reason_code="TERRAIN_CLEAR_FLAT",
            terrain_data_version="v1",
            terrain_data_quality="verified",
            terrain_quality="verified",
        ),
    )

    user = {
        "user_id": 502,
        "location": {"latitude": 51.5, "longitude": -0.1, "radius_km": 10.0, "elevation_m": 25.0},
        "preferences": {
            "custom_aircraft": ["A320"],
            "selected_categories": [],
            "disabled_types": [],
            "spotting": {"approach_alerts": True, "min_confidence": "Low"},
        },
    }
    ac = NormalizedAircraft(
        icao24="400001",
        callsign="BAW1",
        aircraft_type="A320",
        latitude=51.5,
        longitude=-0.12,
        altitude=None,
        velocity=128.0,
        heading=90.0,
        position_age_s=0.0,
        observed_at=now,
        received_at=now,
        source="adsb.lol",
    )
    monkeypatch.setattr(monitor.time, "time", lambda: now)
    local_history.add(ac.icao24, HistorySample(now - 10.0, 51.5, -0.15, None, 250.0, 90.0, 0.0, 0.0))
    local_history.add(ac.icao24, HistorySample(now - 5.0, 51.5, -0.135, None, 250.0, 90.0, 0.0, 0.0))
    local_history.add(ac.icao24, monitor._sample(ac, now))
    delivered = await monitor._match_user_aircraft(user, [ac], {})
    assert delivered == 1
    assert sent == ["400001"]


@pytest.mark.asyncio
async def test_sentinel_record_region_prioritizes_airborne_over_ground_clutter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sn._last_saved.clear()
    sn._region_sample_cursors.clear()
    recorded: list[list[str]] = []

    async def fake_append_evidence(payload: dict[str, Any]) -> None:
        recorded.append([p["icao24"] for p in payload["points"]])

    async def fake_legacy(*_a, **_kw) -> int:
        return 0

    monkeypatch.setattr(sn, "append_evidence", fake_append_evidence)
    monkeypatch.setattr(sn, "_legacy_record_region", fake_legacy)

    region = next(r for r in sn.EUROPE_SENTINELS if r.id == "london")
    ground_clutter = [
        NormalizedAircraft(
            icao24=f"00{i:04x}",
            callsign=f"GND{i:03d}",
            latitude=51.47,
            longitude=-0.45,
            altitude=None,
            velocity=5.0,
            heading=90.0,
            position_age_s=1.0,
            source_freshness_s=1.0,
            on_ground=True,
            source="adsb.fi",
        )
        for i in range(90)
    ]
    airborne = [
        NormalizedAircraft(
            icao24=f"ff{i:04x}",
            callsign=f"AIR{i:03d}",
            latitude=51.40,
            longitude=-0.20,
            altitude=4500.0,
            velocity=200.0,
            heading=180.0,
            position_age_s=1.0,
            source_freshness_s=1.0,
            on_ground=False,
            source="adsb.fi",
        )
        for i in range(40)
    ]
    try:
        await sn._record_region(region, [*ground_clutter, *airborne], "adsb.fi", 1000.0)
        assert len(recorded) == 1
        assert len(recorded[0]) == sn.MAX_POINTS_PER_POLL
        airborne_ids = {ac.icao24 for ac in airborne}
        assert airborne_ids.issubset(set(recorded[0]))
    finally:
        sn._last_saved.clear()
        sn._region_sample_cursors.clear()


@pytest.mark.asyncio
async def test_monitor_non_pending_route_veto_still_resets_confirmation_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_db = _MemDb()
    local_history = monitor.TrajectoryHistoryStore(max_age_s=120, max_samples=64)

    async def fake_send(*_a, **_kw) -> int:
        return 901

    route_responses = iter([
        RouteGateResult(False, "THY222", "destination unavailable; live trajectory authoritative"),
        RouteGateResult(True, "THY222", "known destination IST is reached before projected observer CPA"),
    ])

    async def fake_route_eval(*_a, **_kw):
        return next(route_responses)

    async def fake_env(*_a, **_kw):
        return {}

    async def fake_cam(*_a, **_kw):
        return None

    monkeypatch.setattr(monitor, "get_db", lambda: fake_db)
    monkeypatch.setattr(monitor, "_history", local_history)
    monkeypatch.setattr(monitor, "send_or_update_approach", fake_send)
    monkeypatch.setattr(monitor.route_history_service, "evaluate", fake_route_eval)
    monkeypatch.setattr(monitor, "enqueue_snapshot", lambda **_kw: None)
    monkeypatch.setattr(monitor, "enqueue_outcome", lambda **_kw: None)
    monkeypatch.setattr(monitor, "_environment", fake_env)
    monkeypatch.setattr(monitor, "_camera", fake_cam)
    monkeypatch.setattr(
        monitor,
        "predict_trajectory",
        lambda *_a, **_kw: TrajectoryPrediction(
            state="Approaching",
            confidence="High",
            confidence_score=0.92,
            current_distance_km=22.0,
            current_slant_km=22.2,
            distance_trend_km_s=-0.2,
            projected_closest_km=2.5,
            projected_closest_slant_km=3.0,
            time_to_cpa_s=85.0,
            radius_entry_s=45.0,
            enters_alert_radius=True,
            already_passed=False,
            turning_away=False,
            stale=False,
            turn_rate_deg_s=0.0,
            acceleration_kts_s=0.0,
            heading_stability_deg=0.5,
            speed_stability_kts=1.0,
            reason="approaching",
        ),
    )
    monkeypatch.setattr(
        monitor,
        "evaluate_pass_terrain_visibility",
        lambda **_kw: SimpleNamespace(
            status="clear",
            reason_code="TERRAIN_CLEAR_FLAT",
            terrain_data_version="v1",
            terrain_data_quality="verified",
            terrain_quality="verified",
        ),
    )

    user = {
        "user_id": 503,
        "location": {"latitude": 51.50, "longitude": -0.10, "radius_km": 10.0, "elevation_m": 25.0},
        "preferences": {
            "custom_aircraft": ["A320"],
            "selected_categories": [],
            "disabled_types": [],
            "spotting": {"approach_alerts": True, "min_confidence": "Low"},
        },
    }
    t0 = 1_796_751_000.0
    for step in range(2):
        ts = t0 + step * 5.0
        monkeypatch.setattr(monitor.time, "time", lambda cur=ts: cur)
        ac = NormalizedAircraft(
            icao24="4ba333",
            callsign="THY222",
            aircraft_type="A320",
            latitude=51.69 - step * 0.01,
            longitude=-0.10,
            altitude=3000.0,
            velocity=200.0,
            heading=180.0,
            position_age_s=0.5,
            observed_at=ts - 0.5,
            received_at=ts,
            source="adsb.lol",
        )
        local_history.add(ac.icao24, monitor._sample(ac, ts))
        await monitor._match_user_aircraft(user, [ac], {})

    state_doc = fake_db["approach_states"].docs[0]
    assert state_doc["initial_confirmation_count"] == 0


@pytest.mark.asyncio
async def test_monitor_environment_passes_observer_elevation_to_sky_advisory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_low_horizon: list[float | None] = []
    captured_sky: list[float | None] = []

    monkeypatch.setattr(monitor.enrichment, "get", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        monitor,
        "get_solar_context",
        lambda *_a, **_kw: SimpleNamespace(elevation_deg=35.0, lighting_relationship="side light"),
    )
    monkeypatch.setattr(
        monitor,
        "celestial_positions",
        lambda *_a, **_kw: {
            "sun_azimuth_deg": None,
            "sun_elevation_deg": None,
            "moon_azimuth_deg": None,
            "moon_elevation_deg": None,
        },
    )

    def fake_low_horizon(**kwargs):
        captured_low_horizon.append(kwargs.get("observer_elevation_m"))
        return None, ""

    def fake_sky_advisory(**kwargs):
        captured_sky.append(kwargs.get("observer_elevation_m"))
        return SimpleNamespace(condition_label="Clear", visibility_probability_pct=95, inline_notes=[])

    monkeypatch.setattr(monitor, "evaluate_low_horizon_building_advisory", fake_low_horizon)
    monkeypatch.setattr(monitor, "evaluate_spotting_sky_advisory", fake_sky_advisory)

    pred = SimpleNamespace(current_distance_km=5.0, path=[])
    ac = NormalizedAircraft(icao24="400001", latitude=39.75, longitude=-104.99, altitude=None)
    spot = {"solar_crossing_alerts": False, "moon_crossing_alerts": False}

    # Primary key `elevation_m` (e.g. non-airport high-elevation site)
    user_elev = {"location": {"latitude": 39.75, "longitude": -104.99, "elevation_m": 1655.0}}
    await monitor._environment(user_elev, ac, pred, spot)
    assert captured_low_horizon[-1] == pytest.approx(1655.0)
    assert captured_sky[-1] == pytest.approx(1655.0)

    # Legacy fallback key `altitude_m` when `elevation_m` is absent
    user_alt = {"location": {"latitude": 39.75, "longitude": -104.99, "altitude_m": 1200.0}}
    await monitor._environment(user_alt, ac, pred, spot)
    assert captured_low_horizon[-1] == pytest.approx(1200.0)
    assert captured_sky[-1] == pytest.approx(1200.0)
