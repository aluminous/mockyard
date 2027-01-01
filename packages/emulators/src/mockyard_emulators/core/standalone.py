"""One emulator alone: its API at ``/``, the admin API (events, entities) at ``/__admin``.

``mockyard ghes serve`` and ``mockyard spinnaker serve`` run the same component and add HTTPS
and a proxy port.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
import socket
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import uvicorn

from mockyard_emulators.core.admin import create_admin_app
from mockyard_emulators.core.app import ControlRuntime, beside_admin
from mockyard_emulators.core.component import Component, ComponentContext
from mockyard_emulators.core.errors import MockyardError
from mockyard_emulators.core.http import no_proxy_for_loopback


class _Server(uvicorn.Server):
    """Leaves the signals to :func:`_run`, so the component is stopped before the process."""

    def capture_signals(self) -> contextlib.AbstractContextManager[None]:
        return contextlib.nullcontext()


def serve(name: str, build: Callable[[ComponentContext], Component], args: argparse.Namespace, *,
          ready: Callable[[str, Component], None],
          options: Mapping[str, Any] | None = None) -> int:
    """Until SIGTERM or SIGINT; ``ready(url, component)`` is called once it listens. A start
    that fails (a port in use included) is one line and exit 2."""
    no_proxy_for_loopback()
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING)
    try:
        asyncio.run(_run(name, build, args, ready, dict(options or {})))
    except (ValueError, OSError, MockyardError) as exc:
        hint = getattr(exc, "hint", None)
        print(f"error: {exc}" + (f"\nhint: {hint}" if hint else ""), file=sys.stderr)
        return 2
    return 0


async def _run(name: str, build: Callable[[ComponentContext], Component],
               args: argparse.Namespace, ready: Callable[[str, Component], None],
               options: dict[str, Any]) -> None:
    runtime = ControlRuntime.create(journal_path=args.journal, state_dir=args.state)
    component = build(ComponentContext(
        name=name, sink=runtime.sink(name), data_dir=Path(args.data).resolve() / name,
        config_dir=Path(args.config).resolve() if args.config else None, options=options))
    app = beside_admin(create_admin_app(runtime.journal, runtime.store,
                                        projector=runtime.projector,
                                        health={name: component.health}), component.app)
    with socket.socket(socket.AF_INET6 if ":" in args.host else socket.AF_INET) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((args.host, args.port))
        except OSError as exc:
            raise OSError(f"cannot listen on {args.host}:{args.port}: {exc}") from exc
        server = _Server(uvicorn.Config(
            app, log_level="info" if args.verbose else "warning", access_log=args.verbose,
            lifespan="off", server_header=False, timeout_graceful_shutdown=2, log_config=None))
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, setattr, server, "should_exit", True)
        await runtime.start()
        try:
            await component.start()
            try:
                serving = asyncio.create_task(server.serve(sockets=[sock]))
                while not (server.started or serving.done()):
                    await asyncio.sleep(0.01)
                if server.started:
                    host = f"[{args.host}]" if ":" in args.host else args.host
                    ready(f"http://{host}:{sock.getsockname()[1]}", component)
                await serving
            finally:
                await component.stop()
        finally:
            await runtime.stop()
