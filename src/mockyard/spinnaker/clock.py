"""Emulated time: every delay the emulator imitates goes through one clock.

* :class:`RealClock` (default): emulated seconds are real seconds times ``Timing.scale``.
* :class:`VirtualClock` (tests): emulated time stands still while anything runs and jumps to
  the next pending wake-up when the emulator is idle. Outcomes then depend on the order of
  emulated events only, not on how fast the machine is: a 31 s pipeline finishes as fast as
  its real I/O allows, and two branches waiting 10 s and 10.4 s always wake in that order.

"Idle" means: no real I/O in flight (:meth:`io` marks HTTP calls, kubectl, artifact fetches,
Echo deliveries), nothing ready to run in the event loop, and no :meth:`hold` by a test.
Real I/O freezes emulated time for up to ``Timing.io_timeout`` real seconds; a call still
pending after that counts as blocked and times out in emulated time (:meth:`call`).
"""

from __future__ import annotations

import asyncio
import contextlib
import heapq
import itertools
import time
from collections.abc import Awaitable, Iterator
from typing import Any, TypeVar

T = TypeVar("T")


class Clock:
    def now(self) -> float:
        """Emulated seconds (monotonic)."""
        raise NotImplementedError

    async def sleep(self, seconds: float) -> None:
        raise NotImplementedError

    @contextlib.contextmanager
    def io(self) -> Iterator[None]:
        """Marks real I/O in flight (only the virtual clock cares)."""
        yield

    def wake_at(self, when: float) -> None:
        """Make sure emulated time reaches ``when`` (e.g. a visibility delay nobody sleeps
        on). The real clock gets there by itself."""

    async def call(self, aw: Awaitable[T], timeout: float, real_timeout: float) -> T:
        """Await real I/O with a timeout of ``timeout`` emulated seconds (raises
        :class:`TimeoutError`)."""
        raise NotImplementedError


class RealClock(Clock):
    def __init__(self, timing: Any) -> None:
        self.timing = timing

    def now(self) -> float:
        scale = self.timing.scale or 1.0
        return time.monotonic() / scale

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds * self.timing.scale))

    async def call(self, aw: Awaitable[T], timeout: float, real_timeout: float) -> T:
        return await asyncio.wait_for(aw, timeout=real_timeout)


class VirtualClock(Clock):
    """Discrete-event time for tests. Call :meth:`start` inside the emulator's loop (the
    emulator does it on start-up when its timing carries a virtual clock)."""

    def __init__(self, *, settle: float = 0.002) -> None:
        self._now = 0.0
        self._heap: list[tuple[float, int, asyncio.Future[None] | None]] = []
        self._seq = itertools.count()
        self._busy = 0
        self._holds = 0
        self.limit: float | None = None
        """Emulated time never passes this (tests: keep a stage running until they act)."""
        self._target: float | None = None
        """Where :meth:`advance` is going, even when nothing is left to do on the way."""
        self._arrived = asyncio.Event()
        self.settle = settle
        self._loop: asyncio.AbstractEventLoop | None = None
        self._driver: asyncio.Task[None] | None = None

    def now(self) -> float:
        return self._now

    def start(self) -> None:
        loop = asyncio.get_running_loop()
        if self._driver is not None and not self._driver.done() and self._loop is loop:
            return
        self._loop = loop
        self._driver = loop.create_task(self._drive(), name="virtual-clock")

    def stop(self) -> None:
        if self._driver is not None:
            self._driver.cancel()
            self._driver = None

    async def sleep(self, seconds: float) -> None:
        if self._loop is None:
            self.start()
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        heapq.heappush(self._heap, (self._now + max(0.0, seconds), next(self._seq), fut))
        await fut

    def wake_at(self, when: float) -> None:
        heapq.heappush(self._heap, (when, next(self._seq), None))

    @contextlib.contextmanager
    def io(self) -> Iterator[None]:
        self._busy += 1
        try:
            yield
        finally:
            self._busy -= 1

    async def call(self, aw: Awaitable[T], timeout: float, real_timeout: float) -> T:
        """Real I/O first freezes emulated time for up to ``real_timeout`` real seconds (a
        normal call answers well within it, so real latency never reorders emulated events).
        A call still pending after that is a *blocked* call: emulated time runs again (other
        branches progress, as they do in Orca) and the call times out after ``timeout``
        emulated seconds unless it answers first."""
        task = asyncio.ensure_future(aw)
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
        try:
            with self.io():
                done, _ = await asyncio.wait({task}, timeout=real_timeout)
            if done:
                return task.result()
            timer = asyncio.ensure_future(self.sleep(timeout))
            try:
                done, _ = await asyncio.wait({task, timer},
                                             return_when=asyncio.FIRST_COMPLETED)
            finally:
                timer.cancel()
        except asyncio.CancelledError:
            task.cancel()
            raise
        if task in done:
            return task.result()
        task.cancel()
        with contextlib.suppress(BaseException):
            await task
        raise TimeoutError(f"no answer within {timeout:g} emulated seconds")

    async def advance(self, seconds: float) -> None:
        """Run emulated time ``seconds`` further, answer once it got there, and hold it there
        (``limit``) until the next call or ``limit = None``."""
        self.limit = self._target = self._now + max(0.0, seconds)
        self._arrived = arrived = asyncio.Event()
        await arrived.wait()

    @contextlib.contextmanager
    def hold(self) -> Iterator[None]:
        """Freeze emulated time while the block runs (a test acting at a precise moment)."""
        self._holds += 1
        try:
            yield
        finally:
            self._holds -= 1

    def _idle(self) -> bool:
        loop = self._loop
        ready = len(getattr(loop, "_ready", ()))  # private, but the only idleness signal
        return self._busy == 0 and self._holds == 0 and ready == 0

    async def _drive(self) -> None:
        while True:
            await asyncio.sleep(self.settle)
            if self._target is not None and (self._now >= self._target
                                             or self.limit != self._target):
                self._target = None
                self._arrived.set()
            # drop sleepers that were canceled
            while self._heap and self._heap[0][2] is not None and self._heap[0][2].done():
                heapq.heappop(self._heap)
            if not self._idle():
                continue
            if not self._heap or (self.limit is not None and self._heap[0][0] > self.limit):
                target = self.limit
                if target is not None and self._target == target and self._now < target:
                    await asyncio.sleep(self.settle)
                    if self._idle() and self.limit == target and not (
                            self._heap and self._heap[0][0] <= target):
                        self._now = target
                continue
            when = self._heap[0][0]
            # Twice idle in a row: tasks that just woke have had their chance to run.
            await asyncio.sleep(self.settle)
            if not self._idle() or not self._heap or self._heap[0][0] != when:
                continue
            _, _, fut = heapq.heappop(self._heap)
            self._now = max(self._now, when)
            if fut is not None and not fut.done():
                fut.set_result(None)
