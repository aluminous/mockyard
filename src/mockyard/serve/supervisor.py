"""Run control, one component, or everything, with uvicorn; SIGTERM shuts down gracefully.

Each process binds its sockets first (so ``--port 0`` gets a free port that is known before
anything announces itself), starts the runtime/components, serves until SIGTERM/SIGINT, then
stops accepting, stops components (their sinks flush to control), and stops the runtime (the
projector flushes). No global state: everything is built in :func:`run_control`,
:func:`run_component` and :func:`run_all`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import socket
from collections.abc import Awaitable, Callable, Generator, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import uvicorn
from starlette.types import ASGIApp

from mockyard import __version__
from mockyard.serve.components import (
    COMPONENTS,
    DEFAULT_PORT_BASE,
    Component,
    ComponentContext,
    ComponentSpec,
    component_spec,
)
from mockyard.serve.control import (
    DEFAULT_SETTLE,
    ComponentDirectory,
    ControlInfo,
    LocalHandle,
    ResetOrchestrator,
    build_control,
    single_port_app,
)
from mockyard.serve.endpoint import Registrar, wrap_component
from mockyard.serve.tls import (
    PROXY_PORT_OFFSET,
    ProxyProtocol,
    ServeTLS,
    absolute_form,
    https_port,
    target_host,
)
from mockyard_emulators.core.app import ADMIN_PREFIX, ControlRuntime
from mockyard_emulators.core.client import HttpEventSink

log = logging.getLogger(__name__)


class _Server(uvicorn.Server):
    """uvicorn without its own signal handling: the supervisor owns SIGTERM for every server."""

    @contextlib.contextmanager
    def capture_signals(self) -> Generator[None, None, None]:
        yield


@dataclass
class Listener:
    name: str
    app: ASGIApp
    host: str
    port: int
    sock: socket.socket | None = None
    advertise: str | None = None
    http: type | None = None
    """uvicorn ``http`` protocol class; an HTTPS listener's comes from serve/tls.py."""

    def bind(self) -> Listener:
        sock = socket.socket(socket.AF_INET6 if ":" in self.host else socket.AF_INET)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((self.host, self.port))
        except OSError as exc:
            sock.close()
            raise OSError(f"{self.name}: cannot listen on {self.host}:{self.port}: {exc}") from exc
        sock.set_inheritable(False)
        self.port = int(sock.getsockname()[1])
        self.sock = sock
        return self

    @property
    def url(self) -> str:
        if self.advertise:
            return self.advertise.rstrip("/")
        host = "127.0.0.1" if self.host in ("0.0.0.0", "") else self.host
        if ":" in host:
            host = f"[{host}]"
        tls = self.http is not None and not issubclass(self.http, ProxyProtocol)
        return f"{'https' if tls else 'http'}://{host}:{self.port}"


def uvicorn_config(app: ASGIApp, *, verbose: bool = False,
                   http: type | None = None) -> uvicorn.Config:
    return uvicorn.Config(
        app,
        **({"http": http} if http is not None else {}),
        log_level="info" if verbose else "warning",
        lifespan="off",
        access_log=verbose,
        server_header=False,
        date_header=True,
        timeout_graceful_shutdown=2,
        log_config=None,
    )


def tls_reporter(tls: ServeTLS, pick: Callable[[dict[str, Any]], Component | None],
                 listener: str, port: int | None = None) -> Callable[[dict[str, Any]], None]:
    """What an HTTPS listener calls on a failed handshake: a warning in the serve log and a
    journal event of the component ``pick(info)`` names (a mock's own ``tls_failed`` hook
    knows which mock a name belongs to; the others get ``<component>.tls.handshake_failed``
    with entity ``<component>/tls_failures/<n>``)."""
    from mockyard_emulators.core.journal import entity_path

    def report(info: dict[str, Any]) -> None:
        info = {**info, "listener": listener}
        log.warning("TLS handshake failed", extra={k: info.get(k) for k in
                                                   ("listener", "sni", "reason", "client")})
        component = pick(info)
        if component is None:
            return
        hook = getattr(component, "tls_failed", None)
        if hook is not None:
            hook(info, port=port)
            return
        n = tls.number(component.name)
        component.ctx.sink.emit(f"{component.name}.tls.handshake_failed", info,
                                entity=entity_path(component.name, "tls_failures", n),
                                state=info)

    return report


