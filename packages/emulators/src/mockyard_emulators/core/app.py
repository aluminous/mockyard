"""Wiring for the control process, and a one-process local mode.

    runtime = ControlRuntime.create(journal_path=".mockyard/dev/journal.jsonl",
                                    state_dir=".mockyard/dev/state")
    app = build_control_app(runtime, mounts={"/ghes": ghes_app})   # other apps: plain ASGI
    serve(app, port=8080)                                          # or BackgroundServer(app)

Emulators running in the same process report through ``runtime.sink("ghes")``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import threading
import time
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.types import ASGIApp, Receive, Scope, Send

from mockyard_emulators.core.admin import HealthProvider, create_admin_app
from mockyard_emulators.core.client import InProcessEventSink
from mockyard_emulators.core.config import ConfigRegistry
from mockyard_emulators.core.journal import Journal, utc_now
from mockyard_emulators.core.projector import DEFAULT_DEBOUNCE, Projector
from mockyard_emulators.core.store import StateStore

log = logging.getLogger(__name__)

ADMIN_PREFIX = "/__admin"


@dataclass
class ControlRuntime:
    """Journal + store (+ projector, + config registry), constructed explicitly."""

    journal: Journal
    store: StateStore
    projector: Projector | None = None
    config: ConfigRegistry | None = None
    config_poll: float | None = None
    _tasks: list[asyncio.Task[Any]] = field(default_factory=list)

    @classmethod
    def create(
        cls,
        *,
        journal_path: str | os.PathLike[str] | None = None,
        state_dir: str | os.PathLike[str] | None = None,
        config_dir: str | os.PathLike[str] | None = None,
        config_poll: float | None = None,
        fsync: bool = False,
        debounce: float = DEFAULT_DEBOUNCE,
        projector_options: Mapping[str, Any] | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> ControlRuntime:
        journal = Journal(journal_path, fsync=fsync, clock=clock)
        store = StateStore.from_events(journal.read())
        journal.add_listener(store.apply)
        projector = None
        if state_dir is not None:
            projector = Projector(state_dir, debounce=debounce, **dict(projector_options or {}))
        runtime = cls(journal, store, projector, config_poll=config_poll)
        if config_dir is not None:
            runtime.config = ConfigRegistry(config_dir, runtime.sink("control"), "control")
        return runtime

    def sink(self, source: str) -> InProcessEventSink:
        return InProcessEventSink(self.journal, source)

    async def start(self) -> None:
        """Start the projector feed (and the config poll). Called by the app lifespan."""
        if self.projector is not None:
            if self.projector.watermark > self.journal.last_seq:
                log.warning(
                    "state dir is ahead of the journal (%d > %d): rebuilding the projection",
                    self.projector.watermark,
                    self.journal.last_seq,
                )
                await self.projector.reset()
            feed = self.journal.follow(self.projector.accepted)
            self._tasks.append(asyncio.create_task(self.projector.run(feed), name="projector"))
        if self.config is not None and self.config_poll:
            self._tasks.append(asyncio.create_task(self.config.poll(self.config_poll)))

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks.clear()
        if self.projector is not None:
            await self.projector.aclose()
        self.journal.close()


def build_control_app(
    runtime: ControlRuntime,
    *,
    mounts: Mapping[str, ASGIApp] | None = None,
    health: Mapping[str, HealthProvider] | None = None,
) -> Starlette:
    """The control ASGI app: admin API at ``/__admin`` plus any other apps at their prefixes."""
    admin = create_admin_app(
        runtime.journal,
        runtime.store,
        projector=runtime.projector,
        config=runtime.config,
        health=dict(health or {}),
    )
    routes = [Mount(ADMIN_PREFIX, app=admin)]
    routes += [Mount(prefix, app=app) for prefix, app in (mounts or {}).items()]

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        await runtime.start()
        try:
            yield
        finally:
            await runtime.stop()

    return Starlette(routes=routes, lifespan=lifespan)


def beside_admin(admin: ASGIApp, app: ASGIApp) -> ASGIApp:
    """``admin`` at ``/__admin``, ``app`` everywhere else. Not a Starlette app: that would answer
    500 where an injected fault drops the connection."""
    async def route(scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if path == ADMIN_PREFIX or path.startswith(ADMIN_PREFIX + "/"):
            child = dict(scope)
            child["root_path"] = scope.get("root_path", "") + ADMIN_PREFIX
            child["path"] = path[len(ADMIN_PREFIX) :] or "/"
            await admin(child, receive, send)
            return
        await app(scope, receive, send)

    return route


def serve(app: ASGIApp, *, host: str = "127.0.0.1", port: int = 8080) -> None:
    """Run ``app`` with uvicorn in the foreground."""
    uvicorn.run(app, host=host, port=port, log_level="warning")


def free_port(host: str = "127.0.0.1") -> int:
    with socket.socket() as s:
        s.bind((host, 0))
        return int(s.getsockname()[1])


class BackgroundServer:
    """Run an ASGI app with uvicorn on a thread (tests, ``yard`` attach, local all-in-one).

    ``with BackgroundServer(app) as srv: httpx.get(srv.url + "/__admin/healthz")``
    """

    def __init__(self, app: ASGIApp, *, host: str = "127.0.0.1", port: int | None = None):
        self.host = host
        self.port = port or free_port(host)
        config = uvicorn.Config(
            app,
            host=host,
            port=self.port,
            log_level="warning",
            lifespan="on",
            timeout_graceful_shutdown=2,
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, name="uvicorn", daemon=True)

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self, timeout: float = 10.0) -> BackgroundServer:
        self._thread.start()
        deadline = time.monotonic() + timeout
        while not self._server.started:
            if not self._thread.is_alive():
                raise RuntimeError("server thread exited during startup")
            if time.monotonic() > deadline:
                raise TimeoutError("server did not start")
            time.sleep(0.005)
        return self

    def stop(self, timeout: float = 10.0) -> None:
        self._server.should_exit = True
        self._thread.join(timeout)

    def __enter__(self) -> BackgroundServer:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()

