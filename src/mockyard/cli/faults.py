"""``mockyard fault add|list|clear <service>``, ``mockyard calls <service>`` and ``mockyard mark``.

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
import sys
import time
from pathlib import Path
from typing import Any

import httpx

from mockyard.core.errors import MockyardError
from mockyard_emulators.core.client import AdminClient
from mockyard_emulators.core.http import trust_env
from mockyard_emulators.core.service import FaultsClient

DEFAULT_CONTROL = "http://127.0.0.1:7300"
EMULATORS = {"ghes": ("ghes", "/__ghes"), "spinnaker": ("spinnaker", "/__spinnaker"),
             "gate": ("spinnaker", "/__spinnaker")}
HINT = ("for an environment (`mockyard up`) pass -f <topology>; else --url <the service's base "
        "URL> or --control <control URL>")


class BadInput(MockyardError):
    """Bad input to `calls` (an unknown service, flags that do not fit it): exit 2."""


def _environment_forward(args: argparse.Namespace, component: str) -> tuple[str, Any]:
    """A short-lived port-forward to the environment's emulator Pod (`-f`): the component's
    URL and the forward (stop it when done). Control's port is forwarded too when the command
    reads the journal (``args.control_url``)."""
    from mockyard.cluster import Environment
    from mockyard.cluster.emulators import CONTROL_PORT, DEPLOYMENT, NAMESPACE
    from mockyard.core.portforward import PortForward, PortForwardError
    from mockyard.serve.components import component_spec

    env = Environment.load(args.file, workspace=args.workspace)
    if not env.emulators_enabled:
        raise MockyardError(f"environment {env.name!r} runs no emulators",
                            hint=f"`mockyard status -f {args.file}`")
    port = CONTROL_PORT if component == "control" else component_spec(component).default_port()
    ports = [port] + ([CONTROL_PORT] if getattr(args, "needs_control", False)
                      and port != CONTROL_PORT else [])
    fwd = PortForward(env.hub.kubeconfig, NAMESPACE, f"deployment/{DEPLOYMENT}", ports,
                      same_ports=False)
    try:
        fwd.start(timeout=30)
    except PortForwardError as exc:
        raise MockyardError(f"environment {env.name!r}: {exc}",
                            hint=f"is it up? `mockyard status -f {args.file}`") from None
    if CONTROL_PORT in ports:
        args.control_url = fwd.url(CONTROL_PORT)
    return fwd.url(port), fwd


def _resolve(args: argparse.Namespace, component: str) -> str:
    """The component's base URL (``control``: control's own); sets ``args.control_url`` when
    control is known (not with a bare ``--url``) and ``args.forward``."""
    url = getattr(args, "url", None)
    args.forward = None
    args.control_url = args.control if url is not None else None
    explicit = args.control or os.environ.get("MOCKYARD_CONTROL_URL")
    if url is None and args.file is not None and not explicit:
        url, args.forward = _environment_forward(args, component)
    if url is None:
        from mockyard.cluster.topology import DEFAULT_TOPOLOGY_FILE
        from mockyard.testing.backend import BackendError, endpoints_from_control

        control = explicit or DEFAULT_CONTROL
        try:
            endpoints = endpoints_from_control(control)
        except BackendError as exc:
            if not explicit and Path(DEFAULT_TOPOLOGY_FILE).is_file():
                # no local control: the environment of ./mockyard.yaml, through a forward
                args.file = Path(DEFAULT_TOPOLOGY_FILE)
                url, args.forward = _environment_forward(args, component)
                return url
            raise MockyardError(str(exc), hint=HINT) from None
        args.control_url = endpoints.control
        if component == "control":
            return endpoints.control
        try:
            url = endpoints.component(component)
        except BackendError as exc:
            if component == "mocks" and args.service not in EMULATORS:
                running = ", ".join(sorted(endpoints.components)) or "none"
                raise BadInput(f"unknown service {args.service!r}; running: {running} "
                               "(no mocks)") from None
            raise MockyardError(str(exc), hint=HINT) from None
    return url


def _client(args: argparse.Namespace) -> tuple[FaultsClient, httpx.Client]:
    component, prefix = EMULATORS.get(args.service, ("mocks", "/__mocks"))
    url = _resolve(args, component)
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
    except BadInput as e:
        print(f"error: {e.message}", file=sys.stderr)
        if e.hint:
            print(f"hint: {e.hint}", file=sys.stderr)
        return 2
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
    if args.expect_none:
        args.expect = 0
    if args.expect is not None and args.expect < 0:
        raise BadInput(f"--expect {args.expect}: the count cannot be negative")
    if args.since is not None and args.service in EMULATORS:
        raise BadInput(f"--since reads the journal, which holds the calls of mocks only; "
                       f"{args.service} keeps its calls in memory (until a reset or restart)",
                       hint=f"use --after <seq> (`mockyard calls {args.service} --json` shows "
                       "each call's seq)")
    args.needs_control = args.since is not None or bool(args.wait)
    client, http = _client(args)
    admin = AdminClient(args.control_url + "/__admin", timeout=30) if args.control_url else None
    with http:
        try:
            if client.service_key == "mock":
                known = client._call("GET", "/healthz")["mocks"]
                if args.service not in known:
                    raise BadInput(f"unknown mock {args.service!r}; known: {known}",
                                   hint="the emulators are ghes and spinnaker (gate)")
            if args.since is not None and admin is None:
                raise MockyardError("--since reads the journal, which needs control",
                                    hint="pass --control <control URL> (with --url)")
            calls = _watch(args, client, admin)
            tls_failures = (_tls_failures(args, client, admin)
                            if args.expect == 0 and client.service_key == "mock" else [])
            if args.after:
                _warn_stale_after(args, client)
        except (ValueError, RuntimeError, httpx.HTTPError) as exc:
            raise MockyardError(str(exc)) from None
        finally:
            if admin is not None:
                admin.close()
    out = sys.stderr if args.json else sys.stdout
    if args.json:
        print(json.dumps(calls, indent=2, default=str))
    for c in [] if args.json else calls:
        req, resp = c["request"], c["response"]
        note = f"  fault {c['fault']['id']} {c['fault']['effect']}" if c.get("fault") else ""
        note += "  https" if c.get("scheme") == "https" else ""
        query = f"?{req['query']}" if req.get("query") else ""
        print(f"{c['id']}  {c['at']}  {req['method']} {req['path']}{query} -> "
              f"{resp['status'] or c.get('error', '-')}  {c['duration_ms']:.0f} ms{note}")
    if not calls and not args.json and not tls_failures:
        print(_nothing(args))
    if args.expect is not None and len(calls) != args.expect:
        print(f"expected {args.expect}, got {len(calls)}", file=out)
        return 1
    if tls_failures:
        for f in tls_failures:
            print(f"{f['id']}  {f['at']}  TLS handshake failed for {f.get('host') or '?'}: "
                  f"{f.get('reason')}", file=out)
        print(f"expected no calls: none reached HTTP, but {len(tls_failures)} TLS handshake(s) "
              f"for {args.service} failed: something called it over HTTPS and the handshake "
              "failed for the reason shown (usually: it does not trust the environment CA; "
              "docs/tls.md)", file=out)
        return 1
    if args.expect is None and args.wait and not calls:
        if args.json:
            print(_nothing(args), file=out)
        return 1
    return 0


def _tls_failures(args: argparse.Namespace, client: FaultsClient,
                  admin: AdminClient | None) -> list[dict[str, Any]]:
    """Failed TLS handshakes for the mock's hostnames, in the window the calls came from:
    after the ``--since`` mark (journal), else since the last reset (the host's memory, as
    for calls). ``--after`` does not narrow them (they have no call seq)."""
    if args.since is None:
        return list(client._call("GET", "/calls", params={"mock": args.service})
                    .get("tls_failures") or [])
    assert admin is not None
    prefix = f"mocks/{args.service}/tls_failures/"
    out, cursor = [], args.since
    while True:
        page = admin.events(cursor, limit=5000)
        for event in page.events:
            cursor = event.seq
            ev = event.to_dict()
            if (ev.get("kind") == "mocks.tls.handshake_failed"
                    and str(ev.get("entity", "")).startswith(prefix)
                    and isinstance(ev.get("state"), dict)):
                out.append(ev["state"])
        if len(page.events) < 5000:
            return out


def _nothing(args: argparse.Namespace) -> str:
    """What was asked, when nothing matched: a reset is the likely reason only without a
    filter or cursor."""
    asked = [f"--{k} {v}" for k, v in (("method", args.method), ("path", args.path),
                                       ("status", args.status), ("after", args.after or None),
                                       ("since", args.since)) if v is not None]
    waited = f" (waited {args.wait:g} s)" if args.wait else ""
    if asked:
        return f"no calls on {args.service} match {' '.join(asked)}{waited}"
    return (f"no calls recorded on {args.service}{waited} (calls clear on reset and when serve "
            "restarts; `mockyard mark` and --since read the journal, which outlives both)")


def _watch(args: argparse.Namespace, client: FaultsClient,
           admin: AdminClient | None) -> list[dict[str, Any]]:
    """The matching calls, once; with ``--wait`` until enough match (``--expect N``: N; else
    one; ``--expect-none``: one, which fails) or the time is up. Waiting long-polls control's
    journal: with ``--since`` the journal is the source; otherwise a journal event (each mock
    call is one) wakes a re-read, at the latest every 0.5 s for services that do not journal
    each call (spinnaker). Without control (a bare ``--url``) it re-reads every 0.2 s."""
    from mockyard.mocks.capture import call_record

    want = 1 if not args.expect else args.expect
    deadline = time.monotonic() + (args.wait or 0)
    if args.since is not None:
        assert admin is not None
        records: list[dict[str, Any]] = []
        cursor = args.since

        def pull(wait: float) -> None:
            nonlocal cursor
            while True:
                page = admin.events(cursor, limit=5000, wait=wait)
                for event in page.events:
                    cursor = event.seq
                    record = call_record(event.to_dict(), args.service)
                    if record is not None:
                        records.append(record)
                if len(page.events) < 5000:
                    return
                wait = 0

        def fetch() -> list[dict[str, Any]]:
            return [r for r in records if _matches(args, r)]

        def block(remaining: float) -> None:
            pull(min(remaining, 60.0))

        _flush(args.control_url)
        pull(0)
    else:
        mark = admin.watermark().journal if admin is not None and args.wait else 0

        def fetch() -> list[dict[str, Any]]:
            return client.calls(method=args.method, path=args.path, status=args.status,
                                after=args.after)

        def block(remaining: float) -> None:
            nonlocal mark
            if admin is None:
                time.sleep(min(remaining, 0.2))
                return
            mark = admin.events(mark, limit=1, wait=min(remaining, 0.5)).last_seq

    calls = fetch()
    while args.wait and len(calls) < want:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        block(remaining)
        calls = fetch()
    return calls


def _matches(args: argparse.Namespace, record: dict[str, Any]) -> bool:
    """The mock host's ``/calls`` filters, for records read from the journal."""
    from mockyard.mocks.spec import path_matches

    req = record.get("request") or {}
    path = str(req.get("path", ""))
    return ((args.method is None or req.get("method") == args.method.upper())
            and (args.path is None or path == args.path or path_matches(args.path, path))
            and (args.status is None or (record.get("response") or {}).get("status")
                 == args.status))


