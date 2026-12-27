"""Plane Alerts runtime, Telegram bot and resilient integrated aircraft worker."""
from __future__ import annotations

import asyncio
import gc
import logging
import hashlib
import hmac
from collections import OrderedDict
import os
import platform
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncGenerator

from fastapi import FastAPI, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from telegram import BotCommand, Update
from telegram.error import Forbidden, InvalidToken, RetryAfter
from telegram.ext import Application

from app.admin.auth import DelegatedAdminMiddleware
from app.admin.routes import router as admin_router
from app.admin.v36_routes import router as admin_v36_router
from app.admin.ai_ops_routes_v63 import ai_ops_scheduler_loop, router as ai_ops_router
from app.v7.api_access import api_access
from app.v7.daily_summary import daily_summary_scheduler_loop
from app.v7.db import v7_db
from app.v7.email.manager import email_manager
from app.v7.frontend_routes import frontend_router, has_built_frontend, serve_spa_index
from app.v7.housekeeping import accounts_housekeeping_loop
from app.v7.live_pages import live_pages
from app.v7.own_keys import own_keys_loop
from app.v7.public_api_v1 import router as public_api_v1_router
from app.v7.relay_client import community_relay_client
from app.v7.requests_desk import requests_loop, tell_owners
from app.v7.router import router as v7_router
from app.v7.verification_dispatcher import register_email_sender
from app.v7.videos import PART as VIDEOS_PART, videos_loop
from app.aircraft.api_keys import opensky_key_manager
from app.aircraft.providers import close_http_client
from app.aircraft.type_register import type_register
from app.bot.handlers import register_handlers
from app.bot.next60 import build_next60_docs, register_next60_handlers
from app.bot.next60_web import NEXT60_HTML, serialize_next60, validate_telegram_init_data
from app.bot.profile_handlers import register_profile_handlers
from app.bot.profile_experience_v54 import register_v54_handlers
from app.bot.profile_legacy import register_profile_legacy_handlers
from app.bot.storage_failure_v48 import register_storage_failure_handler
from app.blackbox import blackbox
from app.config import settings
from app.version import VERSION, COMMIT
from app.worker import timing
from app.worker.notification_telemetry import close as close_notification_telemetry
from app.worker.notification_telemetry import snapshot as notification_telemetry_snapshot
from app.worker.optional_work import enrichment
from app.database import close_db, connect_db, ping_db, system_status_col, users_col
from app.front_door import FrontDoor, crowd
from app.logging_security import configure_secure_logging
from app.photography.telegram import register_photography_handlers
from app.prediction_lab_files_v55 import append_evidence
from app.prediction_lab_recorder import recorder as evidence_recorder
from app.intelligence import next60_audit
from app.recovery import caretaker
from app.sentinel_network import EUROPE_SENTINELS, run_sentinel_network
from app.storage_metrics_v48 import error_text, storage_metrics
from app.site_origins import NeverKept, SiteOrigins
from app.spare_memory import give_back_now_and_then
from app.storage_pressure import gauge as pressure_gauge
from app.storage_protocol_v61 import storage_maintenance_loop
from app.storage_runtime_v48 import storage_runtime
from app.storage_space import disk_is_full, disk_report
from app.task_shutdown import stop_tasks
from app.telemetry_v67 import community_telemetry, telemetry_heartbeat_loop
from app.worker import v36 as alert_round
from app.worker.alert_delivery import alert_delivery
from app.worker.monitor import get_cycle_stats, init_services
from app.worker.notifications import close_delivery
from app.worker.optional_work import terrain_dem_cache
from app.worker.v36 import run_monitor_cycle_v36 as run_monitor_cycle

logger = logging.getLogger(__name__)
telegram_app: Application | None = None
_telegram_refused = False
_server_start_time: float = time.time()
_recent_updates: OrderedDict[int, float] = OrderedDict()


def webhook_secret() -> str:
    explicit = settings.webhook_secret.strip()
    token = settings.telegram_bot_token.strip()
    return explicit or (hmac.new(token.encode(), b"plane-alerts-telegram-webhook-v1", hashlib.sha256).hexdigest() if token else "")


