"""The GHES emulator as a component (``mockyard serve ghes``: port offset 1)."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

from starlette.types import ASGIApp

from mockyard_emulators.core.component import ComponentContext
from mockyard_emulators.ghes.app import GhesEmulator
from mockyard_emulators.ghes.isolation import subdomain_hostnames


class GhesComponent:
    name = "ghes"

    def __init__(self, ctx: ComponentContext) -> None:
        if ctx.config_dir is None:
            raise ValueError("ghes needs a config directory (with ghes.yaml)")
        self.ctx = ctx
        self.emulator = GhesEmulator(data_dir=ctx.data_dir, sink=ctx.sink,
                                     config_dir=ctx.config_dir)
        self.app: ASGIApp = self.emulator.app
        self._poll: asyncio.Task[None] | None = None

    @classmethod
    def build(cls, ctx: ComponentContext) -> GhesComponent:
        return cls(ctx)

    async def start(self) -> None:
        await self.emulator.start()
        registry = self.emulator.config_registry
        if registry is not None and self.ctx.config_poll:
            self._poll = asyncio.create_task(registry.poll(self.ctx.config_poll),
                                             name="ghes-config-poll")

    async def stop(self) -> None:
        if self._poll is not None:
            self._poll.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._poll
            self._poll = None
        with contextlib.suppress(Exception):
            await self.emulator.service.webhooks.reset()

    async def reset(self) -> dict[str, Any]:
        await self.emulator.reset()
        svc = self.emulator.service
        return {"repositories": {r.full_name: svc.seeded_shas.get(r.full_name, {})
                                 for r in svc.store.all()}}

    async def publish_baseline(self) -> dict[str, Any]:
        self.emulator.publish_baseline()
        return {"repositories": len(self.emulator.service.store.all())}

    async def reconcile(self) -> dict[str, Any]:
        return await self.emulator.reconcile()

    def set_test(self, test: str | None) -> None:
        """GHES has no per-record test field: control stamps the test id on every event."""

    def health(self) -> dict[str, Any]:
        svc = self.emulator.service
        return {
            "healthy": self.emulator._started,
            "started": self.emulator._started,
            "repositories": len(svc.store.all()),
            "webhooks": svc.webhooks.stats(),
            "domain_event_failures": svc.events.failures,
            **({"events_never_sent": self.emulator.events_never_sent}
               if self.emulator.events_never_sent else {}),
        }

    def hostnames(self) -> list[str]:
        host = self.emulator.service.config.enterprise.hostname.lower()
        return sorted({"ghes", host, *subdomain_hostnames(host)})