def _warn_stale_after(args: argparse.Namespace, client: FaultsClient) -> None:
    """A cursor above every seq the service (the whole mock host, for mocks) has given out is
    from before a restart: seqs start again at 1 then. Not detectable while it has no calls."""
    newest = max((c["seq"] for c in client._call("GET", "/calls")["calls"]), default=None)
    if newest is not None and newest < args.after:
        print(f"warning: --after {args.after} is above the newest call's seq ({newest}): "
              "seqs start again at 1 when serve restarts, so this cursor is probably from "
              "before a restart; `mockyard mark` and --since survive restarts", file=sys.stderr)


def _flush(control: str) -> int | None:
    """Have every component send what its event sink holds (`POST /__admin/flush` of serve's
    control), so that a call answered before now is in the journal; the journal's seq after
    that, or None where control cannot flush (then the sinks catch up within milliseconds)."""
    try:
        resp = httpx.post(control.rstrip("/") + "/__admin/flush", timeout=30,
                          trust_env=trust_env(control))
        return int(resp.json()["seq"]) if resp.status_code == 200 else None
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return None


def cmd_mark(args: argparse.Namespace) -> int:
    try:
        url = _resolve(args, "control")
        with AdminClient(url.rstrip("/") + "/__admin", timeout=30) as admin:
            try:
                seq = _flush(url)
                if seq is None:
                    seq = admin.watermark().journal
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                raise MockyardError(f"cannot read the journal's seq at {url}: {exc}") from None
        print(json.dumps({"mark": seq}) if args.json else seq)
        return 0
    finally:
        _close(args)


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
    cursor = calls.add_mutually_exclusive_group()
    cursor.add_argument("--after", type=int, default=0,
                        help="only calls after this seq (the service's own: starts again at 1 "
                        "when serve restarts)")
    cursor.add_argument("--since", type=int, metavar="MARK",
                        help="mocks: only calls journalled after this `mockyard mark` (read "
                        "from the journal, so across resets and restarts of serve)")
    count = calls.add_mutually_exclusive_group()
    count.add_argument("--expect", type=int, metavar="N",
                       help="exit 0 iff exactly N calls match, else 1 (`expected N, got M`)")
    count.add_argument("--expect-none", action="store_true", help="the same as --expect 0")
    calls.add_argument("--wait", type=float, default=0, metavar="SECONDS",
                       help="wait up to this long: for N matching calls with --expect N, for "
                       "one without (exit 1 if none); with --expect-none watch this long and "
                       "fail as soon as one appears")
    calls.set_defaults(func=cmd_calls)

    mark = subparsers.add_parser(
        "mark", help="print the journal's current seq, for `mockyard calls <mock> --since`",
        description="The journal's seq now, after every component's event sink is flushed "
        "(POST /__admin/flush), so a call answered before the mark is never counted after it. "
        "It keeps counting across resets and restarts of serve, unlike a service's own seq.")
    mark.add_argument("--control", help=f"control URL (default: $MOCKYARD_CONTROL_URL or "
                                         f"{DEFAULT_CONTROL})")
    mark.add_argument("-f", "--file", type=Path, default=None,
                      help="the environment of this topology (`mockyard up`), through a "
                      "port-forward (default when no control answers: ./mockyard.yaml)")
    mark.add_argument("--workspace", type=Path, default=None,
                      help="folder holding .mockyard/ (default: the topology file's folder)")
    mark.add_argument("--json", action="store_true", help="machine-readable output")
    mark.set_defaults(func=cmd_mark)