async def _monitor_loop() -> None:
    """Run ADS-B monitoring independently from non-critical Mongo availability."""
    logger.info(
        "Integrated ADS-B worker enabled: base interval=%ds, shared polling + Plane Alerts v%s active",
        settings.poll_interval_seconds,
        VERSION,
    )
    first_cycle_confirmed = False
    while True:
        cycle_started = timing.start_cycle()
        try:
            await run_monitor_cycle()
            if not first_cycle_confirmed:
                stats = get_cycle_stats()
                if int(stats.get("total_cycles", 0) or 0) > 0:
                    logger.info(
                        "Integrated ADS-B worker first cycle completed: total_cycles=%s duration_ms=%s",
                        stats.get("total_cycles"),
                        stats.get("last_cycle_duration_ms"),
                    )
                    first_cycle_confirmed = True
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Integrated ADS-B monitor iteration failed")

        caretaker.beat("aircraft-monitor")
        timing.finish_cycle(cycle_started)
        if get_cycle_stats().get("total_cycles", 0) % 12 == 0:
            logger.info("monitor_timing %s", timing.snapshot())
        elapsed = time.monotonic() - cycle_started
        delay = max(0.25, float(settings.poll_interval_seconds) - elapsed)
        await asyncio.sleep(delay)


async def _until_it_works(step: Callable[[], Awaitable[None]], tried: asyncio.Event) -> None:
    """Repeat a start-up step until it succeeds, for example while a database is locked or the disk is full."""
    pause = 1.0
    while True:
        try:
            await step()
            return
        except Exception as exc:
            logger.warning("startup_step_failed step=%s error=%s retry_in_s=%.0f", step.__name__, error_text(exc), pause)
        finally:
            tried.set()
        await asyncio.sleep(pause)
        pause = min(10.0, pause * 2.0)


async def _start_telegram(application: Application) -> None:
    """Every step may be repeated: what is done already is not done again."""
    await application.initialize()
    if not application.running:
        await application.start()
    try:
        await application.bot.set_my_commands(
            [
                BotCommand("start", "Set up aircraft alerts"),
                BotCommand("profiles", "Manage alert profiles"),
                BotCommand("status", "Show monitoring status"),
                BotCommand("next60", "Planes expected in the next 60 minutes"),
                BotCommand("forecast", "Alias for the Next 60 Minutes forecast"),
                BotCommand("location", "Set monitoring / shooting location"),
                BotCommand("preferences", "Edit the active alert profile"),
                BotCommand("settings", "Edit alert settings"),
                BotCommand("camera", "Set your camera body"),
                BotCommand("lens", "Set the aircraft lens"),
                BotCommand("photo", "Get live best-shot camera settings"),
                BotCommand("conditions", "Show weather / sun / haze conditions"),
                BotCommand("spotting", "Open Spotting Mode"),
                BotCommand("terms", "Terms of use & privacy notice"),
                BotCommand("help", "Show all commands"),
            ]
        )
    except Exception as exc:
        logger.warning("Could not update Telegram command menu: %s", exc)

    webhook_url = settings.webhook_url.strip()
    if webhook_url:
        full_webhook_url = f"{webhook_url.rstrip('/')}/webhook"
        logger.info("Registering Telegram webhook: %s", full_webhook_url)
        await application.bot.set_webhook(url=full_webhook_url, secret_token=webhook_secret(), drop_pending_updates=False)
    else:
        logger.info("Starting Telegram long polling.")
        await application.bot.delete_webhook(drop_pending_updates=False)
        if application.updater and not application.updater.running:
            await application.updater.start_polling(drop_pending_updates=False)


