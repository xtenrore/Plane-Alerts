"""Plane Alerts v6.7 Fail-Silent Instant Community Telemetry Client.

Design guarantees:
- Enabled by default (`TELEMETRY_ENABLED=true`); can be disabled anytime via
  the Terminal Settings CLI (`python -m app.settings_cli`) or `.env`.
- Zero PII: uses a persistent random anonymous `install_uuid` and strips any
  coordinates, Telegram IDs, IP addresses, usernames, or secret keys before
  leaving the host.
- Instant event-driven push (non-blocking background task, <2s timeout) for
  `trajectory_changed`, `trajectory_updated`, `trajectory_cancelled`,
  `unhelpful` (respecting the 3-strike / 3-day -> 30-day unhelpful mute while
  always keeping `trajectory_changed` active), and sanitized runtime errors.
- Periodic 15-minute aggregate summary heartbeat for normal alert volume and
  engine health.
- Fail-silent forever: if the collector is unreachable, offline, DNS-broken, or
  returns any non-2xx error, it NEVER raises an exception or spams logs. Instead
  it backs off exponentially (5m -> 15m -> 1h -> 6h -> 24h) and buffers up to
  500 events / 20 MiB in a bounded FIFO outbox that flushes automatically when
  connectivity returns.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import time
from typing import Any
import uuid

import httpx

from app.prediction_lab_files_v55 import root_path as prediction_lab_root
from app.version import VERSION

logger = logging.getLogger(__name__)

DEFAULT_TELEMETRY_ENDPOINT = "https://telemetry.xtenrore.com/v1/events"
BACKOFF_STEPS_S: tuple[float, ...] = (300.0, 900.0, 3600.0, 21600.0, 86400.0)
OUTBOX_MAX_EVENTS = 500
OUTBOX_MAX_BYTES = 20 * 1024 * 1024
HEARTBEAT_INTERVAL_S = 900.0

_FORBIDDEN_KEYS = frozenset({
    "ip", "client_ip", "remote_addr", "x-forwarded-for", "cf-connecting-ip",
    "user_lat", "user_lon", "observer_lat", "observer_lon", "latitude", "longitude",
    "lat", "lon", "telegram_user_id", "user_id", "chat_id", "username",
    "api_key", "token", "password", "secret", "authorization",
})


def _env_bool(name: str, default: bool = True) -> bool:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() not in {"0", "false", "no", "off"}


def telemetry_enabled() -> bool:
    return _env_bool("TELEMETRY_ENABLED", True)


def telemetry_endpoint() -> str:
    raw = str(os.getenv("TELEMETRY_ENDPOINT") or "").strip()
    return raw or DEFAULT_TELEMETRY_ENDPOINT


def _sanitize_payload(obj: Any) -> Any:
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).strip().lower()
            if kl in _FORBIDDEN_KEYS or "token" in kl or "secret" in kl or "password" in kl:
                continue
            out[str(k)] = _sanitize_payload(v)
        return out
    if isinstance(obj, list):
        return [_sanitize_payload(x) for x in obj[:50]]
    return obj


class CommunityTelemetryClient:
    """Fail-silent, bounded-outbox, backoff-aware telemetry sender."""

    def __init__(
        self,
        *,
        runtime_dir: Path | None = None,
        endpoint: str | None = None,
        enabled: bool | None = None,
        timeout_s: float = 2.0,
    ) -> None:
        self._runtime_dir = runtime_dir
        self._explicit_endpoint = endpoint
        self._explicit_enabled = enabled
        self._timeout_s = max(0.2, float(timeout_s))
        self._failure_count = 0
        self._backoff_until_mono = 0.0
        self._pending_tasks: set[asyncio.Task[Any]] = set()
        self._counters: dict[str, int] = {
            "normal_alerts": 0,
            "trajectory_changes": 0,
            "unhelpful_marks": 0,
            "runtime_errors": 0,
        }
        self._started_mono = time.monotonic()

    @property
    def is_enabled(self) -> bool:
        if self._explicit_enabled is not None:
            return self._explicit_enabled
        return telemetry_enabled()

    @property
    def endpoint(self) -> str:
        if self._explicit_endpoint is not None:
            return self._explicit_endpoint
        return telemetry_endpoint()

    def _dir(self) -> Path:
        base = self._runtime_dir if self._runtime_dir is not None else (prediction_lab_root() / "runtime")
        base.mkdir(parents=True, exist_ok=True)
        return base

    def install_uuid(self) -> str:
        id_path = self._dir() / "telemetry_install_id"
        try:
            if id_path.is_file():
                existing = id_path.read_text(encoding="utf-8").strip()
                if existing:
                    return existing[:64]
            new_id = uuid.uuid4().hex
            id_path.write_text(new_id + "\n", encoding="utf-8")
            return new_id
        except Exception:
            return "ephemeral-" + uuid.uuid4().hex[:16]

    def _outbox_path(self) -> Path:
        return self._dir() / "telemetry_outbox.ndjson"

    def _load_outbox(self) -> list[dict[str, Any]]:
        path = self._outbox_path()
        if not path.is_file():
            return []
        items: list[dict[str, Any]] = []
        try:
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        items.append(obj)
                except Exception:
                    continue
        except Exception:
            return []
        return items

    def _save_outbox(self, items: list[dict[str, Any]]) -> None:
        path = self._outbox_path()
        trimmed = items[-OUTBOX_MAX_EVENTS:]
        try:
            if not trimmed:
                if path.exists():
                    path.unlink(missing_ok=True)
                return
            lines = [json.dumps(x, separators=(",", ":"), ensure_ascii=False) for x in trimmed]
            text = "\n".join(lines) + "\n"
            while len(text.encode("utf-8")) > OUTBOX_MAX_BYTES and len(lines) > 1:
                lines.pop(0)
                text = "\n".join(lines) + "\n"
            tmp = path.with_suffix(".tmp")
            tmp.write_text(text, encoding="utf-8")
            tmp.replace(path)
        except Exception:
            pass

    def _enqueue_outbox(self, events: list[dict[str, Any]]) -> None:
        if not events:
            return
        cur = self._load_outbox()
        cur.extend(events)
        self._save_outbox(cur)

    def _record_failure(self, now_mono: float | None = None) -> float:
        now = time.monotonic() if now_mono is None else now_mono
        idx = min(self._failure_count, len(BACKOFF_STEPS_S) - 1)
        delay = BACKOFF_STEPS_S[idx]
        self._failure_count += 1
        self._backoff_until_mono = now + delay
        return delay

    def _record_success(self) -> None:
        self._failure_count = 0
        self._backoff_until_mono = 0.0

    def in_backoff(self, now_mono: float | None = None) -> bool:
        now = time.monotonic() if now_mono is None else now_mono
        return now < self._backoff_until_mono

    def bump_counter(self, key: str, delta: int = 1) -> None:
        if key in self._counters:
            self._counters[key] += int(delta)

    def build_event(
        self,
        *,
        kind: str,
        stable_reason_code: str = "",
        pre_change_mistake: dict[str, Any] | None = None,
        unhelpful_replay: dict[str, Any] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ev: dict[str, Any] = {
            "event_id": uuid.uuid4().hex[:16],
            "install_uuid": self.install_uuid(),
            "app_version": VERSION,
            "kind": str(kind or "other").strip().lower(),
            "stable_reason_code": str(stable_reason_code or "").strip(),
            "captured_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        if isinstance(pre_change_mistake, dict) and pre_change_mistake:
            ev["pre_change_mistake"] = _sanitize_payload(pre_change_mistake)
        if isinstance(unhelpful_replay, dict) and unhelpful_replay:
            ev["unhelpful_replay"] = _sanitize_payload(unhelpful_replay)
        if isinstance(extra, dict) and extra:
            ev.update(_sanitize_payload(extra))
        return _sanitize_payload(ev)

    async def send_events_now(
        self,
        events: list[dict[str, Any]],
        *,
        client: httpx.AsyncClient | None = None,
        now_mono: float | None = None,
    ) -> bool:
        """Attempt immediate non-throwing POST; buffer to FIFO outbox on failure/backoff."""
        if not self.is_enabled:
            return False
        clean_events = [_sanitize_payload(e) for e in events if isinstance(e, dict)]
        if not clean_events:
            return True

        now = time.monotonic() if now_mono is None else now_mono
        if self.in_backoff(now):
            self._enqueue_outbox(clean_events)
            return False

        queued = self._load_outbox()
        combined = queued + clean_events
        batch = combined[:50]
        remainder = combined[50:]

        body = {
            "install_uuid": self.install_uuid(),
            "app_version": VERSION,
            "events": batch,
        }
        try:
            if client is not None:
                resp = await client.post(self.endpoint, json=body, timeout=self._timeout_s)
            else:
                async with httpx.AsyncClient(timeout=self._timeout_s) as hc:
                    resp = await hc.post(self.endpoint, json=body)
            if 200 <= resp.status_code < 300:
                self._record_success()
                self._save_outbox(remainder)
                return True
            self._record_failure(now)
            self._save_outbox(combined)
            return False
        except Exception as exc:
            logger.debug("telemetry_send_skipped reason=%s", type(exc).__name__)
            self._record_failure(now)
            self._save_outbox(combined)
            return False

    def emit_background(
        self,
        *,
        kind: str,
        stable_reason_code: str = "",
        pre_change_mistake: dict[str, Any] | None = None,
        unhelpful_replay: dict[str, Any] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> bool:
        """Fire-and-forget instant push when inside an event loop; never blocks or throws."""
        if not self.is_enabled:
            return False
        ev = self.build_event(
            kind=kind,
            stable_reason_code=stable_reason_code,
            pre_change_mistake=pre_change_mistake,
            unhelpful_replay=unhelpful_replay,
            extra=extra,
        )
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._enqueue_outbox([ev])
            return False
        if len(self._pending_tasks) >= 32:
            self._enqueue_outbox([ev])
            return False
        task = loop.create_task(self.send_events_now([ev]))
        self._pending_tasks.add(task)
        task.add_done_callback(self._pending_tasks.discard)
        return True

    async def flush_heartbeat_once(self, *, client: httpx.AsyncClient | None = None) -> bool:
        if not self.is_enabled:
            return False
        snapshot = dict(self._counters)
        for k in self._counters:
            self._counters[k] = 0
        ev = self.build_event(
            kind="summary_heartbeat",
            stable_reason_code="PERIODIC_SUMMARY",
            extra={
                "uptime_s": int(time.monotonic() - self._started_mono),
                "counts": snapshot,
            },
        )
        return await self.send_events_now([ev], client=client)

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "enabled": self.is_enabled,
            "endpoint": self.endpoint,
            "install_uuid": self.install_uuid(),
            "in_backoff": self.in_backoff(),
            "failure_count": self._failure_count,
            "outbox_count": len(self._load_outbox()),
            "counters": dict(self._counters),
        }

    async def close(self) -> None:
        tasks = list(self._pending_tasks)
        for t in tasks:
            if not t.done():
                t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._pending_tasks.clear()


community_telemetry = CommunityTelemetryClient()


async def telemetry_heartbeat_loop(interval_s: float = HEARTBEAT_INTERVAL_S) -> None:
    """Periodic 15-minute aggregate heartbeat & outbox flush loop."""
    step = max(30.0, float(interval_s))
    while True:
        await asyncio.sleep(step)
        try:
            await community_telemetry.flush_heartbeat_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("telemetry_heartbeat_ignored", exc_info=True)