def https_listener(tls: ServeTLS, name: str, app: ASGIApp, host: str, port: int,
                   pick: Callable[[dict[str, Any]], Component | None],
                   claimed_port: int | None = None) -> Listener:
    report = tls_reporter(tls, pick, f"{name}:https", claimed_port)
    return Listener(f"{name}:https", app, host, port,
                    http=tls.protocol(f"{name}:https", report))


def write_endpoints(path: Path | None, data: dict[str, Any]) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, path)


async def serve_listeners(
    listeners: Iterable[Listener],
    *,
    on_start: Callable[[], Awaitable[None]],
    on_stop: Callable[[], Awaitable[None]],
    after_listen: Callable[[], Awaitable[None]] | None = None,
    stop: asyncio.Event | None = None,
    verbose: bool = False,
) -> None:
    """Start, serve every listener until ``stop`` (or SIGTERM/SIGINT), then shut down."""
    listeners = list(listeners)
    stop = stop or asyncio.Event()
    loop = asyncio.get_running_loop()
    installed: list[int] = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
            installed.append(sig)
        except (NotImplementedError, RuntimeError, ValueError):  # not the main thread
            pass
    servers: list[_Server] = []
    tasks: list[asyncio.Task[None]] = []
    try:
        await on_start()
        for lst in listeners:
            server = _Server(uvicorn_config(lst.app, verbose=verbose, http=lst.http))
            servers.append(server)
            assert lst.sock is not None
            tasks.append(asyncio.create_task(server.serve(sockets=[lst.sock]),
                                             name=f"uvicorn-{lst.name}"))
        while not all(s.started for s in servers):
            if any(t.done() for t in tasks):
                raise RuntimeError("a server failed to start")
            await asyncio.sleep(0.01)
        for lst in listeners:
            log.info("listening", extra={"listener": lst.name, "url": lst.url})
        if after_listen is not None:
            await after_listen()
        stopper = asyncio.create_task(stop.wait())
        await asyncio.wait([stopper, *tasks], return_when=asyncio.FIRST_COMPLETED)
        stopper.cancel()
        log.info("shutting down")
    finally:
        for server in servers:
            server.should_exit = True
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await on_stop()
        finally:
            for sig in installed:
                loop.remove_signal_handler(sig)
            for lst in listeners:
                if lst.sock is not None:
                    lst.sock.close()
        log.info("stopped")


# ---------------------------------------------------------------------------------- options


@dataclass
class ControlOptions:
    state_dir: Path | None
    config_dir: Path | None
    journal: Path | None = None
    host: str = "127.0.0.1"
    port: int = DEFAULT_PORT_BASE
    expected: tuple[str, ...] = ()
    settle: float = DEFAULT_SETTLE
    config_poll: float = 1.0
    endpoints_file: Path | None = None
    verbose: bool = False


@dataclass
class ComponentOptions:
    name: str
    control_url: str
    config_dir: Path | None = None
    data_dir: Path | None = None
    mocks_dir: Path | None = None
    host: str = "127.0.0.1"
    port: int | None = None
    advertise_url: str | None = None
    config_poll: float = 1.0
    options: dict[str, Any] = field(default_factory=dict)
    drain_timeout: float = 5.0
    """On shutdown, how long the sink keeps trying to deliver queued events to control."""
    endpoints_file: Path | None = None
    verbose: bool = False
    https_port: int | None = None
    """Default: ``port + 100`` (0 when ``port`` is 0)."""
    ca_dir: Path | None = None
    """A provided CA (``ca.pem``, ``ca-key.pem``); default: created in ``<data>/../ca``."""


@dataclass
class AllOptions:
    config_dir: Path | None
    state_dir: Path | None
    mocks_dir: Path | None = None
    data_dir: Path | None = None
    journal: Path | None = None
    host: str = "127.0.0.1"
    port_base: int = DEFAULT_PORT_BASE
    single_port: bool = False
    components: tuple[str, ...] | None = None
    settle: float = DEFAULT_SETTLE
    config_poll: float = 1.0
    options: dict[str, Any] = field(default_factory=dict)
    endpoints_file: Path | None = None
    verbose: bool = False
    ca_dir: Path | None = None
    """A provided CA (``ca.pem``, ``ca-key.pem``); default: created in ``<data>/ca``."""
    proxy_port: int | None = None
    """Default: ``port_base + 99`` (7399; 0 when ``port_base`` is 0)."""
    standalone: bool = False
    """``mockyard ghes serve`` and ``mockyard spinnaker serve``: one emulator a person tries
    out. Its config may be missing or empty (it then starts with nothing in it), there may be
    no ``state_dir`` (``data_dir`` is then required), and without ``journal`` the journal stays
    in memory."""


