"""Per-request accounting of time spent awaiting upstream HTTP operations."""
import contextvars
import time
import sys
from contextlib import asynccontextmanager, contextmanager

upstream_timing = contextvars.ContextVar('upstream_timing', default=None)


@contextmanager
def trace_stage(name):
    timing = upstream_timing.get()
    if timing is None:
        yield
        return
    started = time.monotonic()
    try:
        yield
    finally:
        if len(timing['spans']) < 24:
            timing['spans'].append({'stage': name,
                'start_offset_ms': max(0.0, (started-timing['started'])*1000),
                'duration_ms': max(0.0, (time.monotonic()-started)*1000)})


async def timed_http(awaitable):
    timing = upstream_timing.get()
    if timing is None:
        return await awaitable
    start = time.monotonic()
    try:
        return await awaitable
    finally:
        timing['http_wait_ms'] += (time.monotonic() - start) * 1000


@asynccontextmanager
async def timed_http_stream(manager):
    response = await timed_http(manager.__aenter__())
    try:
        yield response
    except BaseException:
        if not await manager.__aexit__(*sys.exc_info()):
            raise
    else:
        await manager.__aexit__(None, None, None)
