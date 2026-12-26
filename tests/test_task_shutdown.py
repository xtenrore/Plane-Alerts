"""Shutdown must finish quickly even when a stop request is swallowed."""
from __future__ import annotations

import asyncio
import time

import httpx

from app import main as main_mod
from app.intelligence.route_oracle_client_v68 import RouteOracleClient
from app.route_oracle import RouteOracleQuery
from app.task_shutdown import stop_tasks


def _query(icao24: str) -> RouteOracleQuery:
    return RouteOracleQuery(
        callsign="THY1", icao24=icao24, now_utc=1.8e9, latitude=41.0, longitude=28.6,
        altitude_ft=6000.0, ground_speed_kt=240.0, track_deg=90.0, vertical_rate_fpm=-500.0,
        user_lat=41.0, user_lon=28.9, alert_radius_km=5.0, live_eta_to_cpa_s=150.0,
        live_eta_to_radius_s=110.0, live_projected_cpa_km=0.1, live_current_distance_km=19.0,
    )


def _slow_client() -> RouteOracleClient:
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5.0)
        return httpx.Response(200, json={})

    return RouteOracleClient(
        base_url="http://127.0.0.1:19999",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(slow)),
    )


def test_monitor_loop_stops_on_first_request_while_waiting_for_the_route_check(monkeypatch):
    async def _run() -> None:
        client = _slow_client()
        waiting = asyncio.Event()
        cycles = 0

        async def cycle() -> None:
            nonlocal cycles
            cycles += 1
            waiting.set()
            await client.poll_or_start_evaluation(user_id=cycles, query=_query("4bb001"), inline_wait_s=1.0)

        monkeypatch.setattr(main_mod, "run_monitor_cycle", cycle)
        task = asyncio.create_task(main_mod._monitor_loop())
        await waiting.wait()
        await asyncio.sleep(0.05)
        task.cancel()  # exactly once: the route check itself must not swallow it
        done, _ = await asyncio.wait({task}, timeout=0.5)
        assert done and task.cancelled()
        assert cycles == 1

    asyncio.run(_run())


def test_route_check_still_returns_pending_and_keeps_searching_on_timeout():
    async def _run() -> None:
        client = _slow_client()
        result = await client.poll_or_start_evaluation(user_id=1, query=_query("4bb002"), inline_wait_s=0.02)
        assert result.status == "PENDING"
        search = next(iter(client._inflight.values())).task
        assert not search.done()
        search.cancel()

    asyncio.run(_run())


def test_stop_tasks_repeats_a_request_that_was_swallowed_once():
    async def _run() -> None:
        swallowed = 0

        async def worker() -> None:
            nonlocal swallowed
            while True:
                try:
                    await asyncio.sleep(60)
                except asyncio.CancelledError:
                    if swallowed:
                        raise
                    swallowed += 1

        task = asyncio.create_task(worker())
        await asyncio.sleep(0)
        assert await stop_tasks([task, None], attempt_timeout_s=0.05) == set()
        assert swallowed == 1 and task.cancelled()

    asyncio.run(_run())


def test_stop_tasks_gives_up_after_a_bounded_time_and_reports_the_task():
    async def _run() -> None:
        release = False

        async def stubborn() -> None:
            while not release:
                try:
                    await asyncio.sleep(0.01)
                except asyncio.CancelledError:
                    pass

        task = asyncio.create_task(stubborn())
        await asyncio.sleep(0)
        started = time.monotonic()
        assert await stop_tasks([task], attempt_timeout_s=0.05, max_attempts=3) == {task}
        assert time.monotonic() - started < 1.0
        release = True
        await task

    asyncio.run(_run())


def test_stop_tasks_survives_a_task_that_failed(caplog):
    async def _run() -> None:
        async def broken() -> None:
            raise RuntimeError("boom")

        task = asyncio.create_task(broken(), name="broken-worker")
        await asyncio.sleep(0)
        assert await stop_tasks([task]) == set()

    asyncio.run(_run())
    assert "broken-worker" in caplog.text
