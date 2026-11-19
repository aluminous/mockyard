"""``mockyard spinnaker check|serve``.

    mockyard spinnaker check template.json [--json] [--config config]
    mockyard spinnaker serve --config config [--port 8084] [--scale 0.1] [--state dir]

``check`` prints the compatibility report (exit 0 when fully supported, 1 when not or when
real Spinnaker would fail the pipeline at runtime (``WILL FAIL`` lines), 2 for
bad input). ``serve`` runs the emulator standalone with an in-process journal; Gate at ``/``,
the emulator admin API at ``/__spinnaker``, the journal at ``/__admin``.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any


def cmd_check(args: argparse.Namespace) -> int:
    from mockyard.spinnaker.compat import check_document
    from mockyard.spinnaker.config import SpinnakerConfig
    from mockyard.spinnaker.expressions import Expressions
    from mockyard.spinnaker.plugins import load_plugins
    from mockyard.spinnaker.stages import builtin_registry

    path = Path(args.file)
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        print(f"error: {path}: {exc}", file=sys.stderr)
        return 2
    if not isinstance(doc, dict):
        print(f"error: {path}: expected a JSON object", file=sys.stderr)
        return 2
    registry = builtin_registry()
    if args.config:
        cfg = SpinnakerConfig.load(Path(args.config))
        load_plugins(cfg.plugin_dir, registry)
    report = check_document(doc, registry, Expressions())
    if args.json:
        print(json.dumps(report.to_json(), indent=2))
    else:
        print(report.text())
    return 0 if report.supported and not report.failures else 1


def cmd_serve(args: argparse.Namespace) -> int:
    import logging

    import uvicorn

    from mockyard.ghes.cli import uvicorn_config
    from mockyard.runtime.admin import create_admin_app
    from mockyard.runtime.app import ADMIN_PREFIX, ControlRuntime
    from mockyard.spinnaker.app import SpinnakerEmulator

    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING)
    runtime = ControlRuntime.create(journal_path=args.journal,
                                    state_dir=Path(args.state) if args.state else None)
    emulator = SpinnakerEmulator(runtime.sink("spinnaker"), config_dir=args.config,
                                 scale=args.scale)
    admin = create_admin_app(runtime.journal, runtime.store, projector=runtime.projector,
                             config=runtime.config, health={"spinnaker": emulator.sink.stats})

    async def app(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            message = await receive()
            await runtime.start()
            await emulator.start()
            await send({"type": "lifespan.startup.complete"})
            message = await receive()
            del message
            await emulator.stop()
            await runtime.stop()
            await send({"type": "lifespan.shutdown.complete"})
            return
        path = scope.get("path", "")
        if path == ADMIN_PREFIX or path.startswith(ADMIN_PREFIX + "/"):
            child = dict(scope)
            child["root_path"] = scope.get("root_path", "") + ADMIN_PREFIX
            child["path"] = path[len(ADMIN_PREFIX):] or "/"
            await admin(child, receive, send)
            return
        await emulator(scope, receive, send)

    print(f"Spinnaker emulator on http://{args.host}:{args.port} (Gate /, admin /__spinnaker, "
          "journal /__admin)", file=sys.stderr)
    uvicorn.Server(uvicorn_config(app, args.host, args.port, verbose=args.verbose)).run()
    return 0


def _add_commands(sub: Any) -> None:
    p = sub.add_parser("check", help="compatibility report for a v2 template or pipeline JSON")
    p.add_argument("file")
    p.add_argument("--json", action="store_true", help="machine-readable report")
    p.add_argument("--config", help="config dir (loads config/spinnaker/plugins)")
    p.set_defaults(spinnaker_func=cmd_check)
    p = sub.add_parser("serve", help="serve the Spinnaker emulator standalone")
    p.add_argument("--config", help="config dir containing spinnaker/")
    p.add_argument("--port", type=int, default=8084)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--scale", type=float, help="timing scale (overrides spinnaker.yaml)")
    p.add_argument("--state", help="project the journal into this state directory")
    p.add_argument("--journal", help="append-only journal file (default: in memory)")
    p.add_argument("-v", "--verbose", action="store_true")
    p.set_defaults(spinnaker_func=cmd_serve)


def register(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser("spinnaker", help="Spinnaker emulator: check, serve")
    _add_commands(parser.add_subparsers(dest="spinnaker_command", required=True,
                                        metavar="command"))
    parser.set_defaults(func=dispatch)
    return parser


def dispatch(args: argparse.Namespace) -> int:
    return int(args.spinnaker_func(args))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mockyard spinnaker")
    _add_commands(parser.add_subparsers(dest="spinnaker_command", required=True,
                                        metavar="command"))
    return dispatch(parser.parse_args(argv))
