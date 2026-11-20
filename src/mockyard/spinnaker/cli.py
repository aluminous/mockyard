"""``mockyard spinnaker check|serve``.

    mockyard spinnaker check template.json [--json] [--config config]
    mockyard spinnaker serve --config config [--port 8084] [--scale 0.1] [--state dir]

``x509 init|issue`` writes test certificates for Gate's x509 port.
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
    accounts = None
    if args.config:
        cfg = SpinnakerConfig.load(Path(args.config))
        load_plugins(cfg.plugin_dir, registry)
        accounts = cfg.accounts
    report = check_document(doc, registry, Expressions(), accounts=accounts)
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
    from mockyard.spinnaker.auth import start_listener, stop_listener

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
            url = await start_listener(emulator)
            if url:
                print(f"Gate x509 API port on {url}", file=sys.stderr)
            await send({"type": "lifespan.startup.complete"})
            message = await receive()
            del message
            await stop_listener(emulator)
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


AUTH_EXAMPLE = "auth.yaml.example"
AUTH_EXAMPLE_TEXT = """\
# Copy to config/spinnaker/auth.yaml (docs/spinnaker.md, "Authentication and authorization").
# role_oid: Gate takes roles from a client certificate only when x509.role-oid is set (unset
# by default); `mockyard spinnaker x509 issue --roles` writes them under this OID.
x509:
  port: 8085
  role_oid: 1.2.840.10070.8.1
users: []                      # {name, roles} adds roles to a certificate user
"""


def _x509_dir(config: str) -> Path:
    """``x509.dir`` of ``auth.yaml`` (default ``config/spinnaker/x509``)."""
    from mockyard.spinnaker.auth import AuthConfig

    root = Path(config) / "spinnaker"
    cfg = AuthConfig.load(root / "auth.yaml")
    return cfg.x509.dir if cfg.x509 is not None else root / "x509"


def cmd_x509(args: argparse.Namespace) -> int:
    from mockyard.spinnaker import x509

    try:
        ca_dir = _x509_dir(args.config)
        if args.x509_command == "init":
            paths = x509.init_ca(ca_dir, sans=args.san or (), force=args.force)
            example = ca_dir / AUTH_EXAMPLE
            example.write_text(AUTH_EXAMPLE_TEXT)
            for p in [*paths.values(), example]:
                print(p)
            return 0
        from mockyard.spinnaker.auth import AuthConfig

        auth_yaml = Path(args.config) / "spinnaker" / "auth.yaml"
        auth = AuthConfig.load(auth_yaml)
        configured = auth.x509.role_oid if auth.x509 else None
        oid = args.role_oid or configured or x509.DEFAULT_ROLE_OID
        roles = [r for r in (args.roles or "").split(",") if r]
        cert = x509.issue(ca_dir, args.user, Path(args.out), roles=roles, role_oid=oid)
        print(f"cert {cert.cert}\nkey  {cert.key}\nca   {cert.ca}")
        if roles and configured != oid:
            # Gate reads roles from a certificate only with x509.role-oid set (unset by
            # default; docs/FIDELITY.md, "x509 identity")
            print(f"warning: {auth_yaml} does not set x509.role_oid"
                  f"{'' if configured is None else f' to {oid} (it is {configured})'}: "
                  f"Gate ignores the roles {roles} in this certificate. Add under x509: "
                  f"`role_oid: {oid}` (example: {ca_dir / AUTH_EXAMPLE})", file=sys.stderr)
        return 0
    except (x509.X509Error, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _add_commands(sub: Any) -> None:
    p = sub.add_parser("x509", help="test CA and client certificates for Gate's x509 port")
    x = p.add_subparsers(dest="x509_command", required=True, metavar="command")
    q = x.add_parser("init", help="write the test CA and server certificate into "
                                  "config/spinnaker/x509/ (auth.yaml x509.dir)")
    q.add_argument("--config", required=True, help="config dir containing spinnaker/")
    q.add_argument("--san", action="append", help="extra server name (repeatable)")
    q.add_argument("--force", action="store_true", help="replace existing files")
    q.set_defaults(spinnaker_func=cmd_x509)
    q = x.add_parser("issue", help="a client certificate for a user, signed by the test CA")
    q.add_argument("user", help="e-mail address (becomes the e-mail SAN) or a name (CN)")
    q.add_argument("--config", required=True, help="config dir containing spinnaker/")
    q.add_argument("--out", required=True, help="directory for <user>.pem, -key.pem, ca.pem")
    q.add_argument("--roles", help="comma-separated roles for the role OID extension")
    q.add_argument("--role-oid", help="default: auth.yaml x509.role_oid, else "
                                      "1.2.840.10070.8.1")
    q.set_defaults(spinnaker_func=cmd_x509)
    p = sub.add_parser("check", help="compatibility report for a v2 template or pipeline JSON")
    p.add_argument("file")
    p.add_argument("--json", action="store_true", help="machine-readable report")
    p.add_argument("--config", help="config dir (loads config/spinnaker/plugins, checks the "
                                    "artifact accounts the pipeline names)")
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
    parser = subparsers.add_parser("spinnaker", help="Spinnaker emulator: check, serve, x509")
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
