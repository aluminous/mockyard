"""``mockyard serve spinnaker``: the emulator as a serve component (port offset 3)."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

from starlette.types import ASGIApp

from mockyard_emulators.core.component import ComponentContext
from mockyard_emulators.spinnaker.app import SpinnakerEmulator


class SpinnakerComponent:
    name = "spinnaker"

    def __init__(self, ctx: ComponentContext) -> None:
        self.ctx = ctx
        scale = ctx.options.get("spinnaker_scale")
        self.emulator = SpinnakerEmulator(ctx.sink, config_dir=ctx.config_dir,
                                          scale=float(scale) if scale is not None else None)
        self.app: ASGIApp = self.emulator
        self._poll: asyncio.Task[None] | None = None

    @classmethod
    def build(cls, ctx: ComponentContext) -> SpinnakerComponent:
        return cls(ctx)

    async def start(self) -> None:
        await self.emulator.start()
        from mockyard_emulators.spinnaker.auth import start_listener

        await start_listener(self.emulator)  # the x509 API port, when auth.yaml enables it
        registry = self.emulator.config_registry
        if registry is not None and self.ctx.config_poll:
            self._poll = asyncio.create_task(registry.poll(self.ctx.config_poll),
                                             name="spinnaker-config-poll")

    async def stop(self) -> None:
        if self._poll is not None:
            self._poll.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._poll
            self._poll = None
        from mockyard_emulators.spinnaker.auth import stop_listener

        await stop_listener(self.emulator)
        await self.emulator.stop()

    async def reset(self) -> dict[str, Any]:
        return await self.emulator.reset()

    async def publish_baseline(self) -> dict[str, Any]:
        return self.emulator.publish_baseline()

    async def reconcile(self) -> dict[str, Any]:
        return await self.emulator.reconcile()

    def set_test(self, test: str | None) -> None:
        """Executions carry no test field: control stamps the test id on every event."""

    def health(self) -> dict[str, Any]:
        return self.emulator.health()

    def hostnames(self) -> list[str]:
        return ["gate", "spinnaker"]
