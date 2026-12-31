"""``mockyard serve control|ghes|mocks|all`` (also ``python -m mockyard.serve ...``).

See ``docs/serve.md`` for the process model, ports and endpoints.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from collections.abc import Coroutine, Mapping, Sequence
from pathlib import Path
from typing import Any

from mockyard.core.errors import MockyardError
from mockyard.serve.components import COMPONENTS, DEFAULT_PORT_BASE
from mockyard.serve.control import DEFAULT_SETTLE
from mockyard.serve.logs import setup_logging
from mockyard.serve.supervisor import (
    AllOptions,
    ComponentOptions,
    ControlOptions,
    Ready,
    run_all,
    run_component,
    run_control,
)


def _path(value: str | None) -> Path | None:
    return Path(value).resolve() if value else None


def _names(value: str | None) -> tuple[str, ...]:
    return tuple(n.strip() for n in (value or "").split(",") if n.strip())


def cmd_control(args: argparse.Namespace) -> int:
    setup_logging("control", verbose=args.verbose)
    opts = ControlOptions(
        state_dir=_path(args.state), config_dir=_path(args.config), journal=_path(args.journal),
        host=args.host, port=args.port, expected=_names(args.expect), settle=args.settle,
        config_poll=args.config_poll, endpoints_file=_path(args.endpoints_file),
        verbose=args.verbose,
    )
    asyncio.run(run_control(opts))
    return 0


def cmd_component(args: argparse.Namespace) -> int:
    setup_logging(args.component, verbose=args.verbose)
    options: dict[str, Any] = {}
    if getattr(args, "reload_interval", None) is not None:
        options["reload_interval"] = args.reload_interval
    opts = ComponentOptions(
        name=args.component, control_url=args.control, config_dir=_path(args.config),
        data_dir=_path(args.data), mocks_dir=_path(args.mocks), host=args.host, port=args.port,
        advertise_url=args.advertise_url, config_poll=args.config_poll, options=options,
        drain_timeout=args.drain_timeout, https_port=args.https_port, ca_dir=_path(args.ca_dir),
        endpoints_file=_path(args.endpoints_file), verbose=args.verbose,
    )
    return _run(run_component(opts))


def cmd_all(args: argparse.Namespace) -> int:
    setup_logging("all", verbose=args.verbose)
    opts = AllOptions(
        config_dir=_path(args.config) or Path("config").resolve(),
        state_dir=_path(args.state) or Path("state").resolve(),
        mocks_dir=_path(args.mocks), data_dir=_path(args.data), journal=_path(args.journal),
        host=args.host, port_base=args.port_base, single_port=args.single_port,
        components=_names(args.components) or None, settle=args.settle,
        config_poll=args.config_poll, options={"reload_interval": args.reload_interval},
        ca_dir=_path(args.ca_dir), proxy_port=args.proxy_port,
        endpoints_file=_path(args.endpoints_file),
        verbose=args.verbose,
    )
    return _run(run_all(opts))


def _run(serving: Coroutine[Any, Any, None]) -> int:
    """Until SIGTERM; a start that fails (a port in use included) is one line and exit 2."""
    try:
        asyncio.run(serving)
    except (ValueError, OSError, MockyardError) as exc:
        _error(exc)
        return 2
    return 0


def serve_standalone(name: str, args: argparse.Namespace, *, ready: Ready,
                     options: Mapping[str, Any] | None = None) -> int:
    """``mockyard <emulator> serve``: what ``serve all --single-port`` runs, for one emulator
    (HTTPS on ``--port`` + 100, the proxy on + 99, config changes applied), with plain logs."""
    _no_proxy_for_loopback()
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING)
    return _run(run_all(AllOptions(
        config_dir=_path(args.config), state_dir=_path(args.state), data_dir=_path(args.data),
        journal=_path(args.journal), host=args.host, port_base=args.port, single_port=True,
        components=(name,), options=dict(options or {}), verbose=args.verbose, standalone=True,
    ), ready=ready))


def _served(args: argparse.Namespace) -> Any:
    from mockyard.serve.localenv import discover

    return discover(control=args.control, url=args.url, endpoints_file=_path(args.endpoints_file))


def cmd_env(args: argparse.Namespace) -> int:
    """``serve env``: the export lines (or JSON) that ``serve exec`` would set."""
    import json
    import shlex

    from mockyard.serve.localenv import app_env

    try:
        env = app_env(_served(args), dict(os.environ), java=args.java)
    except MockyardError as exc:
        _error(exc)
        return 3
    if args.json:
        print(json.dumps(env, indent=2))
    else:
        for key, value in env.items():
            print(f"export {key}={shlex.quote(value)}")
    return 0


def cmd_exec(args: argparse.Namespace) -> int:
    """``serve exec -- <cmd>``: replace this process with ``cmd`` in the extended environment
    (its signals and exit code are the command's own)."""
    from mockyard.serve.localenv import app_env

    command = list(args.argv)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        print("error: serve exec needs a command: mockyard serve exec -- <cmd> [args...]",
              file=sys.stderr)
        return 2
    try:
        env = {**os.environ, **app_env(_served(args), dict(os.environ), java=args.java)}
    except MockyardError as exc:
        _error(exc)
        return 3
    try:
        os.execvpe(command[0], command, env)
    except OSError as exc:
        print(f"error: cannot run {command[0]!r}: {exc}", file=sys.stderr)
        return 127
    return 0  # pragma: no cover - execvpe does not return


def _discovery(p: argparse.ArgumentParser) -> None:
    p.add_argument("--control", help="control URL of a `serve all` (default: "
                                     "$MOCKYARD_CONTROL_URL or http://127.0.0.1:7300)")
    p.add_argument("--url", help="a `mockyard mock run` host instead (e.g. http://127.0.0.1:8089)")
    p.add_argument("--endpoints-file", help="read the serve's endpoints file instead")
    p.add_argument("--java", action="store_true",
                   help="also JAVA_TOOL_OPTIONS: proxy properties and a PKCS12 trust store "
                        "made of the JDK's own CAs plus the environment CA")


def _error(exc: Exception) -> None:
    print(f"error: {exc}", file=sys.stderr)
    hint = getattr(exc, "hint", None)
    if hint:
        print(f"hint: {hint}", file=sys.stderr)


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--host", default="127.0.0.1", help="bind address (in a pod: 0.0.0.0)")
    p.add_argument("--config-poll", type=float, default=1.0,
                   help="seconds between config reconcile polls (0: only on request)")
    p.add_argument("--endpoints-file", help="write the actual URLs here (JSON) once listening")
    p.add_argument("-v", "--verbose", action="store_true")


def _ca_dir(p: argparse.ArgumentParser, default: str) -> None:
    p.add_argument("--ca-dir", help="use this CA for HTTPS (a directory with ca.pem and "
                                    f"ca-key.pem; default: one created in {default} and reused)")


def _add_commands(sub: Any) -> None:
    p = sub.add_parser("control", help="journal, projector, admin API, reset orchestration")
    p.add_argument("--state", required=True, help="state/ directory to project into")
    p.add_argument("--config", required=True, help="config/ directory")
    p.add_argument("--journal", help="append-only journal file (default: in memory)")
    p.add_argument("--port", type=int, default=DEFAULT_PORT_BASE)
    p.add_argument("--expect", help="comma-separated components that must register "
                                    "(health and reset fail until they do)")
    p.add_argument("--settle", type=float, default=DEFAULT_SETTLE,
                   help="reset: seconds the journal must be quiet")
    _common(p)
    p.set_defaults(serve_func=cmd_control)

    for name, spec in COMPONENTS.items():
        p = sub.add_parser(name, help=f"the {name} component (reports to control over HTTP)")
        p.add_argument("--control", default=f"http://127.0.0.1:{DEFAULT_PORT_BASE}",
                       help="control base URL")
        p.add_argument("--config", help="config/ directory")
        p.add_argument("--data", help="private data directory (pod-local; may be wiped)")
        p.add_argument("--mocks", "--dir", dest="mocks", help="mocks directory")
        p.add_argument("--port", type=int, default=spec.default_port())
        p.add_argument("--https-port", type=int, default=None,
                       help="HTTPS port (default: --port + 100; 0 when --port is 0)")
        _ca_dir(p, "<data>/../ca")
        p.add_argument("--advertise-url", help="URL control uses to reach this process "
                                               "(default http://127.0.0.1:<port>)")
        p.add_argument("--drain-timeout", type=float, default=5.0,
                       help="on SIGTERM, seconds to keep delivering queued events to control")
        if name == "mocks":
            p.add_argument("--reload-interval", type=float, default=1.0,
                           help="seconds between mock folder polls (0: off)")
        _common(p)
        p.set_defaults(serve_func=cmd_component, component=name)

    p = sub.add_parser("env", help="print the variables that make an application on this "
                                   "machine reach the running serve by real hostnames")
    _discovery(p)
    p.add_argument("--json", action="store_true", help="a JSON object instead of export lines")
    p.set_defaults(serve_func=cmd_env)

    p = sub.add_parser("exec", help="run a command with those variables (recommended: "
                                    "mockyard serve exec -- python app.py)")
    _discovery(p)
    p.add_argument("argv", nargs=argparse.REMAINDER, metavar="-- command",
                   help="the command and its arguments")
    p.set_defaults(serve_func=cmd_exec)

    p = sub.add_parser("all", help="control and every component in one process")
    p.add_argument("--config", required=True, help="config/ directory")
    p.add_argument("--state", required=True, help="state/ directory")
    p.add_argument("--mocks", help="mocks directory")
    p.add_argument("--data", help="private data directory (default: <state>/../data)")
    p.add_argument("--journal", help="journal file (default: <data>/journal.jsonl)")
    p.add_argument("--port-base", type=int, default=DEFAULT_PORT_BASE,
                   help="control on this port, components on base+offset (0: free ports)")
    p.add_argument("--single-port", action="store_true",
                   help="everything on --port-base (HTTPS on --port-base + 100), routed by path "
                        "prefix and Host")
    _ca_dir(p, "<data>/ca")
    p.add_argument("--proxy-port", type=int, default=None,
                   help="the proxy port for applications on this machine (HTTPS_PROXY; default "
                        "--port-base + 99, 7399; 0 with --port-base 0); nothing is forwarded "
                        "out: every host is answered here (docs/tls.md)")
    p.add_argument("--components", help=f"subset of {','.join(COMPONENTS)} (default: all "
                                        "whose inputs exist)")
    p.add_argument("--settle", type=float, default=DEFAULT_SETTLE)
    p.add_argument("--reload-interval", type=float, default=1.0)
    _common(p)
    p.set_defaults(serve_func=cmd_all)


def register(subparsers: Any) -> argparse.ArgumentParser:
    """Add ``serve`` with its subcommands to an argparse subparsers object."""
    parser = subparsers.add_parser("serve", help="run the emulator processes")
    _add_commands(parser.add_subparsers(dest="serve_command", required=True, metavar="process"))
    parser.set_defaults(func=dispatch)
    return parser


def _no_proxy_for_loopback() -> None:
    """Add the loopback hosts to this process's ``NO_PROXY``/``no_proxy`` before any client
    exists: httpx (GHES webhook delivery, a mock's proxy, ...) would otherwise send
    calls to receivers and processes on this machine to a proxy set in the shell. Other hosts
    keep the proxy."""
    for name in ("NO_PROXY", "no_proxy"):
        hosts = [h.strip() for h in os.environ.get(name, "").split(",") if h.strip()]
        os.environ[name] = ",".join(hosts + [h for h in ("127.0.0.1", "localhost", "::1")
                                             if h not in hosts])


def dispatch(args: argparse.Namespace) -> int:
    _no_proxy_for_loopback()
    return int(args.serve_func(args))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mockyard serve", description=__doc__.splitlines()[0])
    _add_commands(parser.add_subparsers(dest="serve_command", required=True, metavar="process"))
    return dispatch(parser.parse_args(argv))
