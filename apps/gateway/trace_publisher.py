"""Bounded, best-effort trace publication, separate from accounting."""
import asyncio
import json


class TracePublisher:
    def __init__(self, redis, stream, capacity=2048, stream_capacity=100_000):
        if not 1 <= capacity <= 100_000 or not 1 <= stream_capacity <= 10_000_000:
            raise ValueError('Invalid trace buffer capacity')
        self.redis = redis
        self.stream = stream
        self.queue = asyncio.Queue(maxsize=capacity)
        self.stream_capacity = stream_capacity
        self.dropped = 0
        self.unreported_drops = 0
        self.task = None

    def _drop(self, count=1):
        self.dropped += count
        self.unreported_drops += count

    def submit(self, event):
        try:
            self.queue.put_nowait(event)
        except asyncio.QueueFull:
            self._drop()

    def start(self):
        self.task = asyncio.create_task(self._run())

    async def _flush_drops(self):
        if self.unreported_drops:
            amount = self.unreported_drops
            try:
                async with asyncio.timeout(2):
                    await self.redis.incrby(self.stream + ':drops', amount)
                self.unreported_drops -= amount
            except Exception:
                pass

    async def _run(self):
        while True:
            await self._flush_drops()
            try:
                event = await asyncio.wait_for(self.queue.get(), timeout=1)
            except TimeoutError:
                continue
            try:
                async with asyncio.timeout(2):
                    inserted = await self.redis.eval('''if redis.call('XLEN',KEYS[1]) >= tonumber(ARGV[1])
                        then return 0 end
                        redis.call('XADD',KEYS[1],'*','event',ARGV[2]); return 1''', 1, self.stream,
                        self.stream_capacity, json.dumps(event, separators=(',', ':')))
                    if not inserted:
                        self._drop()
            except asyncio.CancelledError:
                self._drop()
                raise
            except Exception:
                self._drop()
            finally:
                self.queue.task_done()

    async def close(self):
        if self.task is None:
            return
        try:
            await asyncio.wait_for(self.queue.join(), timeout=2)
        except TimeoutError:
            self._drop(self.queue.qsize())
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        await self._flush_drops()
