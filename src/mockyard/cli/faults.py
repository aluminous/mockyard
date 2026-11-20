"""``mockyard fault add|list|clear <service>`` and ``mockyard calls <service>``.

One CLI for every service: ``ghes``, ``spinnaker`` (or ``gate``), or a project mock's name.
The service is found through control (``--control``, default ``$MOCKYARD_CONTROL_URL`` or
``http://127.0.0.1:7300``: a ``mockyard serve all`` or a forwarded environment), reached
directly at ``--url`` (the service's base URL, e.g. a ``mockyard mock run`` host), or in the
environment of ``-f <topology>`` through a port-forward opened for the command (also when no
control answers and ``./mockyard.yaml`` exists).
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any

import httpx

from mockyard.core.errors import MockyardError
from mockyard.core.http import trust_env
from mockyard.runtime.service import FaultsClient

DEFAULT_CONTROL = "http://127.0.0.1:7300"
EMULATORS = {"ghes": ("ghes", "/__ghes"), "spinnaker": ("spinnaker", "/__spinnaker"),
             "gate": ("spinnaker", "/__spinnaker")}


def _environment_forward(args: argparse.Namespace, component: str) -> tuple[str, Any]:
    """A short-lived port-forward to the environment's emulator Pod (`-f`): the component's
    URL and the forward (stop it when done)."""
    from mockyard.cluster import Environment
    from mockyard.cluster.emulators import DEPLOYMENT, NAMESPACE
    from mockyard.core.portforward import PortForward, PortForwardError
    from mockyard.serve.components import component_spec

    env = Environment.load(args.file, workspace=args.workspace)
    if not env.emulators_enabled:
        raise MockyardError(f"environment {env.name!r} runs no emulators",
                            hint=f"`mockyard status -f {args.file}`")
    port = component_spec(component).default_port()
    fwd = PortForward(env.hub.kubeconfig, NAMESPACE, f"deployment/{DEPLOYMENT}", [port],
                      same_ports=False)
    try:
        fwd.start(timeout=30)
    except PortForwardError as exc:
        raise MockyardError(f"environment {env.name!r}: {exc}",
                            hint=f"is it up? `mockyard status -f {args.file}`") from None
    return fwd.url(port), fwd


def _client(args: argparse.Namespace) -> tuple[FaultsClient, httpx.Client]:
    component, prefix = EMULATORS.get(args.service, ("mocks", "/__mocks"))
    url = args.url
    args.forward = None
    explicit = args.control or os.environ.get("MOCKYARD_CONTROL_URL")
    if url is None and args.file is not None and not explicit:
        url, args.forward = _environment_forward(args, component)
    if url is None:
        from mockyard.cluster.topology import DEFAULT_TOPOLOGY_FILE
        from mockyard.testing.backend import BackendError, endpoints_from_control

        control = explicit or DEFAULT_CONTROL
        try:
            url = endpoints_from_control(control).component(component)
        except BackendError as exc:
            if not explicit and Path(DEFAULT_TOPOLOGY_FILE).is_file():
                # no local control: the environment of ./mockyard.yaml, through a forward
                args.file = Path(DEFAULT_TOPOLOGY_FILE)
                url, args.forward = _environment_forward(args, component)
            else:
                raise MockyardError(str(exc), hint="for an environment (`mockyard up`) pass "
                                    "-f <topology>; else --url <the service's base URL> or "
                                    "--control <control URL>") from None
    http = httpx.Client(base_url=url.rstrip("/"), timeout=30, trust_env=trust_env(url))
    if component == "mocks":
        return FaultsClient(http, prefix, args.service, service_key="mock"), http
    return FaultsClient(http, prefix), http


def _close(args: argparse.Namespace) -> None:
    if getattr(args, "forward", None) is not None:
        args.forward.stop()


def _pairs(values: list[str], what: str) -> dict[str, str] | None:
    out = {}
    for item in values:
        name, eq, value = item.partition("=")
        if not eq or not name:
            raise MockyardError(f"{what} {item!r} is not NAME=VALUE")
        out[name] = value
    return out or None


def _body(text: str | None) -> Any:
    if text is None:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return text


def _line(fault: dict[str, Any]) -> str:
    what = f"{fault.get('method') or '*'} {fault.get('path') or '*'}"
    extra = [f"{k}={fault[k]}" for k in ("status", "preset", "delay_ms", "delay_after_ms",
                                         "slow_body_ms", "times", "probability")
             if fault.get(k)]
    return (f"{fault['id']}  {fault['service']}  {what}  {fault['effect']}  "
            f"{' '.join(extra)}  hits={fault.get('hits', 0)}"
            f"{'  SPENT (no longer applies)' if fault.get('spent') else ''}").rstrip()


def cmd_fault(args: argparse.Namespace) -> int:
    try:
        return _fault(args)
    finally:
        _close(args)


def cmd_calls(args: argparse.Namespace) -> int:
    try:
        return _calls(args)
    finally:
        _close(args)


def _fault(args: argparse.Namespace) -> int:
    client, http = _client(args)
    with http:
        try:
            if args.fault_command == "add":
                fault = client.fault(
                    method=args.method, path=args.path, header=_pairs(args.header, "--header"),
                    times=args.times, probability=args.probability, delay_ms=args.delay_ms,
                    delay_after_ms=args.delay_after_ms, status=args.status,
                    body=_body(args.body), headers=_pairs(args.set_header, "--set-header"),
                    preset=args.preset, handled=args.handled, reset=args.reset,
                    drop=args.drop, slow_body_ms=args.slow_body_ms)
                print(json.dumps(fault, indent=2) if args.json else _line(fault))
                return 0
            if args.fault_command == "clear":
                if args.id:
                    found = [f for f in client.faults() if f.id == args.id]
                    if not found:
                        raise MockyardError(f"no fault {args.id!r} on {args.service}",
                                            hint=f"`mockyard fault list {args.service}`")
                    found[0].clear()
                else:
                    client.clear_faults()
                print(json.dumps({"ok": True}) if args.json else "cleared")
                return 0
            faults = client.faults()
        except (ValueError, RuntimeError) as exc:
            raise MockyardError(str(exc)) from None
    if args.json:
        print(json.dumps(list(faults), indent=2))
    else:
        for f in faults:
            print(_line(f))
        if not faults:
            print(f"no faults on {args.service}")
    return 0


def _calls(args: argparse.Namespace) -> int:
    client, http = _client(args)
    with http:
        try:
            calls = client.calls(method=args.method, path=args.path, status=args.status,
                                 after=args.after)
        except (ValueError, RuntimeError) as exc:
            raise MockyardError(str(exc)) from None
    if args.json:
        print(json.dumps(calls, indent=2, default=str))
        return 0
    for c in calls:
        req, resp = c["request"], c["response"]
        note = f"  fault {c['fault']['id']} {c['fault']['effect']}" if c.get("fault") else ""
        query = f"?{req['query']}" if req.get("query") else ""
        print(f"{c['id']}  {c['at']}  {req['method']} {req['path']}{query} -> "
              f"{resp['status'] or c.get('error', '-')}  {c['duration_ms']:.0f} ms{note}")
    if not calls:
        print(f"no calls recorded on {args.service} (calls clear on reset)")
    return 0


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("service", help="ghes, spinnaker (gate), or a mock's name")
    p.add_argument("--url", help="the service's base URL (default: found through control)")
    p.add_argument("--control", help=f"control URL (default: $MOCKYARD_CONTROL_URL or "
                                      f"{DEFAULT_CONTROL})")
    p.add_argument("-f", "--file", type=Path, default=None,
                   help="the environment of this topology (`mockyard up`), through a "
                   "port-forward (default when no control answers: ./mockyard.yaml)")
    p.add_argument("--workspace", type=Path, default=None,
                   help="folder holding .mockyard/ (default: the topology file's folder)")
    p.add_argument("--json", action="store_true", help="machine-readable output")


def register(subparsers: Any) -> None:
    fault = subparsers.add_parser(
        "fault", help="inject faults into ghes, spinnaker or a mock: add, list, clear",
        description="Faults for any service, the same model everywhere (docs/runtime.md, "
        "'Service capabilities'). A reset clears them.")
    sub = fault.add_subparsers(dest="fault_command", required=True, metavar="<action>")
    add = sub.add_parser("add", help="add (or replace: same matcher) a fault")
    _common(add)
    add.add_argument("--method", help="match this method")
    add.add_argument("--path", help="match this path ({param}, *, ** allowed)")
    add.add_argument("--header", action="append", default=[], metavar="NAME=GLOB",
                     help="match a request header (repeatable; GLOB '*' = present)")
    add.add_argument("--times", type=int, help="only the next N matching calls")
    add.add_argument("--probability", type=float, help="apply to this share of calls")
    add.add_argument("--delay-ms", type=int, help="wait before handling")
    add.add_argument("--delay-after-ms", type=int,
                     help="handle, then wait before answering (the work is done)")
    add.add_argument("--status", type=int, help="answer this status instead (native body)")
    add.add_argument("--preset", help="a named native error (GHES: bad_credentials, "
                                      "expired_token, rate_limited)")
    add.add_argument("--body", help="answer body (JSON or text; needs --status/--preset)")
    add.add_argument("--set-header", action="append", default=[], metavar="NAME=VALUE",
                     help="answer header (repeatable)")
    add.add_argument("--handled", action="store_true",
                     help="with --status: run the real handler first, then answer the status")
    add.add_argument("--reset", action="store_true",
                     help="reset the connection before handling")
    add.add_argument("--drop", action="store_true",
                     help="handle, then close the connection without an answer")
    add.add_argument("--slow-body-ms", type=int, help="send the answer's body over this long")
    lst = sub.add_parser("list", help="the faults in effect, with their hit counts")
    _common(lst)
    clear = sub.add_parser("clear", help="remove one fault (ID) or all of the service's")
    _common(clear)
    clear.add_argument("id", nargs="?", help="fault id (from `fault list`)")
    fault.set_defaults(func=cmd_fault)

    calls = subparsers.add_parser(
        "calls", help="what was called on ghes, spinnaker or a mock since the last reset",
        description="The service's call journal (newest 500 for emulators; credentials "
        "redacted). For a mock's unmatched calls with ready-to-paste fixes use "
        "`mockyard mock calls <name> --unmatched`.")
    _common(calls)
    calls.add_argument("--method", help="only this method")
    calls.add_argument("--path", help="only this path ({param}, *, ** allowed)")
    calls.add_argument("--status", type=int, help="only answers with this status")
    calls.add_argument("--after", type=int, default=0, help="only calls after this seq")
    calls.set_defaults(func=cmd_calls)
