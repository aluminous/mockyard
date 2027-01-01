"""``mockyard mock ...`` (also ``python -m mockyard.mocks ...``).

Exit codes: 0 success; 1 the check/verification found problems (``check`` errors, ``calls
--unmatched`` found unmatched calls); 2 bad input (unknown mock, invalid files, usage);
3 the mock host could not be reached.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import httpx

from mockyard.mocks.check import check_all, default_upstream_root, find_mock_folders, stamp
from mockyard.mocks.loader import load_mock
from mockyard.mocks.recordings import RECORDINGS_FILE
from mockyard.mocks.scaffold import new_mock
from mockyard.mocks.spec import MockSpecError, path_matches, templates_overlap
from mockyard_emulators.core.http import trust_env

DEFAULT_URL = "http://127.0.0.1:8089"
_RAW = argparse.RawDescriptionHelpFormatter
MOCK_START_HERE = ("Start here: `mockyard docs workflows/add-a-mock` (record, from an API "
                   "description, or from source, step by step).")
EXIT_OK, EXIT_PROBLEMS, EXIT_INPUT, EXIT_UNREACHABLE = 0, 1, 2, 3


def _out(args: argparse.Namespace, data: Any, text: Callable[[], str]) -> None:
    if getattr(args, "json", False):
        print(json.dumps(data, indent=2, default=str))
    else:
        print(text())


def _fail(args: argparse.Namespace, code: int, message: str) -> int:
    if getattr(args, "json", False):
        print(json.dumps({"ok": False, "error": message}, indent=2))
    else:
        print(f"error: {message}", file=sys.stderr)
    return code


def _url(args: argparse.Namespace) -> str:
    return (args.url or os.environ.get("MOCKYARD_MOCKS_URL") or DEFAULT_URL).rstrip("/")


def _upstream_root(args: argparse.Namespace) -> Path:
    if args.upstream_root:
        return Path(args.upstream_root)
    return default_upstream_root(Path(args.dir))


# ------------------------------------------------------------------------------- commands


def fetch_calls(url: str, name: str) -> list[dict[str, Any]]:
    """Call records of one mock from a running host's control API (raises httpx.HTTPError)."""
    resp = httpx.get(url + "/__mocks/calls", params={"mock": name}, timeout=30,
                     trust_env=trust_env(url))
    resp.raise_for_status()
    return list(resp.json()["calls"])


def cmd_new(args: argparse.Namespace) -> int:
    folder = new_mock(Path(args.dir), args.name, args.hostname, proxy=args.proxy,
                      openapi=args.openapi)
    files = sorted(p.name for p in folder.iterdir())
    name = args.name
    if args.openapi:
        nxt = ["`mockyard mock run --detach` (serves every mock in the background and returns "
               "once it answers) and point the application at it: calls are answered from the "
               "API description (matched_by: spec)",
               f"`mockyard mock from-spec {name}` proposes stubs (--write to add them)",
               f"`mockyard mock check {name}`; `mockyard mock stop` when done"]
    elif args.proxy:
        nxt = ["`mockyard mock run --detach --reload` (serves in the background, forwards to "
               f"{args.proxy} and records; returns once it answers)",
               f"point the application at <the URL it prints>/_/{name} (or send "
               f"Host: {name}) and drive its flows",
               f"`mockyard mock capture {name}` shows the proposal; --write applies it",
               f"`mockyard mock check {name}`; `mockyard mock stop` when done"]
    else:
        nxt = [f"record client_calls and upstream in {folder}/mock.yaml, write the routes, "
               f"then `mockyard mock check {name}`"]
    _out(args, {"ok": True, "folder": str(folder), "files": files, "next": nxt},
         lambda: f"created {folder}/ ({', '.join(files)})\nnext:\n"
                 + "\n".join(f"  {i}. {step}" for i, step in enumerate(nxt, 1)))
    return EXIT_OK