def _runtime(journal: Path | None, state: Path | None, config: Path | None,
             poll: float) -> ControlRuntime:
    return ControlRuntime.create(journal_path=journal, state_dir=state, config_dir=config,
                                 config_poll=poll or None)


# ---------------------------------------------------------------------------------- control


async def run_control(opts: ControlOptions, *, stop: asyncio.Event | None = None) -> None:
    runtime = _runtime(opts.journal, opts.state_dir, opts.config_dir, opts.config_poll)
    directory = ComponentDirectory(opts.expected)
    orchestrator = ResetOrchestrator(runtime, directory, settle=opts.settle)
    info = ControlInfo("multi-process", opts.state_dir, opts.config_dir, opts.journal)
    app = build_control(runtime, directory, orchestrator, info)
    listener = Listener("control", app, opts.host, opts.port).bind()

    async def after_listen() -> None:
        write_endpoints(opts.endpoints_file, {
            "pid": os.getpid(), "mode": "control", "version": __version__,
            "control": listener.url, "components": {},
            "state_dir": str(opts.state_dir) if opts.state_dir else None,
            "config_dir": str(opts.config_dir) if opts.config_dir else None,
        })

    async def on_stop() -> None:
        await directory.aclose()
        await runtime.stop()

    await serve_listeners([listener], on_start=runtime.start, on_stop=on_stop,
                          after_listen=after_listen, stop=stop, verbose=opts.verbose)


# -------------------------------------------------------------------------------- component


def check_needs(spec: ComponentSpec, *, config: Path | None, data: Path | None,
                mocks: Path | None) -> list[str]:
    problems = []
    if "config" in spec.needs:
        if config is None:
            problems.append(f"{spec.name} needs --config")
        elif spec.config_sections and not (config / spec.config_sections[0]).exists():
            problems.append(f"{spec.name} needs {config / spec.config_sections[0]}")
    if "data" in spec.needs and data is None:
        problems.append(f"{spec.name} needs --data")
    if "mocks" in spec.needs and mocks is None:
        problems.append(f"{spec.name} needs --mocks")
    return problems


async def run_component(opts: ComponentOptions, *, stop: asyncio.Event | None = None) -> None:
    spec = component_spec(opts.name)
    problems = check_needs(spec, config=opts.config_dir, data=opts.data_dir,
                           mocks=opts.mocks_dir)
    if problems:
        raise ValueError("; ".join(problems))
    sink = HttpEventSink(opts.control_url.rstrip("/") + ADMIN_PREFIX, opts.name)
    data_dir = opts.data_dir or Path(".mockyard") / "data" / opts.name
    tls = ServeTLS(data_dir.parent / "ca", provided=opts.ca_dir, names=spec.hostnames)
    ctx = ComponentContext(
        name=opts.name,
        sink=sink,
        data_dir=data_dir,
        config_dir=opts.config_dir,
        mocks_dir=opts.mocks_dir,
        config_poll=opts.config_poll or None,
        options=opts.options,
    )
    component = spec.build(ctx)
    port = spec.default_port() if opts.port is None else opts.port
    app = wrap_component(component)
    listener = Listener(opts.name, app, opts.host, port, advertise=opts.advertise_url).bind()
    secure = https_listener(tls, opts.name, app, opts.host,
                            https_port(port) if opts.https_port is None else opts.https_port,
                            lambda info: component).bind()
    listeners = [listener, secure]
    if opts.name == "mocks":
        listeners += _claimed_tls_listeners(tls, component, app, opts.host, opts.mocks_dir)
    registrar = Registrar(
        opts.control_url, name=opts.name, url=listener.url,
        on_registered=lambda body: component.set_test(body.get("test")),
    )

    async def after_listen() -> None:
        registrar.start()
        write_endpoints(opts.endpoints_file, {
            "pid": os.getpid(), "mode": opts.name, "version": __version__,
            "control": opts.control_url, "components": {opts.name: listener.url},
            "https": {opts.name: secure.url}, **tls.endpoints(),
        })

    async def on_stop() -> None:
        await asyncio.to_thread(registrar.stop)
        try:
            await component.stop()
        finally:
            await asyncio.to_thread(sink.close, opts.drain_timeout)

    await serve_listeners(listeners, on_start=component.start, on_stop=on_stop,
                          after_listen=after_listen, stop=stop, verbose=opts.verbose)


