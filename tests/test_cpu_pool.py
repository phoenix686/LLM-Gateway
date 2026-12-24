import asyncio
import threading

import pytest

from packages.common.cpu_pool import BoundedCpuPool


@pytest.mark.asyncio
async def test_cancelled_work_keeps_its_slot_until_worker_finishes():
    pool = BoundedCpuPool(1)
    started = threading.Event()
    release = threading.Event()
    def work():
        started.set()
        release.wait(5)
        return "done"
    try:
        task = asyncio.create_task(pool.run(work))
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(TimeoutError):
            await pool.run(lambda: "must wait", timeout=0.05)
        release.set()
        assert await pool.run(lambda: "available", timeout=2) == "available"
    finally:
        release.set()
        pool.close()