def cmd_capture(args: argparse.Namespace) -> int:
    from mockyard.mocks.capture import capture

    folder = find_mock_folders(Path(args.dir), [args.name])[0]
    if args.calls_file and args.from_state:
        raise MockSpecError("give either --calls-file or --from-state, not both")
    if args.from_state:
        from mockyard.mocks.capture import calls_from_state

        calls = calls_from_state(Path(args.from_state), args.name)
    elif args.calls_file:
        try:
            raw = json.loads(Path(args.calls_file).read_text())
        except (OSError, ValueError) as exc:
            raise MockSpecError(f"cannot read --calls-file {args.calls_file}: {exc}") from exc
        calls = raw.get("calls") if isinstance(raw, dict) else raw
        if not isinstance(calls, list):
            raise MockSpecError("--calls-file must hold the JSON of `mockyard mock calls <name> "
                                "--json` (an object with 'calls') or a list of call records")
    else:
        try:
            calls = fetch_calls(_url(args), args.name)
        except httpx.HTTPError as exc:
            return _fail(args, EXIT_UNREACHABLE,
                         f"cannot read calls from {_url(args)}: {exc}; is `mockyard mock run` "
                         "running (or pass --url, e.g. the mocks URL of an environment)?")
    result = capture(folder, calls, write=args.write, drop_proxy=args.drop_proxy,
                     generalise=args.generalise)
    if not result["ok"]:
        return _fail(args, EXIT_PROBLEMS, result["error"])

    def text() -> str:
        r = result["recordings"]
        lines = [f"{result['mock']}: {result['calls_seen']} call(s) observed, "
                 f"{result['proxied']} proxied; {r['new']} new recording(s), {r['total']} in "
                 f"{RECORDINGS_FILE}"]
        if result["already_served"]:
            lines.append(f"already served: {', '.join(result['already_served'])}")
        if result["stubs"]:
            lines.append(f"stubs ({len(result['stubs'])}) for stubs.yaml:")
            lines += ["  " + ln for ln in result["stubs_yaml"].splitlines()]
        for o in result["generalise"]:
            lines.append(f"{o['method']} {o['template']} fits {', '.join(o['paths'])} "
                         f"({'; '.join(o['evidence'])}): "
                         + ("a lookup handler answers them (REVIEW)" if o["applied"] else
                            "--generalise answers any value with a lookup handler; without it "
                            "an unrecorded value gets a 501"))
        for d in result["generalise_declined"]:
            lines.append(f"not generalised: {d['method']} {', '.join(d['paths'])}: {d['reason']}")
        for h in result["handlers"]:
            lines.append(f"needs a handler: {h['method']} {h['path']}: {h['reason']}")
            lines += ["  " + ln for ln in h["code"].splitlines()]
        if result["client_calls"]:
            lines.append("client_calls (source: recorded):")
            lines += [f"  - {c['method']} {c['path']}  ({c['note']})"
                      for c in result["client_calls"]]
        if "write" in result:
            w = result["write"]
            lines.append(f"wrote {', '.join(w['files']) or 'nothing'}"
                         + ("" if w["comments_kept"] else " (layout unusual: comments lost)"))
        if result["next"]:
            lines.append("next:")
            lines += [f"  {i}. {step}" for i, step in enumerate(result["next"], 1)]
        return "\n".join(lines)

    _out(args, result, text)
    return EXIT_OK


def cmd_accept(args: argparse.Namespace) -> int:
    from mockyard.mocks.generated import accept

    folder = find_mock_folders(Path(args.dir), [args.name])[0]
    result = accept(folder, args.name, args.routes)
    _out(args, {"ok": True, **result},
         lambda: (f"accepted {', '.join(result['accepted'])} in {result['file']}"
                  if result["accepted"] else
                  f"nothing to accept: no unchanged generated handler in {folder}"))
    return EXIT_OK


def cmd_from_spec(args: argparse.Namespace) -> int:
    from mockyard.mocks.fromspec import from_spec

    folder = find_mock_folders(Path(args.dir), [args.name])[0]
    result = from_spec(folder, args.operation, write=args.write)

    def text() -> str:
        lines = [f"{result['mock']}: {len(result['proposals'])} stub(s) from {result['spec']} "
                 f"(spec {result['spec_version']})"]
        for s_ in result["skipped"]:
            lines.append(f"  skipped {s_['operation']}: already served by {s_['served_by']}")
        lines += ["  " + ln for ln in result["stubs_yaml"].splitlines()]
        if "write" in result:
            lines.append(f"added {result['write']['added']} stub(s) to {result['write']['file']}")
        if result["next"]:
            lines.append("next:")
            lines += [f"  {i}. {step}" for i, step in enumerate(result["next"], 1)]
        return "\n".join(lines)

    _out(args, result, text)
    return EXIT_OK


def cmd_check(args: argparse.Namespace) -> int:
    result = check_all(Path(args.dir), args.names or None, upstream_root=_upstream_root(args),
                       run_tests=not args.no_tests)
    if args.strict:  # CI mode: warnings fail too (info does not)
        result["strict"] = True
        for m in result["mocks"]:
            m["ok"] = not any(i["level"] in ("error", "warning") for i in m["issues"])
        result["ok"] = all(m["ok"] for m in result["mocks"])

    def text() -> str:
        lines = []
        for m in result["mocks"]:
            tests = m["tests"]
            replayed = ""
            if m.get("replay"):
                rp = m["replay"]
                replayed = (f", {rp['recordings']} recording(s) replayed: {rp['faithful']} "
                            f"faithful, {rp['different']} different, {rp['unserved']} unserved")
            lines.append(
                f"{'ok ' if m['ok'] else 'FAIL'} {m['name']}: {len(m['routes'])} route(s), "
                f"{tests['passed']} self-test(s) passed, {len(tests['failed'])} failed{replayed}"
            )
            for i in m["issues"]:
                lines.append(f"  {i['level']}: [{i['code']}] {i['message']}")
                if i.get("hint"):
                    lines.append(f"      -> {i['hint']}")
        mode = " (strict)" if result.get("strict") else ""
        lines.append(f"{'ok' if result['ok'] else 'FAILED'}{mode} in {result['duration_ms']} ms")
        return "\n".join(lines)

    _out(args, result, text)
    return EXIT_OK if result["ok"] else EXIT_PROBLEMS