def _claimed_tls_listeners(tls: ServeTLS, component: Component, app: ASGIApp, host: str,
                           mocks_dir: Path | None) -> list[Listener]:
    """The TLS ports mocks claim (``hostnames: [https://host:port]``), as in a cluster."""
    from mockyard.mocks.check import claimed_ports

    out = []
    for claimed in claimed_ports(mocks_dir, tls=True):
        try:
            out.append(https_listener(tls, f"mocks:{claimed}", app, host, claimed,
                                      lambda info: component, claimed).bind())
        except OSError as exc:
            log.warning("claimed mock TLS port not served", extra={"reason": str(exc)})
    return out


# -------------------------------------------------------------------------------------- all


def default_data_dir(state_dir: Path) -> Path:
    return state_dir.parent / "data"


Ready = Callable[[dict[str, Any], dict[str, Component]], None]
"""Called once everything listens: what the endpoints file holds, and the components."""


async def run_all(opts: AllOptions, *, stop: asyncio.Event | None = None,
                  ready: Ready | None = None) -> None:
    data_dir = opts.data_dir
    if data_dir is None:
        if opts.state_dir is None:
            raise ValueError("a data directory is needed without a state directory")
        data_dir = default_data_dir(opts.state_dir)
    journal = opts.journal or (None if opts.standalone else data_dir / "journal.jsonl")
    runtime = _runtime(journal, opts.state_dir, opts.config_dir, opts.config_poll)
    names = list(opts.components) if opts.components is not None else list(COMPONENTS)
    components: dict[str, Component] = {}
    for name in names:
        spec = component_spec(name)
        problems = [] if opts.standalone else check_needs(
            spec, config=opts.config_dir, data=data_dir, mocks=opts.mocks_dir)
        if problems:
            if opts.components is not None:  # asked for explicitly
                raise ValueError("; ".join(problems))
            log.warning("component skipped", extra={"component_name": name,
                                                    "reason": "; ".join(problems)})
            continue
        ctx = ComponentContext(
            name=name,
            sink=runtime.sink(name),
            data_dir=data_dir / name,
            config_dir=opts.config_dir,
            mocks_dir=opts.mocks_dir,
            test_id=lambda: runtime.journal.test,
            config_poll=opts.config_poll or None,
            options=opts.options,
        )
        components[name] = spec.build(ctx)
    directory = ComponentDirectory(tuple(components))
    orchestrator = ResetOrchestrator(runtime, directory, settle=opts.settle)
    info = ControlInfo("all", opts.state_dir, opts.config_dir, journal)
    control_app = build_control(runtime, directory, orchestrator, info)
    wrapped = {n: (c, wrap_component(c, top_level_health=not opts.single_port))
               for n, c in components.items()}
    tls = ServeTLS(data_dir / "ca", provided=opts.ca_dir,
                   names=[h for c in components for h in component_spec(c).hostnames])
    secure: dict[str, Listener] = {}
    if opts.single_port:
        app = single_port_app(control_app, wrapped)
        listeners = [Listener("all", app, opts.host, opts.port_base).bind()]
        urls = {n: listeners[0].url for n in components}
        twin = https_listener(tls, "all", app, opts.host, https_port(opts.port_base),
                              lambda info: _owner(components, info)).bind()
        secure = {n: twin for n in components}
        listeners.append(twin)
    else:
        def port(offset: int) -> int:
            return 0 if opts.port_base == 0 else opts.port_base + offset

        listeners = [Listener("control", control_app, opts.host, port(0)).bind()]
        for name, (_, app) in wrapped.items():
            listeners.append(Listener(name, app, opts.host,
                                      port(component_spec(name).port_offset)).bind())
        urls = {lst.name: lst.url for lst in listeners[1:]}
        for name, (component, app) in wrapped.items():
            secure[name] = https_listener(
                tls, name, app, opts.host, https_port(port(component_spec(name).port_offset)),
                lambda info, c=component: c).bind()
        listeners += secure.values()
    if "mocks" in wrapped:  # the ports mocks claim (`hostnames: [host:port]`), as in a cluster
        from mockyard.mocks.check import claimed_ports

        for claimed in claimed_ports(opts.mocks_dir):
            try:
                listeners.append(Listener(f"mocks:{claimed}", wrapped["mocks"][1], opts.host,
                                          claimed).bind())
            except OSError as exc:
                log.warning("claimed mock port not served", extra={"reason": str(exc)})
        listeners += _claimed_tls_listeners(tls, wrapped["mocks"][0], wrapped["mocks"][1],
                                            opts.host, opts.mocks_dir)
    proxy_port = opts.proxy_port if opts.proxy_port is not None else (
        0 if opts.port_base == 0 else opts.port_base + PROXY_PORT_OFFSET)
    proxy = proxy_listener(tls, proxy_router(wrapped), opts.host, proxy_port,
                           lambda info: _owner(components, info)).bind()
    listeners.append(proxy)
    info.tls = {"proxy": proxy.url, "https": {n: lst.url for n, lst in secure.items()},
                **tls.endpoints()}

    started: list[Component] = []

    async def on_start() -> None:
        await runtime.start()
        for component in components.values():
            await component.start()
            started.append(component)

    async def after_listen() -> None:
        for name, component in components.items():
            await directory.register(LocalHandle(component, urls[name]))
        endpoints = {
            "pid": os.getpid(), "mode": "all", "version": __version__,
            "control": listeners[0].url, "components": urls,
            "state_dir": str(opts.state_dir) if opts.state_dir else None,
            "config_dir": str(opts.config_dir) if opts.config_dir else None,
            "data_dir": str(data_dir), "single_port": opts.single_port,
            **info.tls,
        }
        write_endpoints(opts.endpoints_file, endpoints)
        if ready is not None:
            ready(endpoints, components)

    async def on_stop() -> None:
        try:
            for component in reversed(started):
                try:
                    await component.stop()
                except Exception:
                    log.exception("stopping a component failed")
        finally:
            await directory.aclose()
            await runtime.stop()

    await serve_listeners(listeners, on_start=on_start, on_stop=on_stop,
                          after_listen=after_listen, stop=stop, verbose=opts.verbose)


