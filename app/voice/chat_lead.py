"""Let the first speech job get a head start without blocking model generation."""
import asyncio
from contextlib import aclosing, suppress
import json


VOICE_LEAD_SECONDS = 10
_WAKE = object()
_DONE = object()


class ChatLead:
    def __init__(self, enabled):
        self.loop = asyncio.get_running_loop()
        self.released = not enabled
        self.queue = asyncio.Queue()
        self.timer = None
        self.scheduled = False

    def _start_timer(self):
        if self.timer is None and not self.released:
            self.timer = self.loop.call_later(VOICE_LEAD_SECONDS, self.release)

    def start(self, future):
        if self.released or self.scheduled:
            return
        self.scheduled = True
        self._start_timer()
        if future is not None:
            future.add_done_callback(lambda _: self.audio_ready())

    def audio_ready(self):
        with suppress(RuntimeError):
            self.loop.call_soon_threadsafe(self.release)

    def release(self):
        if not self.released:
            self.released = True
            if self.timer is not None:
                self.timer.cancel()
            self.queue.put_nowait(_WAKE)

    async def stream(self, source):
        async def produce():
            try:
                async with aclosing(source):
                    async for chunk in source:
                        self.queue.put_nowait(chunk)
            finally:
                if not self.scheduled:
                    self.release()
                self.queue.put_nowait(_DONE)

        task = asyncio.create_task(produce())
        waiting = []
        finished = False
        try:
            while not finished or waiting:
                if self.released and waiting:
                    for chunk in waiting:
                        yield chunk
                    waiting.clear()
                if finished and not waiting:
                    break
                item = await self.queue.get()
                if item is _DONE:
                    finished = True
                elif item is not _WAKE:
                    try:
                        kind = json.loads(item.removeprefix("data: ").strip()).get("type")
                    except (ValueError, AttributeError):
                        kind = None
                    if kind in {"token", "done"} and not self.released:
                        self._start_timer()
                        waiting.append(item)
                    else:
                        yield item
            await task
        finally:
            if self.timer is not None:
                self.timer.cancel()
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