def cmd_stamp(args: argparse.Namespace) -> int:
    folders = find_mock_folders(Path(args.dir), [args.name])
    result = stamp(folders[0], _upstream_root(args))
    def text() -> str:
        items = [f"{p} {h[:12]}" for p, h in result["paths"].items()]
        if result.get("openapi"):
            spec = result["openapi"]
            items.append(f"openapi {spec.get('source') or spec['path']} {spec['sha256'][:12]}")
        if not items:
            return (f"nothing to stamp in {folders[0]}/mock.yaml: no upstream.paths and no "
                    "openapi (recordings carry their own dates)")
        return (f"{'updated' if result['changed'] else 'unchanged'} {folders[0]}/mock.yaml: "
                + ", ".join(items))

    _out(args, {"ok": True, **result}, text)
    return EXIT_OK


def cmd_scan(args: argparse.Namespace) -> int:
    from mockyard.mocks.scan import merge_into, scan

    project = Path(args.dir).resolve().parent
    result = scan(Path(args.source), name=args.name, hints=args.base_url_hint,
                  relative_to=project)
    if args.write:
        if not args.name:
            raise MockSpecError("--write needs --name <mock> (the folder under --dir to update)")
        folder = find_mock_folders(Path(args.dir), [args.name])[0]
        writable = [p for p in result["proposals"] if p["confidence"] in ("high", "medium")]
        result["write"] = {"mock_yaml": str(folder / "mock.yaml"), **merge_into(folder, writable)}

    def text() -> str:
        from mockyard.mocks.scan import _flow

        lines = [f"scanned {result['files_scanned']} source file(s) under {result['root']}: "
                 f"{len(result['proposals'])} proposed client call(s)"]
        for p in result["proposals"]:
            lines.append(f"  {p['confidence']:6} {p['method']:6} {p['path']:40} {p['source']}")
            lines.append(f"         {p['reason']}" + (f" ({'; '.join(p['notes'])})"
                                                      if p["notes"] else ""))
        if result["unresolved"]:
            lines.append("unresolved (read the code to find method/path):")
            for p in result["unresolved"]:
                lines.append(f"  {p['confidence']:6} {p['method'] or '?':6} {'?':40} {p['source']}"
                             f"  {p['code']}")
                if p["notes"]:
                    lines.append(f"         {'; '.join(p['notes'])}")
        if result["focus"]:
            lines.append(f"files mentioning {' / '.join(result['focus'])}:")
            lines += [f"  {m['file']}: lines {', '.join(map(str, m['lines']))}"
                      for m in result["mentions"]] or ["  (none)"]
        else:
            lines.append("pass --name and --base-url-hint to list files that mention the service")
        lines.append("cannot see:")
        lines += [f"  - {limit}" for limit in result["cannot_see"]]
        if "write" in result:
            w = result["write"]
            lines.append(f"added {len(w['added'])} entr(y/ies) to {w['mock_yaml']}"
                         + ("" if w["comments_kept"] else " (layout unusual: comments lost)"))
        elif result["proposals"]:
            lines.append("client_calls entries (verify each, then paste or rerun with --write):")
            lines += ["  - " + _flow({k: p[k] for k in ("method", "path", "source")})
                      for p in result["proposals"]]
        return "\n".join(lines)

    _out(args, result, text)
    return EXIT_OK


def _call_key(c: dict[str, Any]) -> str:
    req = c.get("request") or {}
    return json.dumps([c.get("mock"), c.get("n"), c.get("at"), req.get("method"),
                       req.get("path"), req.get("query")], default=str)


def _state_calls(path: Path, name: str, unmatched: bool) -> list[dict[str, Any]]:
    """Call records from journal files (empty when there are none)."""
    from mockyard.mocks.capture import calls_from_state

    try:
        return calls_from_state(path, name, unmatched=unmatched)
    except MockSpecError:
        return []


def _served_now(folder: Path, calls: list[dict[str, Any]]) -> dict[str, str]:
    """Replay unmatched calls against the mock folder as it is now (in-process, no proxy):
    ``{call key: how it is answered now}`` for each the current mock answers."""
    from starlette.testclient import TestClient

    from mockyard.mocks.host import offline_host

    try:
        loaded = load_mock(folder)
    except MockSpecError:
        return {}
    out: dict[str, str] = {}
    try:
        host = offline_host(loaded)
        with TestClient(host, base_url=f"http://{loaded.name}") as client:
            for c in calls:
                req = c["request"]
                body = req.get("body")
                kwargs: dict[str, Any] = {"headers": {
                    k: v for k, v in (req.get("headers") or {}).items()
                    if k.lower() not in ("host", "content-length")}}
                if isinstance(body, dict | list):
                    kwargs["json"] = body
                elif body is not None:
                    kwargs["content"] = str(body).encode()
                loaded.reset()
                try:
                    client.request(req["method"], req["path"] + (
                        f"?{req['query']}" if req.get("query") else ""), **kwargs)
                except Exception:  # a broken handler: still not served
                    continue
                last = host._calls[-1]
                if last.matched_by != "none":
                    out[_call_key(c)] = f"{last.matched_by} {last.route or ''}".strip() + (
                        f" ({last.status})")
    finally:
        loaded.reset()
        loaded.unload()
    return out


