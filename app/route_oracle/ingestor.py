"""Shared streaming daily & priority-backfill ingestor (homelab global & community regional).

Zero raw `.tar` files are ever saved to disk:
  adsb.lol docs -> globe_history redirect -> yearly GitHub Release assets (.tar.aa/.tar.ab)
  -> MultiPartHttpStream -> tarfile(mode='r|') -> gzip.decompress -> leg_segmenter
  -> RouteIndexStore (atomic YYYY-MM-DD.sqlite3 + FIFO disk cap)
"""
from __future__ import annotations

from datetime import date, datetime, timezone
import logging
import threading
import time
from typing import Any, Callable

from .discovery import AdsbLolArchiveDiscovery
from .index_store import RouteIndexStore
from .leg_segmenter import segment_readsb_trace
from .models import DiscoveredRelease, FlightLeg
from .regions import Regions
from .stream_reader import stream_release_traces

logger = logging.getLogger(__name__)


class StreamingArchiveIngestor:
    """Background worker streaming adsb.lol daily releases directly into `RouteIndexStore`."""

    def __init__(
        self,
        store: RouteIndexStore,
        discovery: AdsbLolArchiveDiscovery | None = None,
        *,
        github_token: str = "",
        regions: Callable[[], Regions] | None = None,
        may_run: Callable[[], bool] | None = None,
        poll_interval_s: float = 1800.0,
        max_days_per_cycle: int = 3,
        max_backfill_days: int | None = None,
    ) -> None:
        """``regions`` is asked before each day is downloaded; without it the whole world is kept."""
        self.store = store
        self.discovery = discovery or AdsbLolArchiveDiscovery(github_token=github_token)
        self._github_token = github_token or getattr(self.discovery, "_token", "")
        self._regions = regions
        self._may_run = may_run

        self.poll_interval_s = max(60.0, float(poll_interval_s))
        self.max_days_per_cycle = max(1, int(max_days_per_cycle))
        self.max_backfill_days = max_backfill_days

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._state_lock = threading.Lock()
        self._current_job: dict[str, Any] | None = None
        self._last_error: str = ""
        self._last_completed_at: float = 0.0

    def current_status(self) -> dict[str, Any]:
        with self._state_lock:
            return {
                "running": bool(self._thread is not None and self._thread.is_alive()),
                "mode": "regional_fallback" if self._regions is not None else "global_homelab",
                "regions": len(self._regions().all) if self._regions is not None else None,
                "current_job": dict(self._current_job) if self._current_job else None,
                "last_completed_at": self._last_completed_at or None,
                "last_error": self._last_error or None,
            }

    def ingest_date(
        self,
        target_date: date,
        *,
        max_traces: int | None = None,
        progress_cb: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any] | None:
        """Stream and index one UTC date directly from GitHub Releases (zero raw tar on disk)."""
        if self._stop_event.is_set():
            return None

        repos = self.discovery.discover_repositories()
        if self.discovery.active_repo:
            self.store.set_meta("active_repo", self.discovery.active_repo)
        if repos:
            self.store.set_meta("known_year_repos", ",".join(f"{y}:{r}" for y, r in sorted(repos.items())))

        release = self.discovery.resolve_release_for_date(target_date)
        if release is None:
            logger.info("route_oracle_release_not_yet_published date=%s", target_date.isoformat())
            return None

        return self.ingest_release(release, max_traces=max_traces, progress_cb=progress_cb)

    def ingest_release(
        self,
        release: DiscoveredRelease,
        *,
        max_traces: int | None = None,
        progress_cb: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Stream a resolved DiscoveredRelease through memory and write its SQLite partition."""
        started = time.monotonic()
        regions = self._regions() if self._regions is not None else None  # the same ones for the whole day
        self.store.mark_day_in_progress(release)
        trace_counter = {"traces": 0, "legs": 0, "bytes": 0}

        def _on_progress(bytes_read: int, total_bytes: int) -> None:
            trace_counter["bytes"] = bytes_read
            pct = round((bytes_read / max(1, total_bytes)) * 100.0, 1)
            snap = {
                "utc_date": release.utc_date,
                "repo": release.repo_full_name,
                "tag": release.tag_name,
                "bytes_streamed": bytes_read,
                "total_bytes": total_bytes,
                "progress_pct": pct,
                "traces_processed": trace_counter["traces"],
                "legs_extracted": trace_counter["legs"],
                "elapsed_s": round(time.monotonic() - started, 1),
            }
            with self._state_lock:
                self._current_job = snap
            if progress_cb:
                progress_cb(snap)

        _on_progress(0, release.total_size_bytes)

        def _leg_generator():
            for _member_name, payload in stream_release_traces(
                release.assets,
                stop_event=self._stop_event,
                github_token=self._github_token,
                on_progress=_on_progress,
                max_traces=max_traces,
            ):
                trace_counter["traces"] += 1
                legs: list[FlightLeg] = segment_readsb_trace(
                    payload,
                    utc_date=release.utc_date,
                    regions=regions,
                )
                for leg in legs:
                    trace_counter["legs"] += 1
                    yield leg

        try:
            result = self.store.write_day_partition(
                release.utc_date,
                _leg_generator(),
                release=release,
                trace_count=trace_counter["traces"],
                regions=regions,
            )
            result["elapsed_s"] = round(time.monotonic() - started, 2)
            result["repo"] = release.repo_full_name
            result["tag"] = release.tag_name
            with self._state_lock:
                self._current_job = None
                self._last_completed_at = time.time()
                self._last_error = ""
            logger.info(
                "route_oracle_day_ingested date=%s repo=%s legs=%d traces=%d db_mb=%.1f elapsed=%.1fs",
                release.utc_date,
                release.repo_full_name,
                result["leg_count"],
                trace_counter["traces"],
                result["db_size_bytes"] / (1024 * 1024),
                result["elapsed_s"],
            )
            return result
        except InterruptedError:
            self.store.mark_day_failed(release.utc_date, "cancelled_on_shutdown")
            with self._state_lock:
                self._current_job = None
            raise
        except Exception as exc:
            self.store.mark_day_failed(release.utc_date, str(exc))
            with self._state_lock:
                self._current_job = None
                self._last_error = f"{release.utc_date}: {exc}"
            logger.exception("route_oracle_day_ingest_failed date=%s", release.utc_date)
            raise

    def _run_loop(self) -> None:
        logger.info(
            "route_oracle_ingestor_started mode=%s cap_gb=%.2f rolling_days=%d",
            "regional_fallback" if self._regions is not None else "global_homelab",
            self.store.max_bytes / (1024**3),
            self.store.rolling_days,
        )
        while not self._stop_event.is_set():
            try:
                if self._may_run is not None and not self._may_run():
                    self._stop_event.wait(60.0)
                    continue
                now_utc = datetime.now(timezone.utc)
                self.store.enforce_retention_and_cap(reference_utc=now_utc)
                queue = self.store.priority_backfill_queue(
                    reference_utc=now_utc,
                    max_days=self.max_backfill_days,
                    regions=self._regions() if self._regions is not None else None,
                )
                if not queue:
                    self._convert_old_days()
                    self._stop_event.wait(self.poll_interval_s)
                    continue

                processed = 0
                for target_day in queue:
                    if self._stop_event.is_set():
                        break
                    # Check if we are already approaching the FIFO cap on older backfill days (>7d)
                    age = (now_utc.date() - target_day).days
                    if age > 7 and self.store.total_disk_bytes() >= int(self.store.max_bytes * 0.95):
                        logger.info(
                            "route_oracle_backfill_paused_at_cap age_days=%d disk_gb=%.2f cap_gb=%.2f",
                            age,
                            self.store.total_disk_bytes() / (1024**3),
                            self.store.max_bytes / (1024**3),
                        )
                        break
                    try:
                        res = self.ingest_date(target_day)
                        if res is not None:
                            processed += 1
                    except InterruptedError:
                        break
                    except Exception:
                        # Continue to next day after brief pause
                        self._stop_event.wait(10.0)
                    if processed >= self.max_days_per_cycle:
                        # Re-evaluate queue so any newly published yesterday release jumps to Priority 1!
                        break

                # Short breath between backfill batches; long wait only when caught up
                wait_s = 15.0 if processed > 0 else self.poll_interval_s
                self._stop_event.wait(wait_s)
            except Exception as exc:
                with self._state_lock:
                    self._last_error = str(exc)
                logger.exception("route_oracle_ingestor_loop_error")
                self._stop_event.wait(60.0)

    def _convert_old_days(self) -> None:
        while not self._stop_event.is_set() and (day := self.store.convert_old_day()) is not None:
            logger.info("route_oracle_day_converted date=%s", day)
            self._stop_event.wait(2.0)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="route-oracle-ingestor",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout_s: float = 10.0) -> None:
        """Ask the thread to end. With ``timeout_s=0`` nobody waits for it, which is a must on the event loop."""
        self._stop_event.set()
        if timeout_s > 0.0 and self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout_s)