def _owner(components: dict[str, Component], info: dict[str, Any]) -> Component | None:
    """The component a failed handshake belongs to (single-port twin, proxy port): an
    emulator whose hostnames include the SNI name (else the CONNECT target), else mocks (it
    records names nobody claims), else the first."""
    host = target_host(info)
    for name, component in components.items():
        if name != "mocks" and host and host in component.hostnames():
            return component
    return components.get("mocks") or next(iter(components.values()), None)


def proxy_router(wrapped: dict[str, tuple[Component, ASGIApp]]) -> ASGIApp:
    """The proxy port's app: by ``Host``, an emulator that claims the name (GHES: ``ghes`` and
    its enterprise hostname; Spinnaker: ``spinnaker``, ``gate``), else the mocks app, which
    answers its mocks' hostnames and records every other name as ``_unclaimed`` with the 501.
    Nothing is forwarded anywhere."""
    from starlette.responses import JSONResponse

    from mockyard.mocks.spec import normalize_host

    fallback = wrapped["mocks"][1] if "mocks" in wrapped else None

    async def route(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        host = normalize_host(dict(scope.get("headers") or []).get(b"host", b"")
                              .decode("latin-1"))
        for name, (component, app) in wrapped.items():
            if name != "mocks" and host in component.hostnames():
                await app(scope, receive, send)
                return
        if fallback is None:
            await JSONResponse({"error": f"mockyard: no component claims host {host!r} and no "
                                         "mocks run here (nothing is forwarded)"},
                               status_code=502)(scope, receive, send)
            return
        await fallback(scope, receive, send)

    return absolute_form(route)


def proxy_listener(tls: ServeTLS, app: ASGIApp, host: str, port: int,
                   pick: Callable[[dict[str, Any]], Component | None],
                   name: str = "proxy") -> Listener:
    """The proxy port: ``HTTPS_PROXY``/``HTTP_PROXY`` for an application on this machine
    (serve/tls.py :class:`~mockyard.serve.tls.ProxyProtocol`)."""
    report = tls_reporter(tls, pick, name)
    return Listener(name, app, host, port, http=tls.proxy(name, report))