def cmd_calls(args: argparse.Namespace) -> int:
    params: dict[str, str] = {"mock": args.name}
    if args.unmatched:
        params["unmatched"] = "true"
    live: list[dict[str, Any]] | None = None
    error = None
    if not args.from_state:
        try:
            resp = httpx.get(_url(args) + "/__mocks/calls", params=params, timeout=10,
                             trust_env=trust_env(_url(args)))
            resp.raise_for_status()
            live = list(resp.json()["calls"])
        except httpx.HTTPError as exc:
            error = exc
    state_path = Path(args.from_state or args.state_dir)
    stored = _state_calls(state_path, args.name, args.unmatched) if state_path.exists() else []
    if live is None and not stored:
        if args.from_state:
            return _fail(args, EXIT_INPUT, f"no calls of {args.name} in journal files under "
                                           f"{args.from_state}")
        return _fail(args, EXIT_UNREACHABLE,
                     f"cannot read calls from {_url(args)}: {error}; is `mockyard mock run` "
                     "running (or pass --url)? No journal under "
                     f"{args.state_dir} either (pass --state-dir or --from-state)")
    # The running host's records win; the journal adds what a restart or reset removed.
    calls = list(live or [])
    seen = {_call_key(c) for c in calls}
    for c in stored:
        if _call_key(c) not in seen:
            seen.add(_call_key(c))
            calls.append({**c, "from_journal": True})
    calls.sort(key=lambda c: (str(c.get("at") or ""), c.get("seq") or 0))
    served: dict[str, str] = {}
    if args.unmatched and calls:
        folders = [p for p in (Path(args.dir) / args.name,) if (p / "mock.yaml").is_file()]
        if not folders and Path(args.dir).is_dir():
            try:
                folders = find_mock_folders(Path(args.dir), [args.name])
            except MockSpecError:
                folders = []
        if folders:
            served = _served_now(folders[0], calls)
        for c in calls:
            if _call_key(c) in served:
                c["served_now"] = served[_call_key(c)]
    open_calls = [c for c in calls if not c.get("served_now")]
    source = ("the running host" if live is not None else f"journal files under {state_path} "
              f"(no host at {_url(args)})") + (
        f" and journal files under {state_path}" if live is not None and stored else "")

    def text() -> str:
        if not calls:
            return f"no {'unmatched ' if args.unmatched else ''}calls recorded for {args.name}"
        lines = [f"from {source}:"]
        for c in calls:
            req = c["request"]
            note = " [journal: before a restart or reset]" if c.get("from_journal") else ""
            lines.append(f"#{c['n']} {req['method']} {req['path']}"
                         f"{'?' + req['query'] if req['query'] else ''} -> "
                         f"{c['response']['status']} ({c['matched_by']}){note}")
            if c.get("served_now"):
                lines.append(f"  answered now by the mock as it is: {c['served_now']} "
                             "(no longer missing)")
                continue
            if c.get("synthesised"):
                syn = c["synthesised"]
                lines.append(f"  body synthesised from {syn['spec']} {syn['operation']} "
                             f"({syn['source']}); `mockyard mock from-spec {args.name}` makes "
                             "it a stub")
            if c.get("suggestion"):
                s = c["suggestion"]
                if s.get("from_spec"):
                    fs = s["from_spec"]
                    lines.append(f"  from the API description: {fs['operation']} "
                                 f"({fs['source']})")
                lines.append(f"  handler for {s['files']['handler']}:")
                lines += ["    " + ln for ln in s["handler"].splitlines()]
                lines.append(f"  or a stub for {s['files']['stub']} (under `stubs:`):")
                lines += ["    " + ln for ln in s["stub_yaml"].splitlines()]
        if args.unmatched:
            lines.append(f"{len(open_calls)} unmatched call(s) still missing from the mock"
                         if open_calls else "every unmatched call is answered by the mock now")
        return "\n".join(lines)

    _out(args, {"ok": True, "source": source, "calls": calls,
                **({"missing": len(open_calls)} if args.unmatched else {})}, text)
    return EXIT_PROBLEMS if args.unmatched and open_calls else EXIT_OK


def cmd_coverage(args: argparse.Namespace) -> int:
    folders = find_mock_folders(Path(args.dir), args.names or None)
    try:
        resp = httpx.get(_url(args) + "/__mocks/calls", timeout=10,
                         trust_env=trust_env(_url(args)))
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        return _fail(args, EXIT_UNREACHABLE, f"cannot read calls from {_url(args)}: {exc}")
    calls = resp.json()["calls"]
    mocks = []
    for folder in folders:
        loaded = load_mock(folder)
        try:
            mine = [c for c in calls if c["mock"] == loaded.name]
            routes = [(m, p, "handler") for m, p in loaded.routes()]
            routes += [(s.pattern.method or "*", s.pattern.path, "stub") for s in loaded.stubs]

            def hit(method: str, template: str, mine: list[Any] = mine) -> int:
                return sum(
                    1 for c in mine
                    if method in ("*", c["request"]["method"])
                    and path_matches(template, c["request"]["path"])
                )

            route_rows = [{"method": m, "path": p, "kind": k, "calls": hit(m, p)}
                          for m, p, k in routes]
            call_rows = [{"method": cc.method, "path": cc.path, "source": cc.source,
                          "calls": hit(cc.method, cc.path)} for cc in loaded.config.client_calls]
            unknown = [c["request"]["method"] + " " + c["request"]["path"] for c in mine
                       if not any(c["request"]["method"] == cc.method
                                  and templates_overlap(cc.path, c["request"]["path"])
                                  for cc in loaded.config.client_calls)]
            mocks.append({
                "name": loaded.name,
                "routes": route_rows,
                "client_calls": call_rows,
                "never_called_routes": [r for r in route_rows if not r["calls"]],
                "never_exercised_call_sites": [r for r in call_rows if not r["calls"]],
                "calls_not_in_client_calls": sorted(set(unknown)),
            })
        finally:
            loaded.unload()

    def text() -> str:
        lines = []
        for m in mocks:
            lines.append(f"{m['name']}:")
            for r in m["routes"]:
                lines.append(f"  {'   ' if r['calls'] else '!! '}{r['kind']:7} {r['method']:6} "
                             f"{r['path']}  ({r['calls']} call(s))")
            for r in m["client_calls"]:
                lines.append(f"  {'   ' if r['calls'] else '!! '}call    {r['method']:6} "
                             f"{r['path']}  {r['source']}  ({r['calls']} call(s))")
            for u in m["calls_not_in_client_calls"]:
                lines.append(f"  ?? observed but not in client_calls: {u}")
        return "\n".join(lines)

    _out(args, {"ok": True, "mocks": mocks}, text)
    return EXIT_OK


