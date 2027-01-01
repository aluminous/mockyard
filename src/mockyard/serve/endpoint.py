"""The component side of the control protocol: ``/__component/<name>/...`` and registration.

Every component process serves, next to its own app:

| Method and path | Does |
|---|---|
| `GET /healthz`, `GET /__component/<name>/healthz` | `{ok, component, version, sink, <name>}` |
| `POST /__component/<name>/reset` | restore the seed state, flush the sink |
| `POST /__component/<name>/baseline` | emit the baseline entities, flush the sink |
| `POST /__component/<name>/reconcile` | apply changed config sections now |
| `PUT /__component/<name>/test` | `{"test": id or null}` |
| `POST /__component/<name>/flush` | wait until the sink delivered everything |
| `GET /__component/<name>/info` | name, version, hostnames |

and registers itself with control (``POST /__admin/components``), retrying until control is up
and re-registering every ``heartbeat`` seconds so a restarted control learns about it again.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from typing import Any

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, Router
from starlette.types import ASGIApp, Receive, Scope, Send

from mockyard import __version__
from mockyard.serve.components import Component
from mockyard_emulators.core.http import trust_env

log = logging.getLogger(__name__)

COMPONENT_PREFIX = "/__component"
FLUSH_TIMEOUT = 10.0


def component_health(component: Component) -> dict[str, Any]:
    sink = component_sink(component)
    stats = sink.stats() if sink is not None else {}
    try:
        own = component.health()
    except Exception as exc:  # health must never raise
        own = {"healthy": False, "error": f"{type(exc).__name__}: {exc}"}
    ok = bool(stats.get("healthy", True)) and bool(own.get("healthy", True))
    return {"ok": ok, "component": component.name, "version": __version__, "sink": stats,
            component.name: own}


def component_sink(component: Component) -> Any:
    return component.ctx.sink


async def flush_sink(component: Component, timeout: float = FLUSH_TIMEOUT) -> bool:
    sink = component_sink(component)
    if sink is None:
        return True
    return bool(await asyncio.to_thread(sink.flush, timeout))


def build_component_router(component: Component) -> Router:
    """The ``/__component/<name>`` endpoints (mounted by :func:`wrap_component`)."""

    async def healthz(request: Request) -> Response:
        return JSONResponse(component_health(component))

    async def guarded(fn: Any) -> Response:
        try:
            result = await fn()
        except Exception as exc:
            log.exception("%s failed", fn.__name__)
            return JSONResponse({"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                                status_code=500)
        flushed = await flush_sink(component)
        return JSONResponse({"ok": True, "flushed": flushed, **(result or {})})

    async def reset(request: Request) -> Response:
        return await guarded(component.reset)

    async def baseline(request: Request) -> Response:
        return await guarded(component.publish_baseline)

    async def reconcile(request: Request) -> Response:
        async def run() -> dict[str, Any]:
            return {"status": await component.reconcile()}

        return await guarded(run)

    async def test(request: Request) -> Response:
        try:
            body = json.loads(await request.body() or b"null")
        except ValueError:
            body = None
        if not isinstance(body, dict) or "test" not in body:
            return JSONResponse({"error": 'body must be {"test": <id or null>}'}, 422)
        component.set_test(body["test"])
        return JSONResponse({"ok": True, "test": body["test"]})

    async def flush(request: Request) -> Response:
        return JSONResponse({"flushed": await flush_sink(component)})

    async def info(request: Request) -> Response:
        return JSONResponse({"name": component.name, "version": __version__,
                             "hostnames": component.hostnames()})

    return Router(routes=[
        Route("/healthz", healthz, methods=["GET"]),
        Route("/reset", reset, methods=["POST"]),
        Route("/baseline", baseline, methods=["POST"]),
        Route("/reconcile", reconcile, methods=["POST"]),
        Route("/test", test, methods=["PUT"]),
        Route("/flush", flush, methods=["POST"]),
        Route("/info", info, methods=["GET"]),
    ])


def wrap_component(component: Component, *, top_level_health: bool = True) -> ASGIApp:
    """The component's app plus ``/__component/<name>/...`` (and ``/healthz``)."""
    router = build_component_router(component)
    prefix = f"{COMPONENT_PREFIX}/{component.name}"

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":  # the supervisor owns the lifecycle
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] == "http":
            path = scope["path"]
            if path.startswith(prefix + "/"):
                child = dict(scope, path=path[len(prefix):], root_path="")
                await router(child, receive, send)
                return
            if top_level_health and path == "/healthz":
                await JSONResponse(component_health(component))(scope, receive, send)
                return
        await component.app(scope, receive, send)

    return app


class Registrar:
    """Registers a component with control from a thread: retries until control answers, then
    re-registers every ``heartbeat`` seconds (cheap and idempotent)."""

    def __init__(self, control_url: str, *, name: str, url: str, heartbeat: float = 5.0,
                 retry: float = 0.2, on_registered: Any = None) -> None:
        self.control_url = control_url.rstrip("/")
        self.body = {"name": name, "url": url.rstrip("/"), "version": __version__}
        self.heartbeat = heartbeat
        self.retry = retry
        self.on_registered = on_registered
        self.registered = threading.Event()
        self.last_error: str | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"register-{name}", daemon=True)

    def start(self) -> Registrar:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(5)

    def _run(self) -> None:
        delay = self.retry
        with httpx.Client(timeout=5.0, trust_env=trust_env(self.control_url)) as http:
            while not self._stop.is_set():
                try:
                    resp = http.post(f"{self.control_url}/__admin/components", json=self.body)
                    resp.raise_for_status()
                except httpx.HTTPError as exc:
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    self._stop.wait(delay)
                    delay = min(delay * 2, 2.0)
                    continue
                if not self.registered.is_set():
                    log.info("registered with control", extra={"control": self.control_url})
                if self.on_registered is not None:
                    try:
                        self.on_registered(resp.json())
                    except Exception:
                        log.exception("on_registered callback failed")
                self.registered.set()
                self.last_error = None
                delay = self.retry
                self._stop.wait(self.heartbeat)


def wait_for(predicate: Any, timeout: float, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())
