"""What a server runs: an emulator as an ASGI app plus the hooks that drive it.

``mockyard serve`` runs several of them next to ``control``;
:mod:`mockyard_emulators.core.standalone` runs one alone.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from starlette.types import ASGIApp

from mockyard_emulators.core.client import EventSink


@dataclass(frozen=True)
class ComponentContext:
    """What a component is built from. ``data_dir`` is private, pod-local scratch."""

    name: str
    sink: EventSink
    data_dir: Path
    config_dir: Path | None = None
    mocks_dir: Path | None = None
    test_id: Callable[[], str | None] | None = None
    config_poll: float | None = 1.0
    options: Mapping[str, Any] = field(default_factory=dict)


@runtime_checkable
class Component(Protocol):
    """A running emulator, driven by the serve supervisor and by control's reset protocol."""

    name: str
    app: ASGIApp
    ctx: ComponentContext

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def reset(self) -> dict[str, Any]:
        """Restore the seed state (old epoch). Emit nothing that belongs to the new epoch."""
        ...

    async def publish_baseline(self) -> dict[str, Any]:
        """Emit a snapshot of every baseline entity (called after the epoch bump)."""
        ...

    async def reconcile(self) -> dict[str, Any]:
        """Apply changed config sections now (also polled every ``config_poll`` seconds)."""
        ...

    def set_test(self, test: str | None) -> None: ...

    def health(self) -> dict[str, Any]:
        """Component-specific health; ``healthy: false`` makes ``/healthz`` report not ok."""
        ...

    def hostnames(self) -> list[str]:
        """Host header values this component answers (single-port routing, in-cluster DNS)."""
        ...