def cmd_run(args: argparse.Namespace) -> int:
    import asyncio

    from mockyard.mocks.host import MockHost
    from mockyard.serve.supervisor import (
        Listener,
        https_listener,
        proxy_listener,
        serve_listeners,
    )
    from mockyard.serve.tls import ServeTLS, absolute_form
    from mockyard_emulators.core.app import ControlRuntime, build_control_app

    if args.detach:
        return cmd_run_detached(args)
    mocks_dir = Path(args.dir)
    folders = find_mock_folders(mocks_dir, args.names or None)
    runtime = None
    if args.no_journal:
        host = MockHost(None)
        app: Any = host
    else:
        state_root = Path(args.state_dir)
        runtime = ControlRuntime.create(journal_path=state_root / "journal.jsonl",
                                        state_dir=state_root / "state")
        journal = runtime.journal
        host = MockHost(None, sink=runtime.sink("mocks"), test_id=lambda: journal.test)
        app = build_control_app(runtime, mounts={"": host})
    if not args.names:
        host.mocks_dir = mocks_dir.resolve()
    for folder in folders:
        result = host.add_folder(folder)
        if result["status"] == "error":
            print(f"warning: {result['error']}", file=sys.stderr)
    if args.reload:
        host.start_polling(args.poll)
    base = f"http://{args.host}:{args.port}"
    tls = ServeTLS(Path(args.state_dir) / "ca")
    secure = https_listener(tls, "mocks", app, args.host, _https_port(args),
                            lambda info: _HostReporter(host))
    stop = asyncio.Event()
    loop: asyncio.AbstractEventLoop | None = None

    def request_stop() -> None:
        if loop is not None:
            loop.call_soon_threadsafe(stop.set)

    host.shutdown_hook = request_stop

    async def main() -> None:
        nonlocal loop
        loop = asyncio.get_running_loop()
        # lifespan is off in serve_listeners: start and stop the journal runtime here
        await serve_listeners(listeners, on_start=runtime.start if runtime else _nothing_async,
                              on_stop=runtime.stop if runtime else _nothing_async, stop=stop)

    proxy = proxy_listener(tls, absolute_form(app), args.host, _proxy_port(args),
                           lambda info: _HostReporter(host)).bind()
    listeners = [Listener("mocks", app, args.host, args.port).bind(), secure.bind(), proxy]
    host.tls_info = {"proxy": proxy.url, "https": {"mocks": secure.url}, **tls.endpoints()}
    print(f"mockyard mocks serving {', '.join(host.names()) or 'nothing'} on {base}", flush=True)
    print(f"  call with a Host header (curl -H 'Host: <name>' {base}/...) or {base}/_/<name>/...",
          flush=True)
    print(f"  HTTPS on {secure.url} with any hostname as SNI; trust {tls.files['ca']} "
          f"(curl --cacert {tls.files['ca']} --resolve <host>:{secure.port}:127.0.0.1 "
          f"https://<host>:{secure.port}/...)", flush=True)
    print(f"  proxy on {proxy.url}: run the application with `mockyard serve exec --url {base} "
          "-- <cmd>` and it reaches every mock by its real hostname, http:// and https://",
          flush=True)
    print(f"  control API {base}/__mocks/mocks"
          + (f"; state files under {Path(args.state_dir) / 'state'}" if runtime else ""),
          flush=True)
    print(f"  stop it: {stop_command(args.host, args.port)}", flush=True)
    print("  this command blocks while it serves; to run other commands meanwhile, start it "
          "with --detach (returns once the host answers)", flush=True)
    try:
        asyncio.run(main())
    finally:
        host.close()
        _remove_pid_file(Path(args.state_dir) / f"host-{args.port}.pid")
    return EXIT_OK


def _proxy_port(args: argparse.Namespace) -> int:
    if args.proxy_port is not None:
        return int(args.proxy_port)
    return 0 if args.port == 0 else args.port + 10


def _https_port(args: argparse.Namespace) -> int:
    from mockyard.serve.tls import https_port

    return https_port(args.port) if args.https_port is None else int(args.https_port)


