"""The component registry: everything ``mockyard serve`` needs to run one emulator.

A component is a process (in the pod: a container) next to ``control``. Each entry of
:data:`COMPONENTS` (today ``ghes``, ``mocks`` and ``spinnaker``) says how to build it; another
emulator is one more entry of the same shape.

The built object implements :class:`~mockyard_emulators.core.component.Component`: an ASGI
``app`` plus the lifecycle hooks the control process drives (reset, baseline, reconcile, test id,
health).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from starlette.types import ASGIApp

from mockyard_emulators.core.component import Component, ComponentContext

# Not 7000: on macOS the AirPlay receiver listens on *:7000, so `localhost:7000` reaches it.
DEFAULT_PORT_BASE = 7300


@dataclass(frozen=True)
class ComponentSpec:
    name: str
    port_offset: int
    """Default port is ``port_base + port_offset`` (control is offset 0)."""
    build: Callable[[ComponentContext], Component]
    config_sections: tuple[str, ...] = ()
    """Paths under ``config/`` the component owns (informational; it registers them itself)."""
    health_path: str = "/healthz"
    """The component's own native health endpoint (``/healthz`` is always served as well)."""
    hostnames: tuple[str, ...] = ()
    """Static hostnames; the built component may add more (``Component.hostnames()``)."""
    needs: tuple[str, ...] = ()
    """Which of ``config``, ``data``, ``mocks`` the component cannot run without."""
    path_prefixes: tuple[str, ...] = ()
    """Paths that pick this component in single-port mode (besides Host and its own
    ``/__component/<name>/``)."""
    default_route: bool = False
    """Single-port mode: requests nothing else claims go here (GHES: git paths)."""

    def default_port(self, port_base: int = DEFAULT_PORT_BASE) -> int:
        return port_base + self.port_offset


# -------------------------------------------------------------------------------------- mocks


class MocksComponent:
    name = "mocks"

    def __init__(self, ctx: ComponentContext) -> None:
        from mockyard.mocks.host import MockHost

        self.ctx = ctx
        self.host = MockHost(ctx.mocks_dir, sink=ctx.sink, test_id=ctx.test_id)
        self.app: ASGIApp = self.host
        self.reload_interval = float(ctx.options.get("reload_interval", 1.0))

    @classmethod
    def build(cls, ctx: ComponentContext) -> MocksComponent:
        return cls(ctx)

    async def start(self) -> None:
        if self.ctx.mocks_dir is not None and self.reload_interval > 0:
            self.host.start_polling(self.reload_interval)

    async def stop(self) -> None:
        await asyncio.to_thread(self.host.close)

    async def reset(self) -> dict[str, Any]:
        self.host.reset()
        return {"mocks": self.host.names()}

    async def publish_baseline(self) -> dict[str, Any]:
        self.host.publish_baseline()
        return {"mocks": self.host.names()}

    async def reconcile(self) -> dict[str, Any]:
        return {"component": "mocks", "results": await asyncio.to_thread(self.host.reload_all)}

    def set_test(self, test: str | None) -> None:
        self.host.set_test(test)

    def tls_failed(self, info: dict[str, Any], *, port: int | None = None) -> None:
        """A failed handshake on a serve HTTPS listener, recorded under the mock that claims
        the name (serve/supervisor.py ``tls_reporter``)."""
        self.host.tls_failed(info, port=port)

    def health(self) -> dict[str, Any]:
        errors = {}
        for name in self.host.names():
            entry = self.host.entry(name)
            if entry is not None and entry.status == "error":
                errors[name] = entry.error
        # A broken mock is reported but does not make the process unhealthy: the previous
        # version keeps serving, and `mockyard mock check` is where it should fail.
        return {"mocks": self.host.names(), "errors": errors, "test": self.host.test}

    def hostnames(self) -> list[str]:
        out: set[str] = set()
        for name in self.host.names():
            entry = self.host.entry(name)
            if entry is not None:
                out.update(entry.hostnames)
        return sorted(out)


def _ghes(ctx: ComponentContext) -> Component:
    from mockyard_emulators.ghes.component import GhesComponent

    return GhesComponent.build(ctx)


def _spinnaker(ctx: ComponentContext) -> Component:
    from mockyard_emulators.spinnaker.component import SpinnakerComponent

    return SpinnakerComponent.build(ctx)


COMPONENTS: dict[str, ComponentSpec] = {
    "ghes": ComponentSpec(
        name="ghes",
        port_offset=1,
        build=_ghes,
        config_sections=("ghes.yaml", "ghes/"),
        health_path="/__ghes/healthz",
        hostnames=("ghes",),
        needs=("config", "data"),
        path_prefixes=("/api/v3", "/__ghes", "/raw/"),
        default_route=True,
    ),
    "mocks": ComponentSpec(
        name="mocks",
        port_offset=2,
        build=MocksComponent.build,
        health_path="/__mocks/healthz",
        path_prefixes=("/__mocks", "/_/"),
    ),
    "spinnaker": ComponentSpec(
        name="spinnaker",
        port_offset=3,
        build=_spinnaker,
        # Started only when config/spinnaker/ exists (docs/spinnaker.md).
        config_sections=("spinnaker",),
        health_path="/__spinnaker/healthz",
        hostnames=("spinnaker", "gate"),
        needs=("config",),
        path_prefixes=("/__spinnaker",),
    ),
}
"""Order matters: reset and baseline run in this order (deterministic journals)."""


def component_spec(name: str) -> ComponentSpec:
    try:
        return COMPONENTS[name]
    except KeyError:
        raise ValueError(f"unknown component {name!r}; known: {', '.join(COMPONENTS)}") from None