async def _connect_telegram(application: Application, *, first_pause_s: float = 3.0, longest_pause_s: float = 60.0) -> None:
    """Start the bot beside the server, and keep trying. The internet may come back long after the server started."""
    global _telegram_refused
    _telegram_refused = False
    pause = first_pause_s
    while True:
        try:
            await _start_telegram(application)
            return
        except (InvalidToken, Forbidden) as exc:
            _telegram_refused = True
            logger.error("Telegram does not accept TELEGRAM_BOT_TOKEN, the bot stays off: %s", type(exc).__name__)
            return
        except Exception as exc:
            wait = exc.retry_after if isinstance(exc, RetryAfter) else 0
            seconds = wait.total_seconds() if isinstance(wait, timedelta) else float(wait)
            logger.warning("telegram_not_connected error=%s retry_in_s=%.0f", error_text(exc), max(pause, seconds))
        await asyncio.sleep(max(pause, seconds))
        pause = min(longest_pause_s, pause * 2.0)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    global telegram_app

    configure_secure_logging()
    logger.info("Initializing Plane Alerts v%s reliability runtime...", VERSION)
    # Looking up the address of a server takes one of these threads, for many seconds while the connection is
    # down. The usual handful would then keep everything else waiting that needs a thread.
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(32, thread_name_prefix="worker"))
    register_email_sender(email_manager.send_auth_code_callback, email_manager.next_code_at)

    async def open_accounts() -> None:
        await v7_db.ainit()
        await asyncio.to_thread(email_manager.ensure_default_providers)

    async def open_storage() -> None:
        await storage_runtime.warm(await connect_db(max_retries=1, retry_delay=1.0, timeout_ms=5000))
        storage_runtime.start()

    # Both normally take a moment. When one does not work, the server starts anyway and keeps trying.
    tried = [asyncio.Event(), asyncio.Event()]
    accounts_task = asyncio.create_task(_until_it_works(open_accounts, tried[0]), name="accounts-database")
    storage_task = asyncio.create_task(_until_it_works(open_storage, tried[1]), name="storage-connect")
    await asyncio.wait({asyncio.create_task(event.wait()) for event in tried}, timeout=10.0)

    storage_runtime.on_saved = live_pages.note
    key_count = opensky_key_manager.load_keys()
    logger.info("OpenSky key manager: %d key(s) available.", key_count)
    await init_services()

    # Every loop below is started again by itself when it stops. The alert loop must also give signs of life: one round
    # is ended after two minutes at the latest, so four minutes of silence mean that it hangs.
    caretaker.on_trouble = _call_the_owner
    caretaker.run("aircraft-monitor", _monitor_loop, silent_s=240.0, vital=True)
    caretaker.run("storage-maintenance", storage_maintenance_loop)
    caretaker.run("pressure-gauge", pressure_gauge.watch)
    caretaker.run("prediction-lab-europe-sentinels", run_sentinel_network)
    logger.info("Prediction Lab Europe sentinel network enabled: regions=%d shadow_only=true", len(EUROPE_SENTINELS))

    telegram_task: asyncio.Task[None] | None = None
    bot_token = settings.telegram_bot_token.strip()
    if bot_token and bot_token != "your_bot_token_from_botfather":
        try:
            telegram_app = Application.builder().token(bot_token).update_queue(asyncio.Queue(maxsize=256)).concurrent_updates(False).build()
            register_storage_failure_handler(telegram_app)
            register_profile_legacy_handlers(telegram_app)
            register_v54_handlers(telegram_app)
            register_profile_handlers(telegram_app)
            register_handlers(telegram_app)
            register_next60_handlers(telegram_app)
            register_photography_handlers(telegram_app)
            telegram_task = asyncio.create_task(_connect_telegram(telegram_app), name="telegram-connect")
        except Exception as exc:
            logger.exception("Failed to initialize Telegram bot: %s", exc)
    else:
        logger.warning("TELEGRAM_BOT_TOKEN is not configured; Telegram runtime disabled.")

    for name, loop in (
        ("ai-ops", ai_ops_scheduler_loop),
        ("community-telemetry-heartbeat", telemetry_heartbeat_loop),
        ("v7-daily-summary-scheduler", daily_summary_scheduler_loop),
        ("v7-community-relay-client", community_relay_client.run_forever),
        ("v7-accounts-housekeeping", accounts_housekeeping_loop),
        ("v7-requests", requests_loop),
        ("v7-own-keys", own_keys_loop),
        ("aircraft-types", lambda: type_register.keep_fresh(v7_db.path.parent / "aircraft-types.bin")),
        ("spare-memory", give_back_now_and_then),
        ("next60-audit", next60_audit.run),
        ("blackbox", lambda: blackbox.run(_report_outage)),
    ):
        caretaker.run(name, loop)
    caretaker.run(VIDEOS_PART, videos_loop, silent_s=900.0)  # one piece of an upload can take minutes on a bad line
    blackbox.readings = _readings
    await _look_back()
    care_task = asyncio.create_task(caretaker.watch(), name="caretaker")

    # A full garbage collection stops everything while it looks at every object, 0.2 s every few seconds with 100
    # users. What is loaded by now stays for good and need not be looked at again, and new objects can wait longer.
    gc.collect()
    gc.freeze()
    gc.set_threshold(10_000, 20, 20)

    yield

    logger.info("Shutting down Plane Alerts v%s...", VERSION)
    background = (
        *caretaker.tasks(), storage_task, accounts_task,
    )
    await stop_tasks((care_task,))  # first, or it would start again what is stopped now
    if telegram_task is not None:
        await stop_tasks((telegram_task,))
    # What alerts need comes first. A step that fails must not keep the ones after it from saving.
    steps: tuple[tuple[str, Callable[[], Awaitable[Any]]], ...] = (
        ("telegram", _stop_telegram),
        ("background tasks", lambda: stop_tasks(background)),
        ("alert round", alert_round.close),
        ("messages under way", close_delivery),
        ("alert states", storage_runtime.close),
        ("alert history", close_notification_telemetry),
        ("prediction lab", lambda: asyncio.to_thread(evidence_recorder.close)),
        ("terrain", terrain_dem_cache.close),
        ("extras", enrichment.close),
        ("telemetry", community_telemetry.close),
        ("flight data", close_http_client),
        ("API use", api_access.save),
        ("database", close_db),
    )
    for name, close in steps:
        try:
            await close()
        except Exception:
            logger.exception("shutdown_step_failed step=%s", name)
    try:
        blackbox.write_alive(stopped="stop")
    except OSError as exc:
        logger.warning("last_sign_of_life_not_written error=%s", type(exc).__name__)