async def _nothing_async() -> None:
    return None


class _HostReporter:
    """``mock run`` has no serve component: failed handshakes go straight to the host."""

    name = "mocks"

    def __init__(self, host: Any) -> None:
        self.tls_failed = host.tls_failed


def _remove_pid_file(path: Path) -> None:
    """Remove the ``run --detach`` pid file when it names this process (the host exits)."""
    try:
        if path.read_text().strip() == str(os.getpid()):
            path.unlink()
    except OSError:
        pass


def _host_at(url: str) -> dict[str, Any] | None:
    """The health answer of a Mockyard mock host at ``url``, or None when none answers."""
    try:
        resp = httpx.get(url + "/__mocks/healthz", timeout=1, trust_env=trust_env(url))
        data = resp.json()
    except (httpx.HTTPError, ValueError):
        return None
    return data if resp.status_code == 200 and isinstance(data, dict) and "mocks" in data else None


def _port_free(host: str, port: int) -> bool:
    import socket

    with socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET) as sock:
        try:
            sock.bind((host, port))
        except OSError:
            return False
    return True


def _tail(path: Path, lines: int = 20) -> str:
    try:
        return "\n".join(path.read_text(errors="replace").splitlines()[-lines:])
    except OSError:
        return ""


DETACH_TIMEOUT = 30.0


def cmd_run_detached(args: argparse.Namespace) -> int:
    """``mock run --detach``: start the host as a background process, return once it answers."""
    import subprocess
    import time

    find_mock_folders(Path(args.dir), args.names or None)  # bad input fails here, not in the log
    base = f"http://{args.host}:{args.port}"
    stop_cmd = stop_command(args.host, args.port)
    running = _host_at(base)
    if running is not None:
        return _fail(args, EXIT_PROBLEMS,
                     f"a Mockyard mock host already serves {base} (mocks: "
                     f"{', '.join(running.get('mocks') or []) or 'none'}); use it, or stop it "
                     f"first: `{stop_cmd}` (or pass another --port)")
    if not _port_free(args.host, args.port):
        return _fail(args, EXIT_PROBLEMS, f"port {args.port} on {args.host} is in use by "
                                          "another program; pass --port <free port>")
    state = Path(args.state_dir)
    state.mkdir(parents=True, exist_ok=True)
    log = (state / f"host-{args.port}.log").resolve()
    argv = [sys.executable, "-m", "mockyard.mocks", "run", *args.names, "--dir", args.dir,
            "--host", args.host, "--port", str(args.port), "--state-dir", args.state_dir,
            "--poll", str(args.poll)]
    argv += ["--https-port", str(args.https_port)] if args.https_port is not None else []
    argv += ["--proxy-port", str(args.proxy_port)] if args.proxy_port is not None else []
    argv += ["--reload"] if args.reload else []
    argv += ["--no-journal"] if args.no_journal else []
    with open(log, "w") as out:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out,
                                stderr=subprocess.STDOUT, start_new_session=True,
                                env={**os.environ, "PYTHONUNBUFFERED": "1"})
    deadline = time.monotonic() + DETACH_TIMEOUT
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return _fail(args, EXIT_PROBLEMS,
                         f"the mock host exited (code {proc.returncode}) before it answered; "
                         f"log {log}:\n{_tail(log)}")
        health = _host_at(base)
        if health is not None:
            (state / f"host-{args.port}.pid").write_text(f"{proc.pid}\n")
            data = {"ok": True, "url": base, "pid": proc.pid, "log": str(log),
                    "https": f"https://{args.host}:{_https_port(args)}",
                    "proxy": f"http://{args.host}:{_proxy_port(args)}",
                    "ca": str((state / "ca" / "ca.pem").resolve()),
                    "mocks": health.get("mocks") or [], "errors": health.get("errors") or {},
                    "stop": stop_cmd, "reload": bool(args.reload)}

            def text(data: dict[str, Any] = data) -> str:
                lines = [f"mockyard mocks serving {', '.join(data['mocks']) or 'nothing'} on "
                         f"{base} (pid {proc.pid}, in the background"
                         + (", reloading on changes" if args.reload else "") + ")",
                         f"  call with a Host header (curl -H 'Host: <name>' {base}/...) or "
                         f"{base}/_/<name>/...",
                         f"  HTTPS on {data['https']} (any hostname as SNI; trust {data['ca']})",
                         f"  proxy on {data['proxy']}: `mockyard serve exec --url {base} -- "
                         "<cmd>` reaches every mock by its real hostname",
                         f"  log: {log}",
                         f"  stop it: {stop_cmd}"]
                lines += [f"  warning: mock {n} failed to load: {e}"
                          for n, e in data["errors"].items()]
                return "\n".join(lines)

            _out(args, data, text)
            return EXIT_OK
        time.sleep(0.1)
    proc.terminate()
    return _fail(args, EXIT_PROBLEMS, f"the mock host did not answer {base}/__mocks/healthz "
                                      f"within {DETACH_TIMEOUT:.0f} s; stopped it. Log {log}:\n"
                                      + _tail(log))


def stop_command(host: str, port: int) -> str:
    """The exact `mock stop` for a host `mock run` serves on `host:port`."""
    if host == "127.0.0.1" and port == 8089:
        return "mockyard mock stop"
    if host in ("127.0.0.1", "localhost", "0.0.0.0"):
        return f"mockyard mock stop --port {port}"
    return f"mockyard mock stop --url http://{host}:{port}"


