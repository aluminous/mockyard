"""The control process: admin API plus component registry, reset orchestration, health.

Routes added in front of the runtime admin API (``docs/runtime.md``), all under ``/__admin``:

| Method and path | Does |
|---|---|
| `POST /components` | `{name, url, version}`: a component registers (idempotent heartbeat) |
| `GET /components`, `DELETE /components/<name>` | list / forget registrations |
| `GET /info` | version, mode, state/config dirs, components |
| `POST /reset` | the reset protocol across components (see :class:`ResetOrchestrator`) |
| `PUT /test` | set the test id in the journal and in every component |
| `POST /reconcile` | control's own config registry plus every component's |
| `POST /flush` | flush every component's sink; returns the journal `seq` afterwards |
| `GET /healthz` | control plus every registered component; missing expected ones fail |
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.types import ASGIApp

from mockyard import __version__
from mockyard.serve.components import COMPONENTS, Component
from mockyard.serve.endpoint import COMPONENT_PREFIX, component_health, flush_sink
from mockyard_emulators.core.admin import create_admin_app
from mockyard_emulators.core.app import ADMIN_PREFIX, ControlRuntime
from mockyard_emulators.core.http import trust_env

log = logging.getLogger(__name__)

DEFAULT_SETTLE = 0.05
DEFAULT_TIMEOUT = 30.0
QUIET_TIMEOUT = 5.0


class ComponentCallError(RuntimeError):
    pass


class ComponentHandle(Protocol):
    """How control talks to one component: in-process or over HTTP."""

    name: str
    url: str | None
    version: str

    async def call(self, op: str, timeout: float) -> dict[str, Any]:
        """``reset``, ``baseline``, ``reconcile`` or ``flush``; raises ComponentCallError."""
        ...

    async def set_test(self, test: str | None, timeout: float) -> None: ...

    async def health(self, timeout: float) -> dict[str, Any]: ...

    async def aclose(self) -> None: ...


class LocalHandle:
    """A component in the same process (``serve all``)."""

    def __init__(self, component: Component, url: str | None = None) -> None:
        self.component = component
        self.name = component.name
        self.url = url
        self.version = __version__

    async def call(self, op: str, timeout: float) -> dict[str, Any]:
        fn = {
            "reset": self.component.reset,
            "baseline": self.component.publish_baseline,
            "reconcile": self.component.reconcile,
        }.get(op)
        try:
            result: dict[str, Any] = {}
            if fn is not None:
                result = dict(await asyncio.wait_for(fn(), timeout) or {})
            result["flushed"] = await flush_sink(self.component, timeout)
            return result
        except TimeoutError:
            raise ComponentCallError(f"{op} timed out after {timeout:g}s") from None
        except Exception as exc:
            raise ComponentCallError(f"{op} failed: {type(exc).__name__}: {exc}") from exc

    async def set_test(self, test: str | None, timeout: float) -> None:
        self.component.set_test(test)

    async def health(self, timeout: float) -> dict[str, Any]:
        return component_health(self.component)

    async def aclose(self) -> None:
        pass


class HttpHandle:
    """A component in another process (in the pod: another container on localhost)."""

    def __init__(self, name: str, url: str, version: str = "?") -> None:
        self.name = name
        self.url = url.rstrip("/")
        self.version = version
        self._http = httpx.AsyncClient(base_url=f"{self.url}{COMPONENT_PREFIX}/{name}",
                                       trust_env=trust_env(self.url))

    async def _request(self, method: str, path: str, timeout: float, **kw: Any) -> Any:
        try:
            resp = await self._http.request(method, path, timeout=timeout, **kw)
        except httpx.TimeoutException:
            raise ComponentCallError(f"{path.strip('/')} timed out after {timeout:g}s") from None
        except httpx.HTTPError as exc:
            raise ComponentCallError(
                f"{path.strip('/')} unreachable at {self.url}: {type(exc).__name__}: {exc}"
            ) from None
        try:
            body = resp.json()
        except ValueError:
            body = {"error": resp.text[:500]}
        if resp.status_code >= 400:
            message = body.get("error") if isinstance(body, dict) else body
            raise ComponentCallError(f"{path.strip('/')} answered {resp.status_code}: {message}")
        return body

    async def call(self, op: str, timeout: float) -> dict[str, Any]:
        result = await self._request("POST", f"/{op}", timeout)
        return dict(result or {})

    async def set_test(self, test: str | None, timeout: float) -> None:
        await self._request("PUT", "/test", timeout, json={"test": test})

    async def health(self, timeout: float) -> dict[str, Any]:
        try:
            return dict(await self._request("GET", "/healthz", timeout))
        except ComponentCallError as exc:
            return {"ok": False, "component": self.name, "error": str(exc)}

    async def aclose(self) -> None:
        await self._http.aclose()


def _order(name: str, names: Sequence[str] | None = None) -> tuple[int, str]:
    names = list(COMPONENTS) if names is None else list(names)
    return (names.index(name) if name in names else len(names), name)


RESET_FIRST = ("spinnaker",)
"""Reset phase only: Spinnaker first (cancel running executions, delete what they applied from
the target clusters and wait until it is gone), so no pipeline is still fetching manifests
from GHES or calling mocks while those reset. Baseline keeps registry order."""


class ComponentDirectory:
    """Registered components, in :data:`COMPONENTS` order (unknown names last, by name)."""

    def __init__(self, expected: Iterable[str] = ()) -> None:
        self.expected = tuple(expected)
        self._handles: dict[str, ComponentHandle] = {}
        self._seen: dict[str, float] = {}

    def handles(self, first: Sequence[str] = ()) -> list[ComponentHandle]:
        """In :data:`COMPONENTS` order, except that names in ``first`` come first."""
        names = [*first, *(n for n in COMPONENTS if n not in first)]
        return [self._handles[n] for n in sorted(self._handles,
                                                 key=lambda n: _order(n, names))]

    def get(self, name: str) -> ComponentHandle | None:
        return self._handles.get(name)

    async def register(self, handle: ComponentHandle) -> bool:
        """Add or refresh; returns True when this is new (or the URL changed)."""
        old = self._handles.get(handle.name)
        self._seen[handle.name] = time.time()
        if old is not None and old.url == handle.url and type(old) is type(handle):
            await handle.aclose()
            return False
        self._handles[handle.name] = handle
        if old is not None:
            await old.aclose()
        log.info("component registered", extra={"component_name": handle.name,
                                                 "url": handle.url})
        return True

    async def unregister(self, name: str) -> bool:
        handle = self._handles.pop(name, None)
        self._seen.pop(name, None)
        if handle is not None:
            await handle.aclose()
        return handle is not None

    def missing(self) -> list[str]:
        return [n for n in self.expected if n not in self._handles]

    def describe(self) -> list[dict[str, Any]]:
        return [{"name": h.name, "url": h.url, "version": h.version,
                 "local": isinstance(h, LocalHandle), "last_seen": self._seen.get(h.name)}
                for h in self.handles()]

    async def aclose(self) -> None:
        for handle in self._handles.values():
            await handle.aclose()
        self._handles.clear()


class ResetError(RuntimeError):
    def __init__(self, phase: str, failures: dict[str, str]) -> None:
        self.phase = phase
        self.failures = failures
        detail = "; ".join(f"{name}: {msg}" for name, msg in failures.items())
        super().__init__(f"reset failed during {phase}: {detail}")


@dataclass
class ResetResult:
    epoch: int
    seq: int
    bump_seq: int
    components: dict[str, Any]
    timings_ms: dict[str, float]
    quiet: bool

    def to_dict(self) -> dict[str, Any]:
        return {"epoch": self.epoch, "seq": self.seq, "bump_seq": self.bump_seq,
                "components": self.components, "timings_ms": self.timings_ms,
                "quiet": self.quiet}


class ResetOrchestrator:
    """The reset protocol across processes, one reset at a time.

    1. ``reset`` every registered component, in registry order (each flushes its sink, so
       its old-epoch events are in the journal when it answers);
    2. wait until the journal is quiet for ``settle`` seconds (at most ``QUIET_TIMEOUT``);
    3. bump the epoch (the new tree starts empty; the old one moves to ``history/``);
    4. ``baseline`` every component, in order (snapshots of every baseline entity, flushed);
    5. wait for quiet again, then until the projector's watermark reaches the journal;
    6. return the new epoch and the journal ``seq`` the new baseline is complete at.

    A component that fails or times out in step 1 aborts the reset before the epoch bump; in
    step 4 the epoch is already bumped and the error names the component. Either way the
    error lists every failed component with its message.
    """

    def __init__(self, runtime: ControlRuntime, directory: ComponentDirectory, *,
                 settle: float = DEFAULT_SETTLE, timeout: float = DEFAULT_TIMEOUT) -> None:
        self.runtime = runtime
        self.directory = directory
        self.settle = settle
        self.timeout = timeout
        self._lock = asyncio.Lock()
        self.last: ResetResult | None = None

    @property
    def busy(self) -> bool:
        return self._lock.locked()

    async def _phase(self, op: str, timeout: float) -> dict[str, Any]:
        results: dict[str, Any] = {}
        failures: dict[str, str] = {}
        for handle in self.directory.handles(RESET_FIRST if op == "reset" else ()):
            started = time.perf_counter()
            try:
                out = await handle.call(op, timeout)
            except ComponentCallError as exc:
                failures[handle.name] = str(exc)
                continue
            if out.get("flushed") is False:
                failures[handle.name] = f"{op}: its event sink did not flush"
                continue
            results[handle.name] = {"ms": round((time.perf_counter() - started) * 1000, 1)}
        if failures:
            raise ResetError(op, failures)
        return results

    async def quiesce(self, settle: float, limit: float = QUIET_TIMEOUT) -> bool:
        journal = self.runtime.journal
        deadline = time.monotonic() + limit
        last = journal.last_seq
        while True:
            await asyncio.sleep(settle)
            now = journal.last_seq
            if now == last:
                return True
            if time.monotonic() > deadline:
                return False
            last = now

    async def _project(self, seq: int, timeout: float) -> bool:
        """Flush the projector up to ``seq`` now instead of waiting for its debounce."""
        projector = self.runtime.projector
        assert projector is not None
        deadline = time.monotonic() + timeout
        while projector.accepted < seq and time.monotonic() < deadline:
            await asyncio.sleep(0.002)  # the follow() feed hands events over on the loop
        try:
            await projector.flush()
        except Exception:
            log.exception("projector flush failed")
        return await projector.wait_projected(seq, max(deadline - time.monotonic(), 0.0))

    async def reset(self, *, timeout: float | None = None,
                    settle: float | None = None) -> ResetResult:
        timeout = self.timeout if timeout is None else timeout
        settle = self.settle if settle is None else settle
        missing = self.directory.missing()
        if missing:
            raise ResetError("registration", {n: "not registered with control" for n in missing})
        async with self._lock:
            timings: dict[str, float] = {}
            t0 = time.perf_counter()

            def mark(name: str) -> None:
                timings[name] = round((time.perf_counter() - t0) * 1000, 1)

            reset = await self._phase("reset", timeout)
            mark("reset")
            quiet = await self.quiesce(settle)
            mark("quiesce")
            bump = self.runtime.journal.bump_epoch()
            mark("epoch")
            baseline = await self._phase("baseline", timeout)
            mark("baseline")
            quiet = await self.quiesce(settle) and quiet
            mark("settle")
            seq = self.runtime.journal.last_seq
            projector = self.runtime.projector
            if projector is not None and not await self._project(seq, timeout):
                raise ResetError("projection", {"control": f"projector not at {seq} in time"})
            mark("projected")
            components = {n: {"reset": reset[n], "baseline": baseline[n]} for n in reset}
            self.last = ResetResult(bump.epoch, seq, bump.seq, components, timings, quiet)
            log.info("reset done", extra={"epoch": bump.epoch, "seq": seq,
                                          "ms": timings["projected"]})
            return self.last


@dataclass
class ControlInfo:
    mode: str
    state_dir: Path | None
    config_dir: Path | None
    journal: Path | None
    tls: dict[str, Any] = field(default_factory=dict)
    """``serve all``: ``proxy``, ``https``, ``ca``, ``ca_bundle``, ``ca_fingerprint`` (what
    ``mockyard serve env`` and ``yard.env()`` read; docs/tls.md)."""


def _json_error(message: str, status: int, **extra: Any) -> JSONResponse:
    return JSONResponse({"error": message, **extra}, status_code=status)


async def _body(request: Request) -> Any:
    raw = await request.body()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return ...


def build_control(
    runtime: ControlRuntime,
    directory: ComponentDirectory,
    orchestrator: ResetOrchestrator,
    info: ControlInfo,
    *,
    health_timeout: float = 2.0,
) -> Starlette:
    """The control app (no lifespan: the supervisor starts and stops ``runtime``)."""
    journal = runtime.journal
    admin = create_admin_app(journal, runtime.store, projector=runtime.projector,
                             config=runtime.config)

    def control_health() -> dict[str, Any]:
        out: dict[str, Any] = {"seq": journal.last_seq, "epoch": journal.epoch,
                               "test": journal.test, "version": __version__,
                               "resetting": orchestrator.busy}
        if runtime.projector is not None:
            out["projector"] = runtime.projector.stats()
            out["healthy"] = runtime.projector.last_error is None
        return out

    async def healthz(request: Request) -> Response:
        handles = directory.handles()
        results = await asyncio.gather(*(h.health(health_timeout) for h in handles))
        components = {h.name: r for h, r in zip(handles, results, strict=True)}
        missing = directory.missing()
        control = control_health()
        ok = control.get("healthy", True) and not missing and all(
            r.get("ok") for r in components.values()
        )
        return JSONResponse({"ok": bool(ok), "control": control, "components": components,
                             "missing": missing})

    async def register(request: Request) -> Response:
        body = await _body(request)
        if not isinstance(body, dict) or not isinstance(body.get("name"), str) or not (
            isinstance(body.get("url"), str) and body["url"].startswith(("http://", "https://"))
        ):
            return _json_error('body must be {"name": ..., "url": "http://...", "version": ...}',
                               422)
        new = await directory.register(HttpHandle(body["name"], body["url"],
                                                  str(body.get("version", "?"))))
        return JSONResponse({"ok": True, "new": new, "epoch": journal.epoch,
                             "test": journal.test})

    async def list_components(request: Request) -> Response:
        return JSONResponse({"components": directory.describe(),
                             "expected": list(directory.expected),
                             "missing": directory.missing()})

    async def forget(request: Request) -> Response:
        if not await directory.unregister(request.path_params["name"]):
            return _json_error("no such component", 404)
        return JSONResponse({"ok": True})

    async def get_info(request: Request) -> Response:
        return JSONResponse({
            "version": __version__,
            "mode": info.mode,
            "state_dir": str(info.state_dir) if info.state_dir else None,
            "config_dir": str(info.config_dir) if info.config_dir else None,
            "journal": str(info.journal) if info.journal else None,
            "epoch": journal.epoch,
            "seq": journal.last_seq,
            "test": journal.test,
            "components": directory.describe(),
            **({"tls": info.tls} if info.tls else {}),
        })

    async def reset(request: Request) -> Response:
        body = await _body(request)
        opts = body if isinstance(body, dict) else {}
        try:
            result = await orchestrator.reset(timeout=opts.get("timeout"),
                                              settle=opts.get("settle"))
        except ResetError as exc:
            log.warning("reset failed", extra={"phase": exc.phase, "failures": exc.failures})
            return _json_error(str(exc), 502, phase=exc.phase, failed=exc.failures,
                               epoch=journal.epoch)
        return JSONResponse(result.to_dict())

    async def put_test(request: Request) -> Response:
        body = await _body(request)
        if not isinstance(body, dict) or "test" not in body:
            return _json_error('body must be {"test": <id or null>}', 422)
        try:
            event = journal.set_test(body["test"])
        except ValueError as exc:
            return _json_error(str(exc), 422)
        failures: dict[str, str] = {}
        for handle in directory.handles():
            try:
                await handle.set_test(event.test, health_timeout)
            except ComponentCallError as exc:
                failures[handle.name] = str(exc)
        if failures:
            return _json_error("test id set in the journal but not in every component", 502,
                               failed=failures, test=event.test, seq=event.seq)
        return JSONResponse({"test": event.test, "seq": event.seq})

    async def reconcile(request: Request) -> Response:
        out: dict[str, Any] = {"control": None, "components": {}, "failed": {}}
        if runtime.config is not None:
            out["control"] = await asyncio.to_thread(runtime.config.reconcile)
        for handle in directory.handles():
            try:
                result = await handle.call("reconcile", orchestrator.timeout)
                out["components"][handle.name] = result.get("status", result)
            except ComponentCallError as exc:
                out["failed"][handle.name] = str(exc)
        return JSONResponse(out, status_code=502 if out["failed"] else 200)

    async def flush(request: Request) -> Response:
        failures: dict[str, str] = {}
        for handle in directory.handles():
            try:
                result = await handle.call("flush", orchestrator.timeout)
                if result.get("flushed") is False:
                    failures[handle.name] = "sink did not flush"
            except ComponentCallError as exc:
                failures[handle.name] = str(exc)
        body = {"seq": journal.last_seq, "epoch": journal.epoch, "failed": failures}
        return JSONResponse(body, status_code=502 if failures else 200)

    routes = [
        Route(f"{ADMIN_PREFIX}/healthz", healthz, methods=["GET"]),
        Route("/healthz", healthz, methods=["GET"]),
        Route(f"{ADMIN_PREFIX}/components", register, methods=["POST"]),
        Route(f"{ADMIN_PREFIX}/components", list_components, methods=["GET"]),
        Route(f"{ADMIN_PREFIX}/components/{{name}}", forget, methods=["DELETE"]),
        Route(f"{ADMIN_PREFIX}/info", get_info, methods=["GET"]),
        Route(f"{ADMIN_PREFIX}/reset", reset, methods=["POST"]),
        Route(f"{ADMIN_PREFIX}/test", put_test, methods=["PUT"]),
        Route(f"{ADMIN_PREFIX}/reconcile", reconcile, methods=["POST"]),
        Route(f"{ADMIN_PREFIX}/flush", flush, methods=["POST"]),
        Mount(ADMIN_PREFIX, app=admin),
    ]
    return Starlette(routes=routes)


def single_port_app(control: ASGIApp, components: dict[str, tuple[Component, ASGIApp]]
                    ) -> ASGIApp:
    """Everything on one port: control at ``/__admin``, components by their
    ``/__component/<name>/`` prefix, then Host header, then path prefixes, then the default
    (GHES; the only component, when there is one)."""
    from starlette.types import Receive, Scope, Send

    specs = {n: COMPONENTS[n] for n in components if n in COMPONENTS}
    default = next((app for n, (_, app) in components.items()
                    if len(components) == 1 or (n in specs and specs[n].default_route)), None)

    def host_of(scope: Scope) -> str:
        for k, v in scope.get("headers", []):
            if k == b"host":
                return v.decode("latin-1").rsplit(":", 1)[0].lower()
        return ""

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            if scope["type"] == "lifespan":
                await control(scope, receive, send)
            return
        path: str = scope["path"]
        if path == "/healthz" or path.startswith(ADMIN_PREFIX + "/") or path == ADMIN_PREFIX:
            await control(scope, receive, send)
            return
        for name, (_, wrapped) in components.items():
            if path.startswith(f"{COMPONENT_PREFIX}/{name}/"):
                await wrapped(scope, receive, send)
                return
        host = host_of(scope)
        if host not in ("127.0.0.1", "localhost", ""):
            for _name, (component, wrapped) in components.items():
                if host in component.hostnames():
                    await wrapped(scope, receive, send)
                    return
        for name, spec in specs.items():
            if any(path.startswith(p) for p in spec.path_prefixes):
                await components[name][1](scope, receive, send)
                return
        if default is not None:
            await default(scope, receive, send)
            return
        await JSONResponse({"error": f"nothing serves {path}"}, 404)(scope, receive, send)

    return app
