"""``mockyard mock check``: validate mock folders with no cluster and no network.

Per mock: import it, list routes, run its self-tests, check client call sites against routes,
replay ``recordings.yaml`` against the mock, check routes (and, with the ``validate`` extra,
responses) against the API description, and check provenance (upstream source hashes, the
spec's hash, recording dates). Returns plain dicts (the CLI prints them as JSON).
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from starlette.testclient import TestClient

from mockyard.mocks.loader import LoadedMock, is_mock_folder, load_mock
from mockyard.mocks.recordings import RECORDINGS_FILE, Recordings, load_recordings, replay
from mockyard.mocks.spec import (
    REDACTED,
    MockConfig,
    MockSpecError,
    normalize_template,
    path_matches,
    templates_overlap,
)


@dataclass
class Observed:
    method: str
    path: str
    status: int
    body: Any
    source: str


@dataclass
class Report:
    name: str
    folder: Path
    issues: list[dict[str, Any]] = field(default_factory=list)
    routes: list[dict[str, Any]] = field(default_factory=list)
    tests: dict[str, Any] = field(default_factory=lambda: {"passed": 0, "failed": []})
    observed: list[Observed] = field(default_factory=list)
    uncovered: list[tuple[str, str]] = field(default_factory=list)
    recordings: Recordings | None = None
    replay: dict[str, Any] | None = None

    def add(self, level: str, code: str, message: str, hint: str | None = None) -> None:
        issue = {"level": level, "code": code, "message": message}
        if hint:
            issue["hint"] = hint
        self.issues.append(issue)

    @property
    def ok(self) -> bool:
        return not any(i["level"] == "error" for i in self.issues)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "folder": str(self.folder),
            "ok": self.ok,
            "routes": self.routes,
            "tests": self.tests,
            **({"replay": self.replay} if self.replay is not None else {}),
            "issues": self.issues,
        }


def find_mock_folders(mocks_dir: Path, names: list[str] | None = None) -> list[Path]:
    if not mocks_dir.is_dir():
        raise MockSpecError(
            f"mocks directory {mocks_dir} does not exist; pass --dir or create a mock with "
            "`mockyard mock new <name>`"
        )
    folders = sorted(p for p in mocks_dir.iterdir() if is_mock_folder(p))
    if names:
        by_name = {p.name: p for p in folders}
        missing = [n for n in names if n not in by_name]
        if missing:
            raise MockSpecError(
                f"no mock folder {', '.join(missing)} in {mocks_dir}; found: "
                f"{', '.join(by_name) or 'none'}"
            )
        folders = [by_name[n] for n in names]
    return folders


def claimed_ports(mocks_dir: Path | None, *, tls: bool = False) -> list[int]:
    """The ports besides 80 that the mocks in `mocks_dir` claim (`hostnames: [host:port]`),
    or with ``tls`` the TLS ports besides 443 (`https://host:port`); a mock.yaml that does
    not load claims none (the host reports it)."""
    if mocks_dir is None or not mocks_dir.is_dir():
        return []
    ports: set[int] = set()
    for folder in find_mock_folders(mocks_dir):
        try:
            cfg = MockConfig.load(folder)
        except MockSpecError:
            continue
        ports.update(cfg.tls_ports if tls else cfg.ports)
    return sorted(ports)


def default_upstream_root(mocks_dir: Path) -> Path:
    env = os.environ.get("MOCKYARD_UPSTREAM_ROOT")
    return Path(env) if env else mocks_dir.resolve().parent


def check_all(
    mocks_dir: Path,
    names: list[str] | None = None,
    *,
    upstream_root: Path | None = None,
    project_root: Path | None = None,
    run_tests: bool = True,
) -> dict[str, Any]:
    started = time.perf_counter()
    root = upstream_root or default_upstream_root(mocks_dir)
    project = project_root or mocks_dir.resolve().parent
    reports = [
        check_mock(folder, upstream_root=root, project_root=project, run_tests=run_tests)
        for folder in find_mock_folders(mocks_dir, names)
    ]
    return {
        "ok": all(r.ok for r in reports),
        "duration_ms": round((time.perf_counter() - started) * 1000, 1),
        "mocks": [r.to_dict() for r in reports],
    }


def check_mock(
    folder: Path,
    *,
    upstream_root: Path,
    project_root: Path,
    run_tests: bool = True,
) -> Report:
    report = Report(folder.name, folder)
    try:
        loaded = load_mock(folder)
    except MockSpecError as exc:
        report.add("error", "import_error", str(exc), "fix the error, then re-run check")
        return report
    report.name = loaded.name
    try:
        try:
            report.recordings = load_recordings(loaded.folder)
        except MockSpecError as exc:
            report.add("error", "recordings_invalid", str(exc),
                       f"fix {RECORDINGS_FILE} (or regenerate it with `mockyard mock capture`)")
        report.routes = _routes(loaded)
        generated = _check_generated(loaded, report)
        _check_redacted(loaded, report)
        if run_tests:
            _run_self_tests(loaded, report, generated)
        _check_coverage(loaded, report, project_root)
        if run_tests:
            _check_replay(loaded, report)
            _check_writes(loaded, report)
            _check_success_recorded(loaded, report)
        _check_openapi(loaded, report)
        _check_provenance(loaded, report, upstream_root)
    finally:
        loaded.unload()
    return report


def _routes(loaded: LoadedMock) -> list[dict[str, Any]]:
    routes = [{"method": m, "path": p, "kind": "handler"} for m, p in loaded.routes()]
    routes += [
        {"method": s.pattern.method or "*", "path": s.pattern.path, "kind": "stub"}
        for s in loaded.stubs
    ]
    if loaded.config.proxy:
        routes.append({"method": "*", "path": "/*", "kind": "proxy", "target": loaded.config.proxy})
    if loaded.config.spec_fallback:
        routes.append({"method": "*", "path": "/*", "kind": "spec", "spec": loaded.config.openapi})
    return routes


# ------------------------------------------------------------------------------ self-tests


def _run_self_tests(loaded: LoadedMock, report: Report, generated: set[str]) -> None:
    test_file = loaded.folder / "test_mock.py"
    if not test_file.is_file():
        if loaded.package is None:
            return  # stubs/proxy/spec only: nothing for self-tests to exercise
        written = (["an ASGI app"] if loaded.opaque else
                   [f"{m} {p}" for m, p in loaded.routes() if f"{m} {p}" not in generated])
        if not written:  # only handlers `capture` generated (capture_review_left covers them)
            report.add("info", "no_self_tests",
                       f"no test_mock.py; the {RECORDINGS_FILE} replay checks the generated "
                       "handlers")
            return
        shown = ", ".join(written[:4]) + (f" (+{len(written) - 4} more)"
                                          if len(written) > 4 else "")
        report.add("warning", "no_self_tests",
                   f"no test_mock.py, and mock.py has hand-written handlers: {shown}",
                   "add test_mock.py with a test per flow you wrote (`def test_x(client): "
                   "assert client.get(...).json() == ...`), with values from the real "
                   "service's examples or recordings: `mockyard docs mocks#self-tests-testmockpy`")
        return
    if loaded.package is None:
        report.add("warning", "no_self_tests", "test_mock.py ignored: the mock has no mock.py")
        return

    try:
        module = loaded.import_submodule("test_mock")
    except Exception as exc:
        report.add("error", "test_import_error",
                   f"test_mock.py failed to import: {type(exc).__name__}: {exc}",
                   "self-tests take `mock` and/or `client` arguments; they need no imports "
                   "of mock.py")
        return
    tests = [
        (name, fn) for name, fn in vars(module).items()
        if name.startswith("test") and inspect.isfunction(fn)
        and fn.__module__ == module.__name__
    ]
    if not tests:
        report.add("warning", "no_self_tests", "test_mock.py defines no test_* functions")
    try:
        for name, fn in tests:
            loaded.reset()
            error = _run_one(fn, loaded, report)
            if error is None:
                report.tests["passed"] += 1
            else:
                report.tests["failed"].append({"name": name, "error": error})
                report.add("error", "test_failed", f"self-test {name} failed: {error}")
    finally:
        loaded.reset()


def self_test_client(loaded: LoadedMock) -> tuple[TestClient, Any]:
    """The ``client`` of a self-test: the mock served as the host serves it (handlers, then
    ``stubs.yaml``, then the spec fallback, else a 501), in-process and never through the
    proxy. Returns the client and the host, whose ``_calls`` record what the test sent."""
    from mockyard.mocks.host import offline_host

    host = offline_host(loaded)
    return TestClient(host, base_url=f"http://{loaded.name}"), host


def _run_one(fn: Callable[..., Any], loaded: LoadedMock, report: Report) -> str | None:
    params = list(inspect.signature(fn).parameters)
    unknown = [p for p in params if p not in ("mock", "client")]
    if unknown:
        return (f"unsupported argument(s) {', '.join(unknown)}; self-tests may take only "
                "`mock` and `client`")
    client: TestClient | None = None
    host: Any = None
    try:
        kwargs: dict[str, Any] = {}
        if "mock" in params:
            if loaded.mock is None:
                return "`mock` argument needs mock.py to export `mock = Mock(...)`"
            kwargs["mock"] = loaded.mock
        if "client" in params:
            client, host = self_test_client(loaded)
            kwargs["client"] = client
        result = fn(**kwargs)
        if inspect.isawaitable(result):
            return "self-tests must be plain (sync) functions"
    except Exception as exc:
        frames = [f for f in traceback.extract_tb(exc.__traceback__)
                  if f.filename.startswith(str(loaded.folder))]
        at = f" ({Path(frames[-1].filename).name}:{frames[-1].lineno})" if frames else ""
        detail = str(exc) or (frames[-1].line if frames else "")
        raised = [c for c in (host._calls if host is not None else []) if c.error]
        if raised:  # the host turns a handler's exception into a 500; say which
            detail += (f" (the handler for {raised[-1].method} {raised[-1].path} raised "
                       f"{raised[-1].error})")
        return f"{type(exc).__name__}{at}: {detail}"
    finally:
        if client is not None:
            client.close()
        for call in host._calls if host is not None else []:
            ctype = call.response_headers.get("content-type", "")
            body = call.response_body if "json" in ctype else None
            report.observed.append(Observed(call.method, call.path, call.status, body,
                                            "self-test"))
    return None


# ------------------------------------------------------------------------------ coverage


def _method_ok(route_method: str, call_method: str) -> bool:
    return route_method in ("*", call_method) or (route_method == "GET" and call_method == "HEAD")


def _check_coverage(loaded: LoadedMock, report: Report, project_root: Path) -> None:
    config = loaded.config
    served = [r for r in report.routes if r["kind"] in ("handler", "stub")]
    proxy = bool(config.proxy)
    if loaded.opaque:
        report.add("warning", "opaque_app",
                   "mock.py exports an ASGI app without a route list; call-site coverage "
                   "cannot be checked", "use mockyard.mocks.Mock or a Starlette app")
    if proxy:
        report.add("warning", "proxy_enabled",
                   f"calls no handler or stub answers are forwarded to {config.proxy}",
                   f"capture them (`mockyard mock capture {config.name} --write`), then delete "
                   "`proxy:` from mock.yaml so tests never reach the real service")
    spec_ops = loaded.spec if config.spec_fallback else None
    for call in config.client_calls:
        covered = proxy or loaded.opaque or any(
            _method_ok(r["method"], call.method) and templates_overlap(r["path"], call.path)
            for r in served
        )
        if not covered and spec_ops is not None:
            from mockyard.mocks.openapi import find_operation

            op = find_operation(spec_ops, call.method, call.path)
            if op is not None:
                covered = True
                ident = op.operation_id or op.label
                report.add("warning", "spec_synthesised",
                           f"client call {call.method} {call.path} is answered with a body "
                           f"synthesised from {config.openapi} ({op.label})",
                           f"`mockyard mock from-spec {config.name} --operation '{ident}' "
                           "--write`, then make the stub realistic")
        if not covered:
            report.uncovered.append((call.method, call.path))
            report.add(
                "error",
                "uncovered_call",
                f"client call {call.method} {call.path} ({call.source}) is not served by any "
                "handler or stub",
                f'add @mock.{call.method.lower()}("{call.path}") to mock.py or a stub to '
                "stubs.yaml",
            )
        file_part = call.source.rsplit(":", 1)[0] if ":" in call.source else call.source
        if call.recorded or call.lever:
            continue
        if file_part and not (project_root / file_part).is_file():
            found = _find_source(project_root, file_part)
            line = call.source[len(file_part):]
            hint = "client_calls[].source is relative to the application's root"
            if found:
                hint += f": source: {found}{line}"
            report.add("warning", "call_site_missing",
                       f"call site {call.source} not found under {project_root}"
                       + (f"; did you mean {found}{line}?" if found else ""), hint)
    if not config.client_calls:
        report.add("warning", "no_client_calls", "mock.yaml lists no client_calls",
                   "record every call the application makes (method, path, source)")
        return
    for r in served:
        used = any(
            _method_ok(r["method"], c.method) and templates_overlap(r["path"], c.path)
            for c in config.client_calls
        )
        if not used:
            report.add("warning", "unused_route",
                       f"{r['kind']} {r['method']} {r['path']} is not used by any client call",
                       "remove it, or add the call site that uses it to client_calls")


_SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "__pycache__", "build",
                        "target", "dist", ".gradle", ".mockyard", ".idea"})


def _find_source(root: Path, rel: str, limit: int = 20000) -> str | None:
    """The one file under ``root`` whose path ends with ``rel`` (or, failing that, has its
    name), relative to ``root``; None when there is none or several."""
    want = Path(rel.lstrip("./")).parts
    if not want:
        return None
    by_suffix, by_name, seen = [], [], 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        for name in filenames:
            seen += 1
            if seen > limit:
                return None
            if name != want[-1]:
                continue
            path = Path(dirpath, name).relative_to(root)
            (by_suffix if path.parts[-len(want):] == want else by_name).append(path.as_posix())
    hits = by_suffix or by_name
    return hits[0] if len(hits) == 1 else None


# ------------------------------------------------------------------------------- replay


_REPLAY_HINTS = {
    "replay_status": "the mock answers a different status than the real service did; fix the "
                     "handler or stub ({file} {id} is the recorded exchange)",
    "replay_body": "return a JSON body like the recorded one ({file} {id})",
    "replay_missing_field": "return the field the real service returns ({file} {id})",
    "replay_type": "return the same JSON type as the real service ({file} {id})",
    "replay_extra_field": "drop the field, or if the service returns it in other cases, keep "
                          "it and add the path to `ignore:` of {id} in {file}",
    "replay_length": "return as many items as the recording, or add the list path to "
                     "`ignore:` of {id} in {file}",
    "replay_value": "return the recorded value, or add the path to `ignore:` of {id} in {file} "
                    "if it legitimately differs",
}


def _check_replay(loaded: LoadedMock, report: Report) -> None:
    recordings = report.recordings
    if recordings is None or not recordings.items:
        return
    try:
        results = replay(loaded, recordings,
                         after=lambda client, res: _check_lookups(loaded, report, client, res))
    except Exception as exc:  # a broken mock must not crash check
        report.add("error", "replay_failed", f"replaying {RECORDINGS_FILE} failed: "
                   f"{type(exc).__name__}: {exc}")
        return
    proxy = loaded.config.proxy
    counts = {"recordings": len(results), "faithful": 0, "different": 0, "unserved": 0}
    for res in results:
        rec = res.recording
        if res.matched_by == "none":
            counts["unserved"] += 1
            if proxy:
                report.add("warning", "replay_unserved",
                           f"recording {rec.label}: only the proxy answers it",
                           f"`mockyard mock capture {loaded.name} --write` proposes a stub")
            elif not any(m == rec.method and path_matches(p, rec.path)
                         for m, p in report.uncovered):
                report.add("error", "replay_unserved",
                           f"recording {rec.label}: the mock has no route for it (501)",
                           f"`mockyard mock capture {loaded.name}` proposes a stub, or add a "
                           "handler")
            continue
        if isinstance(res.body, dict | list):
            report.observed.append(Observed(rec.method, res.path, res.status, res.body,
                                            f"replay of {RECORDINGS_FILE} #{rec.id}"))
        if not any(d.level in ("error", "warning") for d in res.diffs):
            counts["faithful"] += 1
        else:
            counts["different"] += 1
        shown = sorted(res.diffs, key=lambda d: ("error", "warning", "info").index(d.level))
        for d in shown[:MAX_SHOWN]:
            hint = _REPLAY_HINTS.get(d.code)
            report.add(d.level, d.code, f"recording {rec.label} ({res.matched_by}): {d.message}",
                       hint.format(file=RECORDINGS_FILE, id=f"#{rec.id}") if hint else None)
            report.issues[-1]["recording"] = rec.id
        if len(shown) > MAX_SHOWN:
            report.add("info", "replay_more",
                       f"recording {rec.label}: {len(shown) - MAX_SHOWN} more difference(s) "
                       "not shown (fix the ones above first)")
    report.replay = counts


MAX_SHOWN = 5
MAX_PROBES = 200


# ------------------------------------------------------------------------------- lookups


def _lookup_templates(loaded: LoadedMock, report: Report) -> list[str]:
    """GET templates ending in a ``{param}`` that the mock serves or the application calls."""
    found = [r["path"] for r in report.routes
             if r["kind"] in ("handler", "stub") and _method_ok(r["method"], "GET")]
    found += [c.path for c in loaded.config.client_calls if c.method == "GET"]
    out = []
    for t in found:
        last = t.rstrip("/").rsplit("/", 1)[-1]
        if last.startswith("{") and last.endswith("}") and t.count("{") == 1:
            out.append(t)
    return list(dict.fromkeys(out))


def _key_candidates(param: str) -> list[str]:
    parts = param.split("_")
    camel = parts[0] + "".join(p.title() for p in parts[1:])
    return list(dict.fromkeys([param, camel, parts[-1]]))


def _check_lookups(loaded: LoadedMock, report: Report, client: Any,
                   results: list[Any]) -> None:
    """``lookup_partial``: a ``{param}`` lookup that does not know ids the mock's own list
    responses (or the recorded ones) return, e.g. ``GET /v2/products`` listing ``KIT-1002``
    while ``GET /v2/products/KIT-1002`` answers 404 or 501. Probed after the replay, with the
    state it left."""
    import urllib.parse

    from mockyard.mocks.capture import _list_items

    recs = report.recordings.items if report.recordings else []
    for template in _lookup_templates(loaded, report):
        parent, _, last = template.rstrip("/").rpartition("/")
        param = last[1:-1].split(":")[0]
        bodies: list[tuple[str, Any]] = []
        for res in results:
            rec = res.recording
            if rec.method != "GET" or not (rec.path == parent or path_matches(parent, rec.path)):
                continue
            # the mock's own list answer first: a stateful mock lists the ids it made, and
            # the recorded ids (made by the real service) mean nothing to it
            if 200 <= res.status < 300:
                bodies.append((f"the mock's answer to recording #{rec.id}", res.body))
            elif 200 <= rec.status < 300:
                bodies.append((f"recording #{rec.id}", rec.response_body))
        if not bodies:
            continue
        looked_up = [urllib.parse.unquote(r.path.rstrip("/").rsplit("/", 1)[-1]) for r in recs
                     if r.method == "GET" and 200 <= r.status < 300
                     and path_matches(template, r.path) and r.path != parent]
        values: dict[str, dict[str, str]] = {}  # field -> {value: where}
        for where, body in bodies:
            for _, _, item in _list_items(body):
                for k, v in item.items():
                    if isinstance(v, str | int) and not isinstance(v, bool):
                        values.setdefault(k, {}).setdefault(str(v), where)
        key = next((k for k in values if set(looked_up) & set(values[k])), None)
        if key is None:
            key = next((k for k in _key_candidates(param) if k in values), None)
        if key is None:
            continue
        headers = next((dict(r.request_headers) for r in recs
                        if r.method == "GET" and path_matches(template, r.path)), None)
        if headers is None:
            headers = next((dict(r.request_headers) for r in recs
                            if r.method == "GET" and r.path == parent), {})
        unknown: list[tuple[str, int]] = []
        listed = list(values[key])[:MAX_PROBES]
        for value in listed:
            path = parent + "/" + urllib.parse.quote(value, safe="")
            try:
                status = client.get(path, headers=headers).status_code
            except Exception:  # a broken handler is reported by the replay itself
                status = 500
            if not 200 <= status < 300:
                unknown.append((value, status))
        if not unknown:
            continue
        shown = ", ".join(f"{v} ({s})" for v, s in unknown[:4]) + (
            f", +{len(unknown) - 4} more" if len(unknown) > 4 else "")
        report.add(
            "warning", "lookup_partial",
            f"GET {template}: {len(unknown)} of {len(listed)} {key} values the mock's own GET "
            f"{parent} returns (replaying the recorded list requests) are not found: {shown}",
            "the mock is a tape: serve the list and the lookup from one collection in mock.py "
            "(a table built from the recorded list items), or record every listed id through "
            "the proxy; an id outside the collection gets the service's recorded error, and "
            "501 is only for a route or query that was not recorded")


# --------------------------------------------------------------------------- write probe

_TOTAL_KEYS = ("total", "total_count", "totalCount", "count", "total_items", "totalItems",
               "totalElements", "total_results", "totalResults", "totalSize")
_LIMIT_KEYS = ("per_page", "perPage", "page_size", "pageSize", "limit", "size", "page[size]")
_REFERENCE_KEY = re.compile(r"(?:^|_)(?:id|ids|ref)$|(?:Id|Ids|Ref)$|^(?:type|kind|status|"
                            r"state|currency|country|locale|lang|language|role)$")
PROBE_SUFFIX = "-probe"


def _total(body: Any) -> tuple[int | None, str]:
    """``(count, how)`` of a list response: its total field, else the number of list items."""
    if isinstance(body, dict):
        for key in _TOTAL_KEYS:
            if isinstance(body.get(key), int) and not isinstance(body.get(key), bool):
                return body[key], f"$.{key}"
        for meta in ("meta", "pagination", "page_info", "pageInfo", "paging"):
            inner = body.get(meta)
            if isinstance(inner, dict):
                for key in _TOTAL_KEYS:
                    if isinstance(inner.get(key), int) and not isinstance(inner.get(key), bool):
                        return inner[key], f"$.{meta}.{key}"
        lists = [v for v in body.values() if isinstance(v, list)]
        if len(lists) == 1:
            return len(lists[0]), "items"
        return None, ""
    if isinstance(body, list):
        return len(body), "items"
    return None, ""


def _changeable(request: Any, response: Any) -> dict[str, str]:
    """Top-level string fields of a create's body that look unique to the record (a name, a
    sku, a code) and that the recorded 2xx response echoes at the same key: ``{key: value}``.
    References to other records (``*_id``, ``*Ref``) and enum-like fields are left alone, so
    the changed body passes the same validation as the recorded one."""
    if not isinstance(request, dict) or not isinstance(response, dict):
        return {}
    out = {}
    for key, value in request.items():
        if (isinstance(value, str) and len(value) >= 3 and response.get(key) == value
                and not _REFERENCE_KEY.search(key) and not re.fullmatch(r"[a-z_]{1,16}", value)):
            out[key] = value
    return out


def _detail_template(report: Report, collection: str) -> str | None:
    for r in report.routes:
        if r["kind"] not in ("handler", "stub") or not _method_ok(r["method"], "GET"):
            continue
        parent, _, last = r["path"].rstrip("/").rpartition("/")
        if parent == collection and last.startswith("{") and last.endswith("}"):
            return r["path"]
    return None


def _serves(loaded: LoadedMock, method: str, path: str) -> bool:
    return (loaded.handler_route(method, path) is not None
            or loaded.stub_for(method, path, {}, None) is not None)


def _check_writes(loaded: LoadedMock, report: Report) -> None:
    """``write_not_modelled``: a recorded 2xx ``POST <collection>`` must be a write in the mock,
    not a replay. On fresh state: read the list's count, POST the recorded body with its
    unique-looking string fields changed, and require a 2xx that returns the changed values,
    an id the detail route answers, and a list one longer."""
    import urllib.parse

    from starlette.testclient import TestClient

    from mockyard.mocks.host import offline_host

    recs = report.recordings.items if report.recordings else []
    done: set[str] = set()
    for rec in recs:
        if (rec.method != "POST" or not 200 <= rec.status < 300 or rec.query
                or not isinstance(rec.request_body, dict) or rec.path in done):
            continue
        collection = rec.path.rstrip("/")
        detail = _detail_template(report, collection)
        lists = _serves(loaded, "GET", collection)
        if detail is None and not lists:
            continue
        done.add(rec.path)
        list_rec = next((r for r in recs if r.method == "GET" and r.path.rstrip("/") == collection
                         and 200 <= r.status < 300), None)
        get_headers = dict(list_rec.request_headers) if list_rec else {
            k: v for k, v in rec.request_headers.items() if k != "content-type"}
        list_path = collection + (f"?{list_rec.query}" if list_rec and list_rec.query else "")
        changes = {k: v + PROBE_SUFFIX for k, v in _changeable(rec.request_body,
                                                                rec.response_body).items()}
        problems: list[str] = []
        try:
            host = offline_host(loaded)
            loaded.reset()
            with TestClient(host, base_url=f"http://{loaded.name}") as client:
                before = after = None
                how = ""
                if lists:
                    r = client.get(list_path, headers=get_headers)
                    if 200 <= r.status_code < 300:
                        before, how = _total(_json(r))
                body, sent = {**rec.request_body, **changes}, "changed"
                r = client.post(rec.path, json=body, headers=dict(rec.request_headers))
                if not 200 <= r.status_code < 300 and changes:
                    body, sent = rec.request_body, "recorded"
                    r = client.post(rec.path, json=body, headers=dict(rec.request_headers))
                if not 200 <= r.status_code < 300:
                    tried = (f"with changed {', '.join(changes)} and as recorded " if changes
                             else "")
                    report.add("info", "write_probe_skipped",
                               f"POST {rec.path} (recording #{rec.id}): the recorded create "
                               f"{tried}got {r.status_code} on fresh state, so the write probe "
                               "could not run")
                    continue
                created = _json(r)
                label = ", ".join(f"{k} {v!r}" for k, v in changes.items())
                if sent == "changed" and changes:
                    wrong = [(k, created.get(k) if isinstance(created, dict) else None)
                             for k, v in changes.items()
                             if not isinstance(created, dict) or created.get(k) != v]
                    if wrong:
                        problems.append(
                            f"a create with {label} answered "
                            + ", ".join(f"{k} {got!r}" for k, got in wrong)
                            + (" (the recorded values)" if all(
                                got == rec.request_body.get(k) for k, got in wrong) else ""))
                if detail is not None:
                    param = detail.rstrip("/").rsplit("/", 1)[-1][1:-1].split(":")[0]
                    keys = [k for k in (*_key_candidates(param), "id") if isinstance(
                        created, dict) and isinstance(created.get(k), str | int)
                        and not isinstance(created.get(k), bool)]
                    if keys:
                        new_id = str(created[keys[0]])
                        g = client.get(f"{collection}/{urllib.parse.quote(new_id, safe='')}",
                                       headers=get_headers)
                        if not 200 <= g.status_code < 300:
                            problems.append(f"GET {collection}/{new_id} (the id the create "
                                            f"returned) answered {g.status_code}")
                        elif sent == "changed" and changes and isinstance(_json(g), dict) and any(
                                _json(g).get(k) != v for k, v in changes.items()):
                            problems.append(f"GET {collection}/{new_id} does not return the "
                                            f"created {', '.join(changes)}")
                if lists and before is not None:
                    r = client.get(list_path, headers=get_headers)
                    after, _ = _total(_json(r)) if 200 <= r.status_code < 300 else (None, "")
                    full = how == "items" and list_rec is not None and any(
                        str(before) == v for k, v in urllib.parse.parse_qsl(list_rec.query)
                        if k in _LIMIT_KEYS)
                    if after != before + 1 and not full:
                        what = "item count" if how == "items" else f"total {how}"
                        problems.append(f"GET {list_path} {what} went {before} -> {after}, "
                                        f"not {before + 1}")
        except Exception as exc:  # a broken handler is reported by the replay and self-tests
            problems.append(f"the probe failed: {type(exc).__name__}: {exc}")
        finally:
            loaded.reset()
        if problems:
            report.add(
                "warning", "write_not_modelled",
                f"POST {rec.path} (recording #{rec.id}) is not a write in the mock: on fresh "
                "state, " + "; ".join(problems),
                "model the create in mock.py: store the new record in mock.state with a new id "
                "and serve the list and the lookup from that collection (a recorded create "
                "replayed alone is a tape): `mockyard docs workflows/add-a-mock#writes`")


def _json(resp: Any) -> Any:
    try:
        return resp.json()
    except ValueError:
        return None


# ------------------------------------------------------------------ success not recorded


def _route_groups(loaded: LoadedMock, report: Report) -> dict[tuple[str, str], list[Any]]:
    """Recordings by the call they belong to: each ``client_calls`` entry, else the served
    route template that matches, else the exact path."""
    recs = report.recordings.items if report.recordings else []
    groups: dict[tuple[str, str], list[Any]] = {
        (c.method, c.path): [] for c in loaded.config.client_calls}
    templates = [(r["method"], r["path"]) for r in report.routes
                 if r["kind"] in ("handler", "stub")]
    for rec in recs:
        key = next(((c.method, c.path) for c in loaded.config.client_calls
                    if c.method == rec.method and path_matches(c.path, rec.path)), None)
        if key is None:
            key = next(((rec.method, t) for m, t in templates
                        if _method_ok(m, rec.method) and path_matches(t, rec.path)),
                       (rec.method, rec.path))
        groups.setdefault(key, []).append(rec)
    return groups


def _check_success_recorded(loaded: LoadedMock, report: Report) -> None:
    """``success_not_recorded``: a call of the application has recordings, all errors, and
    neither a stub nor a self-test (nor the replay) shows the mock answering it with a 2xx."""
    from mockyard.mocks.generated import replaying_routes

    source = loaded.folder / "mock.py"
    replaying = replaying_routes(source.read_text()) if source.is_file() else set()
    for (method, template), recs in _route_groups(loaded, report).items():
        if not recs or any(200 <= r.status < 300 for r in recs):
            continue
        if any(o.method == method and 200 <= o.status < 300 and path_matches(template, o.path)
               for o in report.observed):
            continue
        if any(s.pattern.method in (method, None) and templates_overlap(s.pattern.path, template)
               and 200 <= s.response.status < 300 for s in loaded.stubs):
            continue
        statuses = ", ".join(str(s) for s in sorted({r.status for r in recs}))
        route = loaded.handler_route(method, recs[0].path)
        catch_all = [s for s in loaded.stubs if s.pattern.method in (method, None)
                     and path_matches(s.pattern.path, recs[0].path)
                     and not s.pattern.json_paths and not s.pattern.headers]
        if route is None and catch_all:
            answer = f"every request gets the recorded {catch_all[0].response.status}"
        elif route is None or f"{method} {route}" in replaying:
            answer = "a valid request gets a 501"
        else:
            answer = "no self-test shows the mock answering one with a 2xx"
        detail = _detail_template(report, template.rstrip("/"))
        model = (f", or model it from the {detail} detail shape" if detail else
                 ", or model the success from the service's documentation or source")
        report.add(
            "warning", "success_not_recorded",
            f"{method} {template}: only error responses were recorded ({statuses}); {answer}",
            f"record one success through the proxy (a clearly labelled test record; say so in "
            f"your report){model}, and add a self-test for it: "
            "`mockyard docs workflows/add-a-mock#writes`")


def _check_generated(loaded: LoadedMock, report: Report) -> set[str]:
    """``capture_review_left`` for handlers `capture` generated that still answer from the
    recorded tables (unchanged, or edited but still returning through ``_replay`` /
    ``_lookup_recorded``) and are not accepted; returns the routes of every such generated
    handler (accepted or not): they are not hand-written."""
    from mockyard.mocks.generated import GENERATED_FILE, generated_handlers

    try:
        unreviewed, accepted, edited = generated_handlers(loaded.folder)
    except MockSpecError as exc:
        report.add("error", "generated_invalid", str(exc),
                   f"fix {GENERATED_FILE} or delete it (it only tracks generated handlers)")
        return set()
    for route in unreviewed:
        what = ("was edited, but still answers through the generated _replay/_lookup_recorded "
                "helpers: it replays the recorded values only" if route in edited else
                "is still the code `capture` generated: it replays the recorded values only")
        report.add(
            "warning", "capture_review_left", f"handler {route} in mock.py {what}",
            "model the service in it (state, a collection built from the recordings) without "
            "the recorded tables, or, if the recorded values are all the application can ask "
            f"for, accept it: `mockyard mock accept {loaded.name} '{route}'`")
    return set(unreviewed) | set(accepted)


def _check_redacted(loaded: LoadedMock, report: Report) -> None:
    """``redacted_value`` for a ``<redacted>`` in mock.py or stubs.yaml: copied from redacted
    call records (`capture`), it never matches a real request, while the replay of the same
    redacted recording passes."""
    for name in ("mock.py", "stubs.yaml"):
        path = loaded.folder / name
        if not path.is_file():
            continue
        lines = [n for n, line in enumerate(path.read_text().splitlines(), 1)
                 if REDACTED in line]
        if lines:
            report.add(
                "warning", "redacted_value",
                f"{name} line(s) {', '.join(map(str, lines[:5]))} contain {REDACTED!r}, a value "
                "redaction replaced in the recorded calls: a handler keyed on it or a stub "
                "matching it never matches a real request (the replay sends the placeholder "
                "too, so it passes), and a response with it answers the placeholder",
                f"replace {REDACTED!r} with the fake value your tests send (also in "
                f"{RECORDINGS_FILE}), or key the handler on another field")


# ------------------------------------------------------------------------------- openapi


def _load_spec(path: Path) -> Any:
    text = path.read_text()
    return json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)


def _check_openapi(loaded: LoadedMock, report: Report) -> None:
    if not loaded.config.openapi:
        return
    spec_path = (loaded.folder / loaded.config.openapi).resolve()
    if not spec_path.is_file():
        report.add("error", "openapi_missing", f"openapi file {loaded.config.openapi} not found",
                   "the path is relative to the mock folder")
        return
    try:
        spec = _load_spec(spec_path)
        paths = dict(spec.get("paths") or {})
    except Exception as exc:
        report.add("error", "openapi_invalid", f"cannot read {spec_path.name}: {exc}")
        return
    for r in report.routes:
        if r["kind"] not in ("handler", "stub") or r["method"] == "*":
            continue
        found = _spec_path(spec, paths, r["path"])
        if found is None:
            report.add("error", "openapi_mismatch",
                       f"{r['kind']} {r['method']} {r['path']} is not in {spec_path.name}",
                       "check the path against the spec; do not invent endpoints")
        elif r["method"].lower() not in found[1]:
            report.add("error", "openapi_mismatch",
                       f"{r['kind']} {r['method']} {r['path']}: {spec_path.name} has no "
                       f"{r['method']} for {found[0]} (has: "
                       f"{', '.join(k.upper() for k in found[1] if not k.startswith('x-'))})")
    for stub in loaded.stubs:
        if stub.response.has_json and stub.pattern.method:
            report.observed.append(Observed(stub.pattern.method, stub.pattern.path,
                                            stub.response.status, stub.response.json, "stub"))
    _validate_examples(spec, paths, report, spec_path.name)


def _spec_path(spec: Any, paths: dict[str, Any], path: str) -> tuple[str, Any] | None:
    """The spec's path entry for a route template or concrete path (``basePath`` / ``servers``
    prefixes stripped when needed)."""
    from mockyard.mocks.openapi import base_paths, sanitize_template

    candidates = [path] + [path[len(b):] or "/" for b in base_paths(spec)
                           if path == b or path.startswith(b + "/")]
    for candidate in candidates:
        norm = normalize_template(sanitize_template(candidate))
        for p, ops in paths.items():
            if normalize_template(sanitize_template(p)) == norm:
                return p, ops
        for p, ops in paths.items():
            if path_matches(sanitize_template(p), candidate):
                return p, ops
    return None


def _validate_examples(spec: Any, paths: dict[str, Any], report: Report, spec_name: str) -> None:
    try:
        import jsonschema
        from referencing import Registry, Resource
        from referencing.jsonschema import DRAFT202012
    except ImportError:
        report.add("info", "openapi_schemas_skipped",
                   "response schemas not validated (install the 'validate' extra: jsonschema)")
        return
    swagger = str(spec.get("swagger") or "").startswith("2")
    version = str(spec.get("openapi") or "")
    if not version.startswith("3.") and not swagger:
        report.add("info", "openapi_schemas_skipped",
                   f"response schemas not validated: {spec_name} is neither OpenAPI 3.x nor "
                   f"Swagger 2.0 (openapi: {version or 'missing'})")
        return
    if version.startswith("3.0") or swagger:
        spec = openapi30_to_jsonschema(spec, x_nullable=swagger)
    registry = Registry().with_resource(
        "urn:openapi", Resource.from_contents(spec, default_specification=DRAFT202012)
    )
    seen = set()
    for obs in report.observed:
        if obs.body is None:
            continue
        found = _spec_path(spec, paths, obs.path)
        if found is None:
            continue
        spec_path = found[0]
        op = paths[spec_path].get(obs.method.lower()) or {}
        responses = op.get("responses") or {}
        key = next((k for k in (str(obs.status), f"{str(obs.status)[0]}XX", "default")
                    if k in responses), None)
        if key is None:
            report.add("error", "openapi_mismatch",
                       f"{obs.method} {obs.path} returned {obs.status} ({obs.source}); "
                       f"{spec_name} declares {', '.join(responses) or 'no responses'}")
            continue
        if swagger:  # Swagger 2.0: the schema sits directly under the response
            if "schema" not in (responses[key] or {}):
                continue
            steps = ("paths", spec_path, obs.method.lower(), "responses", key, "schema")
        else:
            content = (responses[key] or {}).get("content") or {}
            ctype = next((c for c in content if "json" in c), None)
            if ctype is None or "schema" not in content[ctype]:
                continue
            steps = ("paths", spec_path, obs.method.lower(), "responses", key, "content", ctype,
                     "schema")
        pointer = "/".join(s.replace("~", "~0").replace("/", "~1") for s in steps)
        validator = jsonschema.Draft202012Validator(
            {"$ref": f"urn:openapi#/{pointer}"}, registry=registry
        )
        errors = sorted(validator.iter_errors(obs.body), key=lambda e: list(e.path))
        if errors:
            sig = (obs.method, spec_path, obs.status, errors[0].message)
            if sig in seen:
                continue
            seen.add(sig)
            where = "/".join(map(str, errors[0].path)) or "(root)"
            report.add("error", "openapi_schema",
                       f"{obs.method} {obs.path} {obs.status} response ({obs.source}) does not "
                       f"match {spec_name}: at {where}: {errors[0].message}",
                       "return the fields and types the real service returns")


_ANNOTATIONS = frozenset({"example", "examples", "default", "enum", "const"})
_NAMED_SCHEMAS = frozenset({"properties", "patternProperties", "schemas", "paths", "responses",
                            "content", "headers", "parameters", "requestBodies", "definitions"})


def openapi30_to_jsonschema(node: Any, *, x_nullable: bool = False) -> Any:
    """Copy of an OpenAPI 3.0 (or Swagger 2.0) document with its schemas rewritten as JSON
    Schema 2020-12.

    ``nullable: true`` becomes a ``"null"`` type (or an ``anyOf`` with ``{"type": "null"}`` for
    ``$ref``/composed schemas, and ``None`` in ``enum``); boolean ``exclusiveMinimum`` /
    ``exclusiveMaximum`` become numeric. ``example``/``examples``/``default`` values and ``x-``
    extensions are copied untouched (they are data, not schemas). With ``x_nullable`` (Swagger
    2.0), ``x-nullable: true`` is read as ``nullable: true``.
    """
    if isinstance(node, list):
        return [openapi30_to_jsonschema(v, x_nullable=x_nullable) for v in node]
    if not isinstance(node, dict):
        return node
    out: dict[Any, Any] = {}
    for k, v in node.items():
        if k in _NAMED_SCHEMAS and isinstance(v, dict):  # keys are names, never keywords
            out[k] = {name: openapi30_to_jsonschema(sub, x_nullable=x_nullable)
                      for name, sub in v.items()}
        elif k in _ANNOTATIONS or str(k).startswith("x-"):
            out[k] = v
        else:
            out[k] = openapi30_to_jsonschema(v, x_nullable=x_nullable)
    if x_nullable and out.get("x-nullable") is True and "nullable" not in out:
        out["nullable"] = True
    for bound, limit in (("exclusiveMinimum", "minimum"), ("exclusiveMaximum", "maximum")):
        if isinstance(out.get(bound), bool):
            if out.pop(bound) and limit in out:
                out[bound] = out.pop(limit)
    if out.get("nullable") is True:
        del out["nullable"]
        if "enum" in out and None not in out["enum"]:
            out["enum"] = [*out["enum"], None]
        if isinstance(out.get("type"), str):
            out["type"] = [out["type"], "null"]
        elif "type" not in out:
            return {"anyOf": [out, {"type": "null"}]}
    elif out.get("nullable") is False:
        del out["nullable"]
    return out


# ------------------------------------------------------------------------------ upstream


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def upstream_dir(loaded_config: Any, upstream_root: Path) -> Path:
    repo = loaded_config.upstream_repo or "."
    return (upstream_root / repo).resolve()


RECORDINGS_OLD_DAYS = 90


def spec_target(config: Any, folder: Path, upstream_root: Path) -> Path:
    """The file whose hash stamps the API description: ``openapi.source`` (the service's own
    copy, relative to the upstream root) when given, else the copy in the mock folder."""
    if config.openapi_source:
        return (upstream_root / config.openapi_source).resolve()
    return (folder / config.openapi).resolve()


def _check_provenance(loaded: LoadedMock, report: Report, upstream_root: Path) -> None:
    """Where the mock's behaviour comes from: upstream source files, an API description or
    recordings. Any one is enough; each is checked for staleness."""
    config = loaded.config
    has_spec = bool(config.openapi) and (loaded.folder / config.openapi).is_file()
    recordings = report.recordings
    has_recordings = bool(recordings and recordings.items)
    if not (config.upstream_paths or has_spec or has_recordings):
        report.add("warning", "no_provenance",
                   "the mock has no provenance: no upstream source paths, no API description "
                   f"and no {RECORDINGS_FILE}",
                   f"record the real service through the proxy (`mockyard mock capture "
                   f"{config.name}`), copy its API description (`openapi:` in mock.yaml), or "
                   "list its source files under upstream.paths and run `mockyard mock stamp`")
        return
    if config.upstream_paths:
        _check_upstream(loaded, report, upstream_root)
    if has_spec:
        _check_spec_stamp(loaded, report, upstream_root)
    if has_recordings and recordings is not None and recordings.newest:
        try:
            newest = datetime.fromisoformat(recordings.newest.replace("Z", "+00:00"))
            age = (datetime.now(UTC) - newest).days
        except ValueError:
            age = None
        if age is not None and age > RECORDINGS_OLD_DAYS:
            report.add("info", "recordings_old",
                       f"the newest recording is {age} days old ({recordings.newest[:10]})",
                       "re-record through the proxy if the service may have changed "
                       f"(`mockyard mock capture {config.name}` adds new recordings)")


def _check_spec_stamp(loaded: LoadedMock, report: Report, upstream_root: Path) -> None:
    config = loaded.config
    target = spec_target(config, loaded.folder, upstream_root)
    if not target.is_file():
        report.add("warning", "spec_source_missing",
                   f"openapi.source {config.openapi_source} not found ({target})",
                   "the source is relative to the upstream root; pass --upstream-root or fix it")
        return
    if not config.openapi_sha256:
        report.add("info", "spec_unstamped",
                   f"{config.openapi} has no sha256: changes to the API description will not "
                   "be noticed", f"run `mockyard mock stamp {config.name}`")
    elif sha256_file(target) != config.openapi_sha256:
        if config.openapi_source:
            hint = (f"copy {config.openapi_source} over {config.openapi} again, review the "
                    f"mock against it, then run `mockyard mock stamp {config.name}`")
        else:
            hint = (f"review the mock against the changed {config.openapi}, then run "
                    f"`mockyard mock stamp {config.name}`")
        report.add("warning", "spec_stale",
                   f"the API description {config.openapi_source or config.openapi} changed "
                   "since the mock was stamped", hint)


def _check_upstream(loaded: LoadedMock, report: Report, upstream_root: Path) -> None:
    config = loaded.config
    base = upstream_dir(config, upstream_root)
    for item in config.upstream_paths:
        path = base / item.path
        if not path.is_file():
            report.add("warning", "upstream_missing",
                       f"upstream file {item.path} not found under {base}",
                       "check upstream.repo or pass --upstream-root")
            continue
        if not item.sha256:
            report.add("warning", "upstream_unstamped", f"upstream file {item.path} has no sha256",
                       f"run `mockyard mock stamp {config.name}`")
        elif sha256_file(path) != item.sha256:
            report.add("warning", "upstream_stale",
                       f"upstream file {item.path} changed since the mock was written",
                       "review the change, update the mock, then run "
                       f"`mockyard mock stamp {config.name}`")


def stamp(folder: Path, upstream_root: Path) -> dict[str, Any]:
    """Recompute ``upstream.paths[].sha256`` and ``openapi.sha256`` in mock.yaml, keeping
    comments and layout."""
    from mockyard.mocks.spec import MockConfig
    from mockyard.mocks.yamledit import set_top_block

    config = MockConfig.load(folder)
    base = upstream_dir(config, upstream_root)
    hashes: dict[str, str] = {}
    missing = []
    for item in config.upstream_paths:
        path = base / item.path
        if path.is_file():
            hashes[item.path] = sha256_file(path)
        else:
            missing.append(item.path)
    if missing:
        raise MockSpecError(
            f"cannot stamp {config.name}: {', '.join(missing)} not found under {base}; fix "
            "upstream.repo/paths or pass --upstream-root"
        )
    spec_info = None
    if config.openapi:
        target = spec_target(config, folder, upstream_root)
        if not target.is_file():
            raise MockSpecError(
                f"cannot stamp {config.name}: API description {target} not found; fix "
                "openapi.path/source in mock.yaml or pass --upstream-root"
            )
        spec_info = {"path": config.openapi}
        if config.openapi_source:
            spec_info["source"] = config.openapi_source
        spec_info["sha256"] = sha256_file(target)
    yaml_path = folder / "mock.yaml"
    text = yaml_path.read_text()
    new_text = text
    if hashes:
        new_text = _rewrite_hashes(text, hashes)
        try:
            reparsed = MockConfig.parse(yaml.safe_load(new_text), where="mock.yaml",
                                        folder_name=folder.name)
            ok = {u.path: u.sha256 for u in reparsed.upstream_paths} == hashes
        except (MockSpecError, yaml.YAMLError):
            ok = False
        if not ok:  # unusual layout: fall back to a plain dump (comments are lost)
            raw = yaml.safe_load(text)
            raw["upstream"]["paths"] = [{"path": p, "sha256": h} for p, h in hashes.items()]
            new_text = yaml.safe_dump(raw, sort_keys=False)
    if spec_info is not None and config.openapi_sha256 != spec_info["sha256"]:
        new_text = set_top_block(new_text, "openapi", spec_info)
    changed = new_text != text
    if changed:
        yaml_path.write_text(new_text)
    return {"name": config.name, "changed": changed, "upstream": str(base), "paths": hashes,
            "openapi": spec_info}


def _rewrite_hashes(text: str, hashes: dict[str, str]) -> str:
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        stripped = line.strip()
        target = None
        for p in hashes:
            if stripped in (f"- path: {p}", f"- path: '{p}'", f'- path: "{p}"', f"- {p}"):
                target = p
        if target is None:
            i += 1
            continue
        indent = len(line) - len(line.lstrip()) + 2
        if stripped == f"- {target}":  # bare string entry -> mapping
            out[-1] = " " * (indent - 2) + f"- path: {target}\n"
        i += 1
        while i < len(lines) and lines[i].strip() and (
            len(lines[i]) - len(lines[i].lstrip()) >= indent
        ) and not lines[i].lstrip().startswith("sha256:"):
            out.append(lines[i])
            i += 1
        if i < len(lines) and lines[i].lstrip().startswith("sha256:") and (
            len(lines[i]) - len(lines[i].lstrip()) == indent
        ):
            i += 1
        digest = hashes[target]
        value = digest if yaml.safe_load(f"v: {digest}")["v"] == digest else f'"{digest}"'
        out.append(" " * indent + f"sha256: {value}\n")
    return "".join(out)