async def _call_the_owner(part: str, why: str) -> None:
    await tell_owners("A part of the server needs help.", f"{part}: {why}. Starting it again did not help.", "/admin-v7?tab=uptime")


def _readings() -> dict[str, float | None]:
    stats, looked = get_cycle_stats(), alert_round.lookout.snapshot()
    return {"round_ms": float(stats.get("last_cycle_duration_ms") or 0.0), "answer_ms": round(crowd.answer_s * 1000.0, 1), "data_age_s": looked.get("picture_age_p50_s")}


async def _report_outage(outage: dict[str, Any]) -> None:
    """One entry for the Prediction Lab. Only a crash of Plane Alerts itself is marked as a bug."""
    logger.warning("outage cause=%s seconds=%.0f", outage["cause"], outage["ended"] - outage["began"])
    await append_evidence({
        "kind": "outage_report", "captured_at": datetime.now(timezone.utc), "cause": outage["cause"], "is_bug": outage["is_bug"],
        "began_at": datetime.fromtimestamp(outage["began"], timezone.utc), "ended_at": datetime.fromtimestamp(outage["ended"], timezone.utc),
        "seconds": round(outage["ended"] - outage["began"]), "detail": outage["detail"],
    })


async def _look_back() -> None:
    try:
        outage = await asyncio.to_thread(blackbox.came_back)
        if outage:
            await _report_outage(outage)
    except Exception:
        logger.exception("last_outage_not_reported")


async def _stop_telegram() -> None:
    if telegram_app is None:
        return

    async def stop() -> None:
        if telegram_app.updater and telegram_app.updater.running:
            await telegram_app.updater.stop()
        if telegram_app.running:
            await telegram_app.stop()
        await telegram_app.shutdown()

    try:
        await asyncio.wait_for(stop(), timeout=10.0)  # without a connection the library waits much longer
    except Exception as exc:
        logger.warning("Error stopping Telegram app: %s", type(exc).__name__)


app = FastAPI(
    title="Plane Alerts",
    description="Deterministic real-time ADS-B spotting intelligence with storage-isolated live alerts",
    version=VERSION,
    lifespan=lifespan,
)


@app.exception_handler(RequestValidationError)
async def _not_understood(_request: Request, exc: RequestValidationError) -> JSONResponse:
    """What is wrong and where, without repeating the input: a NaN or half a character in it cannot be sent back."""
    wrong = [{"type": item["type"], "loc": [str(part).encode("ascii", "replace").decode() if isinstance(part, str) else part for part in item["loc"]], "msg": item["msg"]} for item in exc.errors()]
    return JSONResponse({"detail": wrong}, status_code=422)


