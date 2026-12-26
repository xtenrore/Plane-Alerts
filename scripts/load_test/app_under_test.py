"""The unmodified app, with every outgoing request sent to the fake server and every alert round timed."""
from __future__ import annotations

import asyncio
from collections import Counter
import json
import os
import sys
import threading
import time

import httpx

SIM = httpx.URL(os.environ["LOAD_TEST_SIM_URL"])


def _redirect(request: httpx.Request) -> None:
    if request.url.host != SIM.host:
        request.headers["x-sim-host"] = request.url.host
        request.url = request.url.copy_with(scheme=SIM.scheme, host=SIM.host, port=SIM.port)


_async, _sync = httpx.AsyncHTTPTransport.handle_async_request, httpx.HTTPTransport.handle_request


async def _handle_async(self, request):
    _redirect(request)
    response = await _async(self, request)
    if response.headers.get("x-sim-drop"):
        await response.aclose()
        raise httpx.ConnectError("network is unreachable (load test)", request=request)
    return response


def _handle(self, request):
    _redirect(request)
    return _sync(self, request)


httpx.AsyncHTTPTransport.handle_async_request = _handle_async
httpx.HTTPTransport.handle_request = _handle

from app.community_main_v55 import app  # noqa: E402
import app.main as main  # noqa: E402
from app.v7 import outside  # noqa: E402

outside.is_outside = lambda _address: True  # the pretend push service runs on this machine, which real ones never do

_cycle, _log = main.run_monitor_cycle, open(os.environ["LOAD_TEST_CYCLES"], "a", buffering=1)


async def _timed_cycle():
    started, clock = time.time(), time.perf_counter()
    try:
        return await _cycle()
    finally:
        _log.write(json.dumps([round(started, 3), round(time.perf_counter() - clock, 4)]) + "\n")


main.run_monitor_cycle = _timed_cycle

# A single event loop runs both the alerts and the website. While something blocks it, nothing else
# happens at all, so every freeze over 0.2 s is written down with the code that caused it.
_beat = [0.0]
_freezes = open(os.environ["LOAD_TEST_CYCLES"].replace("cycles", "freezes"), "a", buffering=1)


async def _heart() -> None:
    while True:
        _beat[0] = time.monotonic()
        await asyncio.sleep(0.02)


def _watch(loop_thread: int) -> None:
    while True:
        time.sleep(0.05)
        started = _beat[0]
        if not started or time.monotonic() - started < 0.2:
            continue
        where: Counter = Counter()
        while _beat[0] == started and time.monotonic() - started < 120:
            frame, names = sys._current_frames().get(loop_thread), []
            while frame:
                name = frame.f_code.co_filename
                if "/app/" in name:
                    names.append(f"{name.rsplit('/app/', 1)[1]}:{frame.f_lineno}:{frame.f_code.co_name}")
                frame = frame.f_back
            where[" < ".join(names[:3]) or "outside app"] += 1
            time.sleep(0.02)
        _freezes.write(json.dumps([round(time.time(), 2), round(time.monotonic() - started, 3), where.most_common(1)[0][0] if where else ""]) + "\n")


def _trace_memory() -> None:
    """LOAD_TEST_TRACE_MEMORY=<minutes between looks>: memory in use, memory held back by the allocator, and (with
    LOAD_TEST_TRACE_CODE=1, which makes the app several times slower) the code that keeps more and more of it."""
    import ctypes, gc, re, tempfile, tracemalloc
    libc, code, first = ctypes.CDLL("libc.so.6"), os.environ.get("LOAD_TEST_TRACE_CODE"), None
    libc.fopen.restype, libc.fclose.argtypes, libc.malloc_info.argtypes = ctypes.c_void_p, [ctypes.c_void_p], [ctypes.c_int, ctypes.c_void_p]
    out = open(os.environ["LOAD_TEST_CYCLES"].replace("cycles.jsonl", "memory.txt"), "a", buffering=1)
    if code:
        tracemalloc.start(6)
    while True:
        time.sleep(float(os.environ["LOAD_TEST_TRACE_MEMORY"]) * 60)
        with tempfile.NamedTemporaryFile() as sheet:
            stream = libc.fopen(sheet.name.encode(), b"w")
            libc.malloc_info(0, stream)
            libc.fclose(stream)
            text = open(sheet.name).read()
        total = text[text.rindex("</heap>"):]
        size = lambda kind: sum(int(n) for n in re.findall(kind, total)) / 1e6
        held, spare, mapped = size(r'system type="current" size="(\d+)"'), size(r'total type="(?:fast|rest)" count="\d+" size="(\d+)"'), size(r'total type="mmap" count="\d+" size="(\d+)"')
        anon = int(re.search(r"RssAnon:\s+(\d+)", open("/proc/self/status").read())[1]) / 1e3
        out.write(f"{time.strftime('%H:%M:%S')} process {anon:.0f} MB; C allocator: {held:.0f} held in {text.count('<heap nr')} arenas, {spare:.0f} of it unused, {mapped:.0f} mapped; "
                  f"python blocks {sys.getallocatedblocks()}\n")
        if code:
            gc.collect()
            now = tracemalloc.take_snapshot()
            for entry in (now.compare_to(first, "traceback")[:12] if first else []):
                out.write(f"{entry.size_diff / 1e6:+.1f} MB {entry.count_diff:+d} objects\n" + "\n".join(entry.traceback.format()[-8:]) + "\n")
            first = first or now


if os.environ.get("LOAD_TEST_TRACE_MEMORY"):
    threading.Thread(target=_trace_memory, daemon=True).start()

_inner = app.router.lifespan_context


from contextlib import asynccontextmanager  # noqa: E402


@asynccontextmanager
async def _lifespan(instance):
    heart = asyncio.create_task(_heart())
    threading.Thread(target=_watch, args=(threading.get_ident(),), daemon=True).start()
    try:
        async with _inner(instance) as state:
            yield state
    finally:
        heart.cancel()


app.router.lifespan_context = _lifespan
