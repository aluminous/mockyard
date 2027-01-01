"""Host-side sync transport: follow a remote admin API and project into a local directory.

This is the "state as files" path when no mount is available. It resumes from the local
``.watermark``; if the remote journal is behind the local watermark (control was replaced and its
journal restarted at seq 1) the local projection is wiped and rebuilt from the remote journal.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator

import httpx

from mockyard_emulators.core.client import AsyncAdminClient
from mockyard_emulators.core.journal import Event
from mockyard_emulators.core.projector import Projector

log = logging.getLogger(__name__)


class JournalReset(RuntimeError):
    """The remote journal restarted below our watermark."""


async def follow_remote(
    client: AsyncAdminClient,
    after: int,
    *,
    wait: float = 10.0,
    limit: int = 1000,
    until_caught_up: bool = False,
    retry_delay: float = 0.5,
    max_retry_delay: float = 5.0,
) -> AsyncIterator[Event]:
    """Yield remote events with ``seq > after`` via long-poll; retry on transport errors.

    With ``until_caught_up`` it stops once it has yielded everything up to the remote
    ``last_seq`` seen on the first response (no long-poll waiting).
    """
    cursor = after
    target: int | None = None
    delay = retry_delay
    while True:
        try:
            page = await client.events(cursor, limit=limit, wait=0.0 if until_caught_up else wait)
        except httpx.HTTPError as exc:
            log.warning("sync: admin API unreachable (%s); retrying in %.1fs", exc, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, max_retry_delay)
            continue
        delay = retry_delay
        if page.last_seq < cursor:
            raise JournalReset(f"remote journal at seq {page.last_seq}, local at {cursor}")
        if target is None:
            target = page.last_seq
        for event in page.events:
            cursor = event.seq
            yield event
        if until_caught_up and (cursor >= target or not page.events):
            return


class StateSync:
    """Drive a local :class:`Projector` from a remote control's admin API."""

    def __init__(self, client: AsyncAdminClient, projector: Projector, *, wait: float = 10.0):
        self.client = client
        self.projector = projector
        self.wait = wait

    async def catch_up(self) -> int:
        """Project everything the remote has right now; returns the local watermark."""
        await self._run(until_caught_up=True)
        await self.projector.flush()
        return self.projector.watermark

    async def run(self) -> None:
        """Follow forever (cancel to stop; then call ``projector.aclose()``)."""
        await self._run(until_caught_up=False)

    async def _run(self, *, until_caught_up: bool) -> None:
        while True:
            try:
                await self.projector.run(
                    follow_remote(
                        self.client,
                        self.projector.accepted,
                        wait=self.wait,
                        until_caught_up=until_caught_up,
                    )
                )
                return
            except JournalReset as exc:
                log.warning("sync: %s; rebuilding the local projection", exc)
                await self.projector.reset()