app.add_middleware(NeverKept)
app.add_middleware(SiteOrigins)
app.add_middleware(DelegatedAdminMiddleware)
app.add_middleware(FrontDoor)  # added last, so it comes first
app.include_router(admin_router, prefix="/admin", tags=["admin"])
app.include_router(admin_v36_router, prefix="/admin", tags=["admin-v3.6"])
app.include_router(ai_ops_router)
app.include_router(v7_router)
app.include_router(public_api_v1_router)
app.include_router(frontend_router)


@app.get("/next60-ui", response_class=HTMLResponse)
async def next60_ui() -> HTMLResponse:
    return HTMLResponse(content=NEXT60_HTML, headers={"Cache-Control": "no-store"})


@app.post("/api/next60")
async def next60_api(request: Request) -> Response:
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse(
            {"detail": "invalid request"},
            status_code=status.HTTP_400_BAD_REQUEST,
            headers={"Cache-Control": "no-store"},
        )

    init_data = str((payload or {}).get("init_data") or "") if isinstance(payload, dict) else ""
    user_id = validate_telegram_init_data(init_data, settings.telegram_bot_token)
    if user_id is None:
        return JSONResponse(
            {"detail": "unauthorized"},
            status_code=status.HTTP_401_UNAUTHORIZED,
            headers={"Cache-Control": "no-store"},
        )

    try:
        user_doc = await asyncio.wait_for(
            users_col().find_one({"user_id": user_id}, {"setup_complete": 1}),
            timeout=1.0,
        )
    except Exception:
        return JSONResponse(
            {"detail": "Storage is temporarily unavailable. Live aircraft monitoring is still running when cached configuration is available."},
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            headers={"Cache-Control": "no-store"},
        )
    if not user_doc or not user_doc.get("setup_complete"):
        return JSONResponse(
            {"detail": "setup required"},
            status_code=status.HTTP_403_FORBIDDEN,
            headers={"Cache-Control": "no-store"},
        )

    now = datetime.now(timezone.utc)
    docs = await build_next60_docs(user_id, now)
    return JSONResponse(serialize_next60(now, docs), headers={"Cache-Control": "no-store"})


@app.api_route("/", methods=["GET", "HEAD"], response_class=Response)
async def root_health_check(request: Request) -> Response:
    host = (request.headers.get("host") or "").lower().split(":")[0]
    if request.method == "GET" and host.startswith("api."):
        from app.v7.public_api_v1 import public_api_docs_portal

        return await public_api_docs_portal()
    accept = (request.headers.get("accept") or "").lower()
    if request.method == "GET" and "text/html" in accept and has_built_frontend():
        return serve_spa_index()
    return Response(content="OK", media_type="text/plain", status_code=status.HTTP_200_OK)


def _bot_status() -> str:
    if not settings.telegram_bot_token or settings.telegram_bot_token == "your_bot_token_from_botfather":
        return "unconfigured"
    if telegram_app and telegram_app.running:
        return "webhook" if settings.webhook_url.strip() else "polling"
    # Without Telegram the website, push messages and the alert round all work. That is no reason to be "not ready".
    return "connecting" if telegram_app and not _telegram_refused else "stopped"


def _in_process_worker_info() -> dict[str, Any]:
    stats = get_cycle_stats()
    total = int(stats.get("total_cycles", 0) or 0)
    last_cycle = float(stats.get("last_cycle_time", 0.0) or 0.0)
    stale = total <= 0 or (last_cycle > 0 and time.time() - last_cycle > settings.poll_interval_seconds * 4)
    return {
        "status": "stale" if stale else "active",
        "version": VERSION,
        "commit": COMMIT,
        "total_cycles": total,
        "last_cycle_duration_ms": stats.get("last_cycle_duration_ms", 0.0),
        "seconds_since_last_cycle": round(max(0.0, time.time() - last_cycle), 1) if last_cycle else None,
        "polling_mode": "adaptive-shared-regions-priority-storage-isolated",
    }


class SharedAnswer:
    """An answer that is the same for everybody: worked out once and shared for a moment."""

    def __init__(self, work: Callable[[], Awaitable[dict[str, Any]]], seconds: float) -> None:
        self._work, self._seconds = work, seconds
        self._task: asyncio.Task[dict[str, Any]] | None = None
        self._fresh_until = 0.0

    async def __call__(self) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        if self._task is None or self._task.get_loop() is not loop or (self._task.done() and time.monotonic() >= self._fresh_until):
            self._task = loop.create_task(self._refresh())
        return await asyncio.shield(self._task)

    async def _refresh(self) -> dict[str, Any]:
        self._fresh_until = 0.0
        answer = await self._work()
        self._fresh_until = time.monotonic() + self._seconds
        return answer