def cmd_stop(args: argparse.Namespace) -> int:
    import time

    if args.url and args.port:
        raise MockSpecError("give either --url or --port, not both")
    url = (f"http://127.0.0.1:{args.port}" if args.port else _url(args)).rstrip("/")
    try:
        resp = httpx.post(url + "/__mocks/shutdown", timeout=10, trust_env=trust_env(url))
    except httpx.HTTPError as exc:
        return _fail(args, EXIT_UNREACHABLE,
                     f"no mock host answers at {url} ({exc.__class__.__name__}): it is already "
                     "stopped, or runs elsewhere (`mock run` printed its `mock stop` command; "
                     "pass --port or --url)")
    if resp.status_code != 200:
        try:
            msg = resp.json().get("error") or resp.text
        except ValueError:
            msg = resp.text
        if resp.status_code == 404:
            msg = f"{url} is not a mock host started by `mockyard mock run` ({msg})"
        return _fail(args, EXIT_PROBLEMS, msg)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:  # wait until the port is free for the next `mock run`
        try:
            httpx.get(url + "/__mocks/healthz", timeout=1, trust_env=trust_env(url))
        except httpx.HTTPError:
            _out(args, {"ok": True, "url": url, "stopped": True},
                 lambda: f"stopped the mock host at {url}")
            return EXIT_OK
        time.sleep(0.1)
    return _fail(args, EXIT_PROBLEMS, f"the mock host at {url} accepted the shutdown but still "
                                      "answers after 15 s")


# ------------------------------------------------------------------------------- parser


