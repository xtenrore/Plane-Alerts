"""Zero-disk streaming multi-part `.tar.aa/.tar.ab` HTTP reader for adsb.lol globe_history.

Streams split GitHub Release tar assets directly through memory into Python's streaming
`tarfile.open(mode='r|')` + in-memory `gzip.decompress`, NEVER writing raw `.tar` files
to disk. Supports HTTP `Range` resume on transient socket drops and optional cancellation.
"""
from __future__ import annotations

import gzip
import io
import json
import logging
import tarfile
import threading
import time
from typing import Any, Callable, Iterator, Sequence
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .models import ReleaseAsset

logger = logging.getLogger(__name__)

_GZIP_MAGIC = b"\x1f\x8b"


class MultiPartHttpStream(io.RawIOBase):
    """Sequential, zero-disk stream concatenating ordered HTTP assets (`.tar.aa`, `.tar.ab`, ...)."""

    def __init__(
        self,
        assets: Sequence[ReleaseAsset],
        *,
        timeout_s: float = 30.0,
        chunk_bytes: int = 256 * 1024,
        max_retries_per_asset: int = 6,
        stop_event: threading.Event | None = None,
        github_token: str = "",
        on_progress: Callable[[int, int], None] | None = None,
    ) -> None:
        super().__init__()
        self._assets = list(assets)
        self._timeout_s = float(timeout_s)
        self._chunk_bytes = max(32 * 1024, int(chunk_bytes))
        self._max_retries = max(1, int(max_retries_per_asset))
        self._stop_event = stop_event
        self._github_token = github_token.strip()
        self._on_progress = on_progress

        self._asset_idx = 0
        self._asset_offset = 0
        self._resp: Any = None
        self._total_bytes = sum(a.size_bytes for a in self._assets)
        self._bytes_read = 0
        self._last_progress_ts = 0.0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    @property
    def bytes_read(self) -> int:
        return self._bytes_read

    @property
    def total_bytes(self) -> int:
        return self._total_bytes

    def _close_resp(self) -> None:
        if self._resp is not None:
            try:
                self._resp.close()
            except Exception:
                pass
            self._resp = None

    def _open_current_asset(self) -> bool:
        self._close_resp()
        if self._asset_idx >= len(self._assets):
            return False
        asset = self._assets[self._asset_idx]
        headers = {
            "User-Agent": "PlaneAlerts-RouteOracle/6.8 (+https://github.com/xtenrore/Plane-Alerts)",
            "Accept": "application/octet-stream",
        }
        if self._github_token and "api.github.com" in asset.url:
            headers["Authorization"] = f"Bearer {self._github_token}"
        if self._asset_offset > 0:
            headers["Range"] = f"bytes={self._asset_offset}-"
        req = Request(asset.url, headers=headers, method="GET")
        self._resp = urlopen(req, timeout=self._timeout_s)
        # If server ignored Range and sent 200 when we expected offset > 0, discard prefix cleanly
        status = int(getattr(self._resp, "status", 200))
        if self._asset_offset > 0 and status == 200:
            remaining = self._asset_offset
            while remaining > 0:
                skip = self._resp.read(min(remaining, self._chunk_bytes))
                if not skip:
                    break
                remaining -= len(skip)
        return True

    def read(self, size: int = -1) -> bytes:
        if self.closed:
            return b""
        if self._stop_event is not None and self._stop_event.is_set():
            raise InterruptedError("Streaming ingestion cancelled")

        want = self._chunk_bytes if (size is None or size < 0) else max(1, int(size))
        out = bytearray()

        while len(out) < want and self._asset_idx < len(self._assets):
            if self._stop_event is not None and self._stop_event.is_set():
                raise InterruptedError("Streaming ingestion cancelled")

            retries = 0
            while True:
                try:
                    if self._resp is None:
                        if not self._open_current_asset():
                            break
                    chunk = self._resp.read(want - len(out))
                    if not chunk:
                        # Completed current asset; verify byte count if known
                        cur_asset = self._assets[self._asset_idx]
                        if cur_asset.size_bytes > 0 and self._asset_offset < cur_asset.size_bytes:
                            raise IOError(
                                f"Premature EOF on {cur_asset.name}: got {self._asset_offset}/{cur_asset.size_bytes}"
                            )
                        self._close_resp()
                        self._asset_idx += 1
                        self._asset_offset = 0
                        break
                    out.extend(chunk)
                    self._asset_offset += len(chunk)
                    self._bytes_read += len(chunk)
                    now = time.monotonic()
                    if self._on_progress and (now - self._last_progress_ts) >= 2.0:
                        self._last_progress_ts = now
                        try:
                            self._on_progress(self._bytes_read, self._total_bytes)
                        except Exception:
                            pass
                    break
                except (HTTPError, URLError, TimeoutError, IOError, OSError) as exc:
                    self._close_resp()
                    retries += 1
                    if retries > self._max_retries:
                        raise
                    backoff = min(15.0, 1.5 * retries)
                    logger.warning(
                        "stream_retry asset=%s offset=%d retry=%d/%d backoff=%.1fs err=%s",
                        self._assets[self._asset_idx].name,
                        self._asset_offset,
                        retries,
                        self._max_retries,
                        backoff,
                        exc,
                    )
                    time.sleep(backoff)

        return bytes(out)

    def readinto(self, b: bytearray | memoryview) -> int:  # type: ignore[override]
        data = self.read(len(b))
        n = len(data)
        b[:n] = data
        return n

    def close(self) -> None:
        self._close_resp()
        super().close()


def iter_trace_jsons_from_stream(
    stream: io.RawIOBase | io.BufferedIOBase,
    *,
    stop_event: threading.Event | None = None,
    max_traces: int | None = None,
) -> Iterator[tuple[str, dict[str, Any]]]:
    """Stream a readsb tar archive and yield `(member_name, parsed_trace_json)` for `traces/`."""
    yielded = 0
    buffered = io.BufferedReader(stream, buffer_size=256 * 1024) if isinstance(stream, io.RawIOBase) else stream
    with tarfile.open(fileobj=buffered, mode="r|", bufsize=256 * 1024) as tf:
        for member in tf:
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("Streaming ingestion cancelled")
            if not member.isfile():
                continue
            name = member.name.lstrip("./")
            if not name.startswith("traces/") or not name.endswith(".json"):
                continue
            fobj = tf.extractfile(member)
            if fobj is None:
                continue
            raw = fobj.read()
            if not raw:
                continue
            try:
                if raw[:2] == _GZIP_MAGIC:
                    raw = gzip.decompress(raw)
                payload = json.loads(raw.decode("utf-8", errors="replace"))
            except Exception:
                continue
            if not isinstance(payload, dict):
                continue
            yield (name, payload)
            yielded += 1
            if max_traces is not None and yielded >= max_traces:
                break


def stream_release_traces(
    assets: Sequence[ReleaseAsset],
    *,
    stop_event: threading.Event | None = None,
    github_token: str = "",
    on_progress: Callable[[int, int], None] | None = None,
    max_traces: int | None = None,
) -> Iterator[tuple[str, dict[str, Any]]]:
    """Convenience wrapper streaming trace JSONs directly from GitHub Release tar assets."""
    stream = MultiPartHttpStream(
        assets,
        stop_event=stop_event,
        github_token=github_token,
        on_progress=on_progress,
    )
    try:
        yield from iter_trace_jsons_from_stream(
            stream,
            stop_event=stop_event,
            max_traces=max_traces,
        )
    finally:
        stream.close()