async def _health() -> dict[str, Any]:
    db_ok = await ping_db(timeout_s=0.75)
    bot_status = _bot_status()
    worker_info = _in_process_worker_info()
    sentinel_info: dict[str, Any] = {"enabled": True, "regions": len(EUROPE_SENTINELS), "mode": "shadow-only"}

    if db_ok:
        try:
            doc = await asyncio.wait_for(system_status_col().find_one({"_id": "monitor_worker"}), timeout=0.75)
            if doc:
                worker_info.update({
                    "shared_regions_last_cycle": doc.get("shared_regions_last_cycle", 0),
                    "provider_queries_last_cycle": doc.get("provider_queries_last_cycle", 0),
                    "shared_snapshot_cache_hits_last_cycle": doc.get("shared_snapshot_cache_hits_last_cycle", 0),
                    "priority_users_last_cycle": doc.get("priority_users_last_cycle", 0),
                    "deferred_users_last_cycle": doc.get("deferred_users_last_cycle", 0),
                    "notifications_paused_last_cycle": doc.get("notifications_paused_last_cycle", 0),
                })
            sentinel_doc = await asyncio.wait_for(system_status_col().find_one({"_id": "prediction_lab_sentinels"}), timeout=0.75)
            if sentinel_doc:
                sentinel_info.update({
                    "last_region": sentinel_doc.get("last_region"),
                    "last_provider": sentinel_doc.get("last_provider"),
                    "last_aircraft": sentinel_doc.get("last_aircraft", 0),
                    "last_points_stored": sentinel_doc.get("last_points_stored", 0),
                    "poll_interval_seconds": sentinel_doc.get("poll_interval_seconds", 30),
                })
        except Exception:
            db_ok = False

    runtime_storage = storage_runtime.snapshot()
    storage_diag = storage_metrics.snapshot(
        write_queue_depth=int(runtime_storage["critical_write_queue_depth"]) + int(runtime_storage["status_write_queue_depth"]),
        optional_queue_depth=int(runtime_storage["optional_write_queue_depth"]),
    )
    live_worker = worker_info.get("status") == "active"
    application_ready = bool(storage_runtime.monitoring_safe and live_worker and bot_status != "stopped")
    saving = runtime_storage["flush_failures"] < 3
    application_status = "healthy" if application_ready and saving and not disk_is_full() else "degraded"

    from app.intelligence.diagnostics_v6 import DEFAULT_DIAGNOSTIC_COLLECTOR_V6

    return {
        "status": application_status,
        "application_ready": application_ready,
        "version": VERSION,
        "commit": COMMIT,
        "release_match": worker_info.get("version") == VERSION and worker_info.get("commit") == COMMIT,
        "timing": timing.snapshot(),
        "optional_work": {"pending": len(enrichment.pending), "dropped": enrichment.dropped, "failures": enrichment.failures},
        "disk": disk_report(),
        "extras": pressure_gauge.snapshot(),
        "front_door": crowd.snapshot(),
        "parts": caretaker.snapshot(),
        "evidence": evidence_recorder.snapshot(),
        "alert_delivery": alert_delivery.snapshot(),
        "notification_telemetry": notification_telemetry_snapshot(),
        "diagnostics_v6": DEFAULT_DIAGNOSTIC_COLLECTOR_V6.summary_snapshot(),
        "database_connected": db_ok,
        "database_degraded": not db_ok,
        "storage_runtime": runtime_storage,
        "storage_diagnostics": storage_diag,
        "bot_mode": bot_status,
        "uptime_seconds": round(time.time() - _server_start_time, 1),
        "worker": worker_info,
        "sentinel_network": sentinel_info,
        "spotting_intelligence": {
            "deterministic_core": True,
            "terminal_arrival_ensemble": True,
            "prediction_lab": True,
            "next_60_shadow": True,
            "europe_sentinel_shadow": True,
            "gemini_advisor_enabled": bool(settings.gemini_api_key.strip()),
            "weather_provider": "Open-Meteo",
            "shared_adaptive_adsb_polling": True,
            "priority_admin_controls": True,
            "monochrome_ui": True,
            "alert_profiles": True,
            "profile_presets_v54": True,
            "storage_isolated_live_path": True,
        },
        "python_version": platform.python_version(),
    }


