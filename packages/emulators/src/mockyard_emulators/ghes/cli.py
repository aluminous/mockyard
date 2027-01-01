"""``python -m mockyard_emulators ghes serve``: run the emulator locally.

    python -m mockyard_emulators ghes serve --config config --data .mockyard/ghes-data \
        --port 8088 --state .mockyard/ghes-state

Serves the emulator at ``/`` and the admin API (journal, entities) at ``/__admin``
(:mod:`mockyard_emulators.core.standalone`). ``mockyard ghes serve`` adds HTTPS and a proxy port.
:func:`build_local_app` and :class:`BackgroundGhes` serve an emulator inside a test's process.
"""

from __future__ import annotations

import argparse
import contextlib
import sys
import threading
import time
from collections.abc import AsyncIterator
from typing import Any

import uvicorn
from starlette.types import Receive, Scope, Send

from mockyard_emulators.core.admin import create_admin_app
from mockyard_emulators.core.app import ControlRuntime, beside_admin, free_port
from mockyard_emulators.ghes.app import GhesEmulator


def build_local_app(runtime: ControlRuntime, emulator: GhesEmulator) -> Any:
    """Emulator at ``/`` plus the runtime admin API at ``/__admin``; one lifespan for both."""
    admin = create_admin_app(
        runtime.journal,
        runtime.store,
        projector=runtime.projector,
        config=runtime.config,
        health={"ghes": emulator.sink.stats},
    )
    http = beside_admin(admin, emulator.app)

    @contextlib.asynccontextmanager
    async def lifespan() -> AsyncIterator[None]:
        await runtime.start()
        try:
            await emulator.start()
            yield
        finally:
            await runtime.stop()

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            message = await receive()
            assert message["type"] == "lifespan.startup"
            ctx = lifespan()
            try:
                await ctx.__aenter__()
            except Exception as exc:
                await send({"type": "lifespan.startup.failed", "message": str(exc)})
                return
            await send({"type": "lifespan.startup.complete"})
            message = await receive()
            await ctx.__aexit__(None, None, None)
            await send({"type": "lifespan.shutdown.complete"})
            return
        await http(scope, receive, send)

    return app


def cmd_serve(args: argparse.Namespace) -> int:
    from mockyard_emulators.core.standalone import serve
    from mockyard_emulators.ghes.component import GhesComponent

    return serve("ghes", GhesComponent.build, args, ready=announce)


def announce(where: str, component: Any) -> None:
    """Say on stderr that it listens (``where``: its URLs)."""
    print(f"GHES emulator on {where}: REST /api/v3, git /<owner>/<repo>.git, admin /__ghes, "
          "journal /__admin", file=sys.stderr)


def uvicorn_config(app: Any, host: str, port: int, *, verbose: bool = False) -> uvicorn.Config:
    """How the emulator is served: uvicorn's own ``server``/``date`` headers are off (the
    emulator sends ``Server: GitHub.com``)."""
    return uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="info" if verbose else "warning",
        lifespan="on",
        server_header=False,
        date_header=True,
        timeout_graceful_shutdown=2,
    )


class BackgroundGhes:
    """Serve an ASGI app (the emulator) with :func:`uvicorn_config` on a thread."""

    def __init__(self, app: Any, host: str = "127.0.0.1", port: int | None = None) -> None:
        self.host = host
        self.port = port or free_port(host)
        self._server = uvicorn.Server(uvicorn_config(app, host, self.port))
        self._thread = threading.Thread(target=self._server.run, name="ghes", daemon=True)

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def __enter__(self) -> BackgroundGhes:
        self._thread.start()
        deadline = time.monotonic() + 15
        while not self._server.started:
            if not self._thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("GHES emulator did not start")
            time.sleep(0.005)
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.should_exit = True
        self._thread.join(10)


def _add_commands(sub: Any, serve: Any = cmd_serve) -> None:
    p = sub.add_parser("serve", help="serve the GHES emulator locally")
    p.add_argument("--config", default="config", help="config dir with ghes.yaml and ghes/")
    p.add_argument("--data", default=".mockyard/ghes-data", 
                   help="bare repositories (ghes/, wiped on start); `mockyard ghes serve` also "
                        "keeps its HTTPS CA there (ca/)")
    p.add_argument("--port", type=int, default=8088,
                   help="0: a free port. `mockyard ghes serve` also has HTTPS on this + 100 and "
                        "the proxy port on + 99")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--state", help="project the journal into this state directory")
    p.add_argument("--journal", help="append-only journal file (default: in memory)")
    p.add_argument("-v", "--verbose", action="store_true")
    p.set_defaults(ghes_func=serve)


def register(subparsers: Any, serve: Any = cmd_serve) -> argparse.ArgumentParser:
    """Add ``ghes`` with its subcommands to an argparse subparsers object; ``serve`` runs
    ``ghes serve``."""
    parser = subparsers.add_parser("ghes", help="GitHub Enterprise Server emulator")
    _add_commands(parser.add_subparsers(dest="ghes_command", required=True, metavar="command"),
                  serve)
    parser.set_defaults(func=dispatch)
    return parser


def dispatch(args: argparse.Namespace) -> int:
    return int(args.ghes_func(args))