def _add_commands(sub: Any) -> None:
    def common(p: argparse.ArgumentParser, *, dir_: bool = True) -> None:
        p.add_argument("--json", action="store_true", help="machine-readable output")
        if dir_:
            p.add_argument("--dir", default="mocks", help="mocks directory (default: mocks)")

    p = sub.add_parser("new", help="scaffold a mock folder that passes `check`")
    p.add_argument("name")
    p.add_argument("--hostname", action="append", default=[],
                   help="extra hostname this mock answers, http and https (repeatable); a URL "
                        "is accepted (https://api.vendor.com -> api.vendor.com; a non-443 TLS "
                        "port stays: https://host:8443)")
    p.add_argument("--proxy", metavar="BASE_URL",
                   help="start by recording the real service: forward and record every call "
                        "(then `capture`)")
    p.add_argument("--openapi", metavar="FILE",
                   help="start from an API description (OpenAPI 3.x or Swagger 2.0 file): "
                        "copied into the folder, calls answered from it")
    common(p)
    p.set_defaults(mock_func=cmd_new)

    url_help = f"mock host URL (default: $MOCKYARD_MOCKS_URL or {DEFAULT_URL})"
    p = sub.add_parser("capture", help="turn proxied (recorded) calls into recordings, stubs, "
                                       "handlers and client_calls")
    p.add_argument("name")
    p.add_argument("--url", help=url_help)
    p.add_argument("--calls-file", help="read call records from this JSON file (the output of "
                                        "`calls <name> --json`) instead of a running host")
    p.add_argument("--from-state", metavar="PATH",
                   help="read call records from journal/state files instead of a running host "
                        "(they outlive restarts and resets): `mock run`'s --state-dir, an "
                        "environment's share/state, or a .jsonl journal")
    p.add_argument("--write", action="store_true",
                   help="write recordings.yaml, stubs.yaml, mock.py (new or generated by "
                        "capture) and client_calls; without it nothing is written")
    p.add_argument("--generalise", action="store_true",
                   help="paths differing only in an id-like segment get one {param} stub")
    p.add_argument("--drop-proxy", action="store_true",
                   help="with --write: remove `proxy:` from mock.yaml")
    common(p)
    p.set_defaults(mock_func=cmd_capture)

    p = sub.add_parser("from-spec", help="propose stubs from the mock's API description")
    p.add_argument("name")
    p.add_argument("--operation", action="append", default=[],
                   help="operationId or 'METHOD /path' (repeatable; default: every operation "
                        "no handler or stub serves)")
    p.add_argument("--write", action="store_true", help="append the stubs to stubs.yaml")
    common(p)
    p.set_defaults(mock_func=cmd_from_spec)

    p = sub.add_parser("scan", help="propose client_calls from the application's source")
    p.add_argument("source", help="application source directory (or file) to scan")
    p.add_argument("--name", help="mock/service name: focuses the scan and lists mentions")
    p.add_argument("--base-url-hint", action="append", default=[],
                   help="base URL, hostname or setting name of the service (repeatable)")
    p.add_argument("--write", action="store_true",
                   help="merge high/medium proposals into mocks/<name>/mock.yaml (keeps "
                        "existing entries and comments)")
    common(p)
    p.set_defaults(mock_func=cmd_scan)

    p = sub.add_parser("check", help="import, self-test and validate mocks (no cluster)")
    p.add_argument("names", nargs="*")
    p.add_argument("--upstream-root", help="where upstream.repo paths resolve (default: the "
                   "parent of --dir, or $MOCKYARD_UPSTREAM_ROOT)")
    p.add_argument("--no-tests", action="store_true", help="skip self-tests")
    p.add_argument("--strict", action="store_true",
                   help="CI mode: warnings (stale upstream, unused routes, ...) also fail")
    common(p)
    p.set_defaults(mock_func=cmd_check)

    p = sub.add_parser("run", help="serve mocks locally with uvicorn")
    p.add_argument("names", nargs="*")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8089)
    p.add_argument("--proxy-port", type=int, default=None,
                   help="the proxy port for `mockyard serve exec --url` (default: --port + 10)")
    p.add_argument("--https-port", type=int, default=None,
                   help="HTTPS port, any hostname as SNI (default: --port + 100); the CA is "
                        "<state-dir>/ca/ca.pem")
    p.add_argument("--reload", action="store_true", help="re-import mocks when files change")
    p.add_argument("--poll", type=float, default=1.0, help="reload poll interval in seconds")
    p.add_argument("--state-dir", default=".mockyard/mocks-local",
                   help="journal + state files (default: .mockyard/mocks-local)")
    p.add_argument("--no-journal", action="store_true", help="do not write a journal")
    p.add_argument("--detach", action="store_true",
                   help="run in the background: return once the host answers, printing its "
                        "URL, pid, log file and stop command (pairs with `mock stop`)")
    common(p)
    p.set_defaults(mock_func=cmd_run)

    p = sub.add_parser("accept", help="accept handlers `capture` generated, as they are",
                       description="`mock check --strict` warns (capture_review_left) while a "
                       "handler capture generated into mock.py is unchanged. Accept one when the "
                       "recorded values are all the application can ask for. Without ROUTE, "
                       "every unchanged generated handler.")
    p.add_argument("name")
    p.add_argument("routes", nargs="*", metavar="ROUTE", help='e.g. "GET /v1/items/{item_id}"')
    common(p)
    p.set_defaults(mock_func=cmd_accept)

    p = sub.add_parser("stop", help="stop a host started with `mock run` (no kill needed)",
                       description="Asks the host to exit (POST /__mocks/shutdown): it flushes "
                       "its journal and frees the port. Only `mock run` hosts accept it; the "
                       "mocks container of an environment refuses.")
    p.add_argument("--port", type=int, help="the port `mock run` serves on (127.0.0.1)")
    p.add_argument("--url", help=f"mock host URL (default: $MOCKYARD_MOCKS_URL or {DEFAULT_URL})")
    common(p, dir_=False)
    p.set_defaults(mock_func=cmd_stop)

    p = sub.add_parser("calls", help="show calls recorded by a running host and its journal",
                       description="Reads the running host's calls and the journal files under "
                       "--state-dir (they outlive restarts and resets; the host's records win "
                       "where both have a call). With --unmatched, each unmatched call is "
                       "replayed against the mock folder as it is now: one it answers is shown "
                       "as `answered now` and no longer counts.")
    p.add_argument("name")
    p.add_argument("--unmatched", action="store_true",
                   help="only unmatched calls, with ready-to-paste fixes (exit 1 if any is "
                        "still missing from the mock)")
    p.add_argument("--url", help=f"mock host URL (default: $MOCKYARD_MOCKS_URL or {DEFAULT_URL})")
    p.add_argument("--state-dir", default=".mockyard/mocks-local",
                   help="`mock run`'s --state-dir, or an environment's share/state: its journal "
                        "adds calls a restart or reset removed (default: .mockyard/mocks-local)")
    p.add_argument("--from-state", metavar="PATH",
                   help="read only journal/state files (no running host needed)")
    common(p)
    p.set_defaults(mock_func=cmd_calls)

    p = sub.add_parser("coverage", help="routes and call sites exercised by recorded calls")
    p.add_argument("names", nargs="*")
    p.add_argument("--url", help=f"mock host URL (default: $MOCKYARD_MOCKS_URL or {DEFAULT_URL})")
    common(p)
    p.set_defaults(mock_func=cmd_coverage)

    p = sub.add_parser("stamp", help="record upstream source and API description hashes "
                                     "in mock.yaml")
    p.add_argument("name")
    p.add_argument("--upstream-root")
    common(p)
    p.set_defaults(mock_func=cmd_stamp)


def register(subparsers: Any) -> argparse.ArgumentParser:
    """Add ``mock`` with its subcommands to an argparse subparsers object."""
    parser = subparsers.add_parser("mock", help="project mocks: new, capture, from-spec, "
                                                "check, run, stop, calls, ...",
                                   epilog=MOCK_START_HERE, formatter_class=_RAW)
    _add_commands(parser.add_subparsers(dest="mock_command", required=True, metavar="command"))
    parser.set_defaults(func=dispatch)
    return parser


def dispatch(args: argparse.Namespace) -> int:
    """Run the selected subcommand, mapping input errors to exit code 2."""
    try:
        return int(args.mock_func(args))
    except MockSpecError as exc:
        return _fail(args, EXIT_INPUT, str(exc))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mockyard mock", description=__doc__.splitlines()[0],
                                     epilog=MOCK_START_HERE, formatter_class=_RAW)
    _add_commands(parser.add_subparsers(dest="mock_command", required=True, metavar="command"))
    args = parser.parse_args(argv)
    return dispatch(args)