_shared_health = SharedAnswer(_health, 1.0)


@app.api_route("/health", methods=["GET", "HEAD"])
async def health_check() -> dict[str, Any]:
    return await _shared_health()


async def _stats() -> dict[str, Any]:
    active_users = len(storage_runtime.active_users())
    total_users = active_users
    worker_metrics: dict[str, Any] = {}
    if await ping_db(timeout_s=0.5):
        try:
            active_users = await asyncio.wait_for(users_col().count_documents({"setup_complete": True}), timeout=0.75)
            total_users = await asyncio.wait_for(users_col().count_documents({}), timeout=0.75)
            doc = await asyncio.wait_for(system_status_col().find_one({"_id": "monitor_worker"}), timeout=0.75)
            if doc:
                worker_metrics = {
                    "version": doc.get("plane_version") or VERSION,
                    "commit": doc.get("plane_commit") or COMMIT,
                    "shared_regions_last_cycle": doc.get("shared_regions_last_cycle", 0),
                    "provider_queries_last_cycle": doc.get("provider_queries_last_cycle", 0),
                    "shared_snapshot_cache_hits_last_cycle": doc.get("shared_snapshot_cache_hits_last_cycle", 0),
                    "priority_users_last_cycle": doc.get("priority_users_last_cycle", 0),
                    "deferred_users_last_cycle": doc.get("deferred_users_last_cycle", 0),
                    "notifications_paused_last_cycle": doc.get("notifications_paused_last_cycle", 0),
                    "polling_mode": doc.get("polling_mode", "adaptive-shared-regions-priority-storage-isolated"),
                }
        except Exception:
            pass
    return {
        "version": VERSION,
        "commit": COMMIT,
        "active_users": active_users,
        "total_users": total_users,
        "poll_interval_seconds": settings.poll_interval_seconds,
        "base_monitor_interval_seconds": settings.poll_interval_seconds,
        "discovery_poll_interval_seconds": 15,
        "hot_region_poll_interval_seconds": 5,
        "priority_hot_interval_seconds": 5,
        "default_radius_km": settings.default_radius_km,
        "cooldown_minutes": settings.cooldown_minutes,
        "cycle_stats": get_cycle_stats(),
        "shared_polling": worker_metrics,
        "storage_runtime": storage_runtime.snapshot(),
        "prediction_lab_sentinel_regions": len(EUROPE_SENTINELS),
    }


_shared_stats = SharedAnswer(_stats, 2.0)


@app.api_route("/stats", methods=["GET", "HEAD"])
async def stats() -> dict[str, Any]:
    return await _shared_stats()


@app.post("/webhook")
async def telegram_webhook(request: Request) -> Response:
    if not telegram_app:
        return Response(content="Bot not initialized", status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
    secret = webhook_secret()
    supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not secret or not hmac.compare_digest(supplied, secret):
        return Response(content="Unauthorized", status_code=401)
    try:
        data = await request.json()
        if not isinstance(data, dict) or type(data.get("update_id")) is not int:
            return Response(content="Invalid update", status_code=400)
        update_id = data["update_id"]
        now = time.monotonic()
        while _recent_updates and (now - next(iter(_recent_updates.values())) > 3600 or len(_recent_updates) > 4096):
            _recent_updates.popitem(last=False)
        if update_id in _recent_updates:
            return Response(status_code=200)
        update = Update.de_json(data, telegram_app.bot)
        telegram_app.update_queue.put_nowait(update)
        _recent_updates[update_id] = now
        return Response(status_code=200)
    except asyncio.QueueFull:
        logger.warning("telegram_update_queue_full")
        return Response(content="Busy", status_code=503)
    except (ValueError, TypeError, KeyError):
        return Response(content="Invalid update", status_code=400)
    except Exception:
        logger.exception("telegram_webhook_failed")
        return Response(content="Internal Error", status_code=500)


@app.get("/ready")
async def readiness() -> Response:
    health = await health_check()
    return JSONResponse(health, status_code=200 if health["application_ready"] else 503)


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", str(settings.port)))
    host = os.getenv("HOST", settings.host)
    uvicorn.run("app.main:app", host=host, port=port, reload=False, timeout_graceful_shutdown=10)
