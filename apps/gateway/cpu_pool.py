"""Bound CPU work and keep slots occupied until cancelled work actually ends."""
import asyncio
from concurrent.futures import ThreadPoolExecutor


class BoundedCpuPool:
    def __init__(self, workers=2):
        self.executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="tomato-cpu")
        self.slots = asyncio.Semaphore(workers)
        self.pending = set()

    async def run(self, function, *args, timeout=5):
        async with asyncio.timeout(timeout):
            await self.slots.acquire()
            try:
                future = asyncio.get_running_loop().run_in_executor(self.executor, function, *args)
            except BaseException:
                self.slots.release()
                raise
            self.pending.add(future)
            def finished(result):
                self.pending.discard(result)
                self.slots.release()
                # An abandoned worker may fail after its caller was cancelled.
                if not result.cancelled():
                    result.exception()
            future.add_done_callback(finished)
            return await asyncio.shield(future)

    def close(self):
        self.executor.shutdown(wait=False, cancel_futures=True)

    async def aclose(self):
        self.close()
        if self.pending:
            await asyncio.wait(self.pending.copy(), timeout=5)
