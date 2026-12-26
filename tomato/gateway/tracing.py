"""Traces leave the request path here: put on an in-memory queue, then shipped to a Redis Stream.

`emit` never awaits and never raises. If Redis is slow or down the queue fills and traces are dropped
and counted. A lost trace is acceptable; a slower customer request is not.
"""
import asyncio
import logging

import orjson

from ..common.stores import rds

log = logging.getLogger("tomato.tracing")
STREAM = "traces"
MAXLEN = 200_000


class Tracer:
    def __init__(self, size: int = 20_000):
        self.queue: asyncio.Queue = asyncio.Queue(size)
        self.dropped = self.sent = 0
        self.task: asyncio.Task | None = None

    def start(self):
        self.task = asyncio.create_task(self._ship())

    def emit(self, trace: dict):
        try:
            self.queue.put_nowait(trace)
        except asyncio.QueueFull:
            self.dropped += 1

    async def _ship(self):
        while True:
            batch = [await self.queue.get()]
            while len(batch) < 200 and not self.queue.empty():
                batch.append(self.queue.get_nowait())
            for attempt in range(5):
                try:
                    async with rds().pipeline(transaction=False) as p:
                        for t in batch:
                            p.xadd(STREAM, {"t": orjson.dumps(t, default=str)}, maxlen=MAXLEN, approximate=True)
                        await p.execute()
                    self.sent += len(batch)
                    break
                except Exception as e:
                    log.warning("trace queue unavailable (%s), retrying", e)
                    await asyncio.sleep(0.2 * 2 ** attempt)
            else:
                self.dropped += len(batch)
            for _ in batch:
                self.queue.task_done()

    async def stop(self):
        try:
            await asyncio.wait_for(self.queue.join(), 5)
        except asyncio.TimeoutError:
            pass
        if self.task:
            self.task.cancel()


tracer = Tracer()
