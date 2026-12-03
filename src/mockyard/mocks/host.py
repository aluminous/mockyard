"""``MockHost``: one ASGI application serving many mocks, with a control API under ``/__mocks``.

Per request: the mock is picked by Host header (port ignored, case-insensitive) or by the
convenience prefix ``/_/<name>/...``; then the first of these answers it:

1. an **expectation** registered by a test (newest first; a ``passthrough`` expectation only
   counts the call and leaves the answer to the rest of this list),
2. a Python **handler** of the mock,
3. a **stub** from ``stubs.yaml`` (file order),
4. the **proxy** upstream when the mock is a pass-through proxy,
5. the mock's API description when ``spec_fallback: true`` (a synthesised answer),
6. nothing: ``501`` with a JSON body naming the fix, plus a ``mocks/<name>/unmatched/<n>`` entity
   holding a handler skeleton and a ``stubs.yaml`` entry.

A handler that returns ``mock.unhandled()`` declines the call: it goes on to 3-6 as if the
handler had not matched (its ``otherwise=`` answer, if any, comes after the proxy).

Injected faults (``mockyard.runtime.service``: delays before or after handling, a status,
a reset or dropped connection, a slow body) apply around whichever matched. Every call is
recorded (credential headers and query parameters redacted) and reported through the
``EventSink`` as ``mocks.call``.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
import threading
import time
import traceback
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from starlette.responses import Response
from starlette.types import Message, Receive, Scope, Send

from mockyard.mocks import jsonpath, openapi, skeleton
from mockyard.mocks.control import CONTROL_PREFIX, ControlError, build_control_router
from mockyard.mocks.helper import DERIVED_HEADER, UNHANDLED_HEADER
from mockyard.mocks.loader import LoadedMock, folder_digest, is_mock_folder, load_mock
from mockyard.mocks.spec import (
    UNCLAIMED,
    MockConfig,
    MockSpecError,
    RequestPattern,
    ResponseSpec,
    check_hostname,
    check_name,
    check_upstream_url,
    normalize_host,
    path_matches,
    redact_headers,
    redact_query,
)
from mockyard.runtime import EventSink, entity_path
from mockyard.runtime.journal import is_sensitive_key
from mockyard.runtime.service import (
    PROXY_SCOPE_KEY,
    Answer,
    Disconnect,
    Fault,
    FaultError,
    FaultSet,
    MockyardErrors,
    disconnect,
    response_answer,
    run_fault,
    scope_tls,
    send_answer,
)

log = logging.getLogger(__name__)

PATH_PREFIX = "/_/"
HOP_BY_HOP = frozenset(
    {
        "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te",
        "trailers", "transfer-encoding", "upgrade", "host", "content-length",
        "accept-encoding", "content-encoding",
    }
)
PROXY_TIMEOUT = 30.0


# ----------------------------------------------------------------------------------- records


@dataclass
class Call:
    """One recorded call (raw; :meth:`public` gives the form with credentials redacted)."""

    seq: int
    n: int
    mock: str
    host: str
    scheme: str
    method: str
    path: str
    query: str
    headers: dict[str, str]
    body: Any
    status: int = 0
    response_headers: dict[str, str] = field(default_factory=dict)
    response_body: Any = None
    matched_by: str = "none"
    route: str | None = None
    expectation: str | None = None
    duration_ms: float = 0.0
    test: str | None = None
    fault: dict[str, Any] | None = None
    error: str | None = None
    suggestion: dict[str, Any] | None = None
    at: float = field(default_factory=time.time)
    target: str | None = None
    synthesised: dict[str, Any] | None = None
    declined_by: str | None = None
    """Route of a handler that returned ``mock.unhandled()`` before another source answered."""
    derived: str | None = None
    """Set when a handler answered with ``mock.derived()``: the recording it was built from."""
    tls: dict[str, Any] | None = None
    """``{sni, version}`` when the call came over TLS (serve/tls.py)."""
    via_proxy: bool = False
    """The call came through the serve proxy port (``HTTPS_PROXY``/``HTTP_PROXY``)."""

    @property
    def id(self) -> str:
        return f"{self.mock}-{self.n}"

    @property
    def url(self) -> str:
        return f"{self.scheme}://{self.host}{self.path}" + (f"?{self.query}" if self.query else "")

    def public(self) -> dict[str, Any]:
        """The record the control API, the journal and recordings get: credential headers and
        query parameters redacted by the journal's key rule, bodies as received (the journal
        redacts body keys when it stores the record)."""
        query = redact_query(self.query)
        out: dict[str, Any] = {
            "id": self.id,
            "seq": self.seq,
            "mock": self.mock,
            "n": self.n,
            "scheme": self.scheme,
            "request": {
                "method": self.method,
                "host": self.host,
                "path": self.path,
                "query": query,
                "url": f"{self.scheme}://{self.host}{self.path}" + (f"?{query}" if query else ""),
                "headers": redact_headers(self.headers),
                "body": self.body,
            },
            "response": {
                "status": self.status,
                "headers": redact_headers(self.response_headers),
                "body": self.response_body,
            },
            "matched_by": self.matched_by,
            "route": self.route,
            "expectation": self.expectation,
            "duration_ms": round(self.duration_ms, 3),
            "test": self.test,
            "at": iso_time(self.at),
        }
        if self.tls:
            out["tls"] = self.tls
        if self.via_proxy:
            out["via_proxy"] = True
        if self.target:
            out["target"] = self.target
        if self.synthesised:
            out["synthesised"] = self.synthesised
        if self.declined_by:
            out["declined_by"] = self.declined_by
        if self.derived:
            out["derived"] = self.derived
        if self.fault:
            out["fault"] = self.fault
        if self.error:
            out["error"] = self.error
        if self.suggestion:
            out["suggestion"] = self.suggestion
        return out


@dataclass
class Expectation:
    id: str
    mock: str
    host: str | None
    pattern: RequestPattern
    response: ResponseSpec | None
    """None for ``"response": "passthrough"``: count the call, let the mock answer it."""
    times: int | None
    since: int
    name: str | None = None

    def applies(self, call: Call) -> bool:
        return (
            call.mock == self.mock
            and (self.host is None or call.host == self.host)
            and self.pattern.matches(call.method, call.path, call.headers, call.body)
        )


@dataclass
class Entry:
    """Everything served under one mock name."""

    name: str
    hostnames: tuple[str, ...]
    folder: Path | None = None
    loaded: LoadedMock | None = None
    proxy: str | None = None
    dynamic: bool = False
    status: str = "ok"
    error: str | None = None
    attempted: str | None = None

    def info(self) -> dict[str, Any]:
        loaded = self.loaded
        routes = []
        if loaded is not None:
            routes += [{"method": m, "path": p, "kind": "handler"} for m, p in loaded.routes()]
            routes += [
                {"method": s.pattern.method or "*", "path": s.pattern.path, "kind": "stub"}
                for s in loaded.stubs
            ]
        return {
            "name": self.name,
            "hostnames": list(self.hostnames),
            "folder": str(self.folder) if self.folder else None,
            "kind": "dynamic" if self.dynamic else "folder",
            "status": self.status,
            "error": self.error,
            "digest": loaded.digest if loaded else None,
            "proxy": self.proxy,
            "spec_fallback": bool(loaded and loaded.config.spec_fallback),
            "opaque": bool(loaded and loaded.opaque),
            "routes": routes,
        }


# --------------------------------------------------------------------------------------- host


class MockHost:
    """Hosts many mocks in one ASGI app. Construct explicitly; several may share a process.

    ``sink`` receives ``mocks.*`` events; ``proxy_transport`` replaces the network for proxy
    mocks (tests); ``test_id`` returns the current test id (e.g. ``lambda: journal.test``).
    """

    def __init__(
        self,
        mocks_dir: str | Path | None = None,
        *,
        sink: EventSink | None = None,
        proxy_transport: httpx.AsyncBaseTransport | None = None,
        test_id: Callable[[], str | None] | None = None,
    ) -> None:
        self.mocks_dir = Path(mocks_dir).resolve() if mocks_dir is not None else None
        self.sink = sink
        self.proxy_transport = proxy_transport
        self._test_provider = test_id
        self._test: str | None = None
        self._lock = threading.RLock()
        self._entries: dict[str, Entry] = {}
        self._hosts: dict[str, str] = {}
        self._ports: dict[int, str] = {}
        self._calls: list[Call] = []
        self._seq = itertools.count(1)
        self._exp_ids = itertools.count(1)
        self._call_numbers: dict[str, itertools.count[int]] = {}  # survive resets
        self._expectations: list[Expectation] = []
        self._tls_failures: list[dict[str, Any]] = []
        self._tls_numbers: dict[str, itertools.count[int]] = {}  # survive resets
        self.faults = FaultSet()
        """Every mock's fault rules (service = the mock's name; docs/runtime.md)."""
        self._poller: threading.Thread | None = None
        self._stop = threading.Event()
        self.tls_info: dict[str, Any] = {}
        """Set by `mockyard mock run`: its proxy, HTTPS URL and CA files, reported by
        ``/__mocks/healthz`` for `mockyard serve exec --url` (serve/localenv.py)."""
        self.shutdown_hook: Callable[[], None] | None = None
        """Set by `mockyard mock run` only: `POST /__mocks/shutdown` calls it to stop the
        server. Without it (the in-cluster mocks container, embedded hosts) the endpoint
        refuses."""
        self._control = build_control_router(self)
        if self.mocks_dir is not None:
            self.reload_all()

    # ------------------------------------------------------------------------- mocks

    def add_folder(self, folder: str | Path) -> dict[str, Any]:
        """Load (or reload) one mock folder."""
        return self._load_folder(Path(folder).resolve(), force=True)

    def add_mock(self, loaded: LoadedMock) -> None:
        with self._lock:
            self._check_hosts(loaded.name, loaded.config.hostnames)
            entry = self._entries.get(loaded.name) or Entry(loaded.name, loaded.config.hostnames)
            entry.loaded, entry.folder = loaded, loaded.folder
            entry.status, entry.error = "ok", None
            entry.hostnames, entry.proxy = loaded.config.hostnames, loaded.config.proxy
            self._entries[loaded.name] = entry
            self._rebuild_hosts()

    def names(self) -> list[str]:
        return sorted(self._entries)

    def entry(self, name: str) -> Entry | None:
        return self._entries.get(name)

    def reload(self, name: str, *, force: bool = False) -> dict[str, Any]:
        """Re-import mock ``name`` when its files changed (content hash), or always with force.

        On success the mock's state starts fresh and other mocks are untouched; on failure the
        previous version keeps serving and the error is reported (``mocks/<name>/status``).
        """
        entry = self._entries.get(name)
        if entry is None or entry.folder is None:
            raise ControlError(404, f"no mock folder named {name!r}; known: {self.names()}")
        return self._load_folder(entry.folder, force=force)

    def reload_all(self, *, force: bool = False) -> list[dict[str, Any]]:
        """Reload changed mocks, load new folders, drop folders that disappeared."""
        if self.mocks_dir is None:
            return [self.reload(n, force=force) for n, e in self._entries.items() if e.folder]
        results = []
        folders = (
            sorted(p for p in self.mocks_dir.iterdir() if is_mock_folder(p))
            if self.mocks_dir.is_dir() else []
        )
        present = {f.resolve() for f in folders}
        for folder in folders:
            results.append(self._load_folder(folder.resolve(), force=force))
        with self._lock:
            for name, entry in list(self._entries.items()):
                if entry.folder is not None and entry.folder not in present:
                    del self._entries[name]
                    if entry.loaded:
                        entry.loaded.unload()
                    self._emit("mocks.status", {"name": name, "status": "removed"},
                               entity=entity_path("mocks", name, "status"), deleted=True)
                    results.append({"name": name, "result": "removed"})
            self._rebuild_hosts()
        return results

    def _entry_for_folder(self, folder: Path) -> Entry | None:
        for entry in self._entries.values():
            if entry.folder == folder:
                return entry
        return None

    def _load_folder(self, folder: Path, *, force: bool) -> dict[str, Any]:
        entry = self._entry_for_folder(folder)
        try:
            digest = folder_digest(folder)
        except OSError as exc:
            digest = f"error:{exc}"
        if entry is not None and not force and entry.attempted == digest:
            return {"name": entry.name, "result": "unchanged", "status": entry.status}
        try:
            loaded = load_mock(folder)
            if entry is not None and loaded.name != entry.name:
                loaded.unload()
                raise MockSpecError(
                    f"{folder.name}/mock.yaml: name changed from {entry.name!r} to "
                    f"{loaded.name!r}; a reload cannot rename a mock, restart the host"
                )
            with self._lock:
                self._check_hosts(loaded.name, loaded.config.hostnames)
        except MockSpecError as exc:
            return self._load_failed(folder, entry, digest, str(exc))
        with self._lock:
            old = entry.loaded if entry else None
            if entry is None:
                entry = Entry(loaded.name, loaded.config.hostnames, folder=folder)
                self._entries[loaded.name] = entry
            entry.loaded, entry.hostnames, entry.proxy = loaded, loaded.config.hostnames, (
                loaded.config.proxy
            )
            entry.status, entry.error, entry.attempted, entry.dynamic = "ok", None, digest, False
            self._rebuild_hosts()
        if old is not None:
            old.unload()
        self._emit_status(entry)
        result = "reloaded" if old is not None else "loaded"
        log.info("mock %s %s (%s)", entry.name, result, digest[:12])
        return {"name": entry.name, "result": result, "status": "ok", "digest": digest}

    def _load_failed(
        self, folder: Path, entry: Entry | None, digest: str, error: str
    ) -> dict[str, Any]:
        with self._lock:
            if entry is None:
                name = self._name_guess(folder)
                entry = self._entries.get(name)
                if entry is None:
                    hostnames = (name,)
                    with contextlib.suppress(MockSpecError):
                        hostnames = MockConfig.load(folder).hostnames
                    entry = Entry(name, hostnames, folder=folder)
                    self._entries[name] = entry
                    with contextlib.suppress(MockSpecError):
                        self._check_hosts(name, hostnames)
                        self._rebuild_hosts()
            entry.status, entry.error, entry.attempted = "error", error, digest
        log.warning("mock %s failed to load: %s", entry.name, error)
        self._emit_status(entry)
        serving = "previous version" if entry.loaded else "nothing (503 until fixed)"
        return {"name": entry.name, "result": "error", "status": "error", "error": error,
                "serving": serving}

    @staticmethod
    def _name_guess(folder: Path) -> str:
        try:
            return check_name(folder.name.lower())
        except MockSpecError:
            return "invalid-folder-name"

    def _check_hosts(self, name: str, hostnames: tuple[str, ...]) -> None:
        for host in hostnames:
            owner = self._hosts.get(host)
            if owner is not None and owner != name:
                raise MockSpecError(
                    f"hostname {host!r} of mock {name!r} is already claimed by mock {owner!r}; "
                    "remove it from one of the two mock.yaml files"
                )

    def _rebuild_hosts(self) -> None:
        hosts: dict[str, str] = {}
        for entry in sorted(self._entries.values(), key=lambda e: e.dynamic):
            for host in entry.hostnames:
                hosts.setdefault(host, entry.name)
        self._hosts = hosts
        ports: dict[int, str] = {}
        for entry in self._entries.values():
            cfg = entry.loaded.config if entry.loaded is not None else None
            for port in (*cfg.ports, *cfg.tls_ports) if cfg is not None else ():
                ports.setdefault(port, entry.name)
        self._ports = ports

    def publish_baseline(self) -> None:
        """Re-emit ``mocks/<name>/status`` for every folder mock (the reset protocol's baseline
        step, called after the epoch bump so the new epoch's tree is complete on its own)."""
        with self._lock:
            entries = [self._entries[n] for n in self.names() if not self._entries[n].dynamic]
        for entry in entries:
            self._emit_status(entry)

    def _emit_status(self, entry: Entry) -> None:
        self._emit(
            "mocks.status",
            {"name": entry.name, "status": entry.status},
            entity=entity_path("mocks", entry.name, "status"),
            state=entry.info(),
        )

    # ------------------------------------------------------------------------- polling

    def start_polling(self, interval: float = 1.0) -> None:
        """Poll the mocks directory for changes on a thread (no inotify: mounts hide events)."""
        if self._poller is not None:
            return
        self._stop.clear()

        def loop() -> None:
            while not self._stop.wait(interval):
                try:
                    self.reload_all()
                except Exception:  # never let the poller die
                    log.exception("mock reload poll failed")

        self._poller = threading.Thread(target=loop, name="mock-reload", daemon=True)
        self._poller.start()

    def stop_polling(self) -> None:
        if self._poller is not None:
            self._stop.set()
            self._poller.join(5)
            self._poller = None

    def close(self) -> None:
        self.stop_polling()
        for entry in self._entries.values():
            if entry.loaded:
                entry.loaded.unload()

    # ------------------------------------------------------------------------- test API

    @property
    def test(self) -> str | None:
        if self._test is not None:
            return self._test
        return self._test_provider() if self._test_provider else None

    def set_test(self, test: str | None) -> None:
        self._test = test

    def _dynamic_entry(self, name: str, host: str | None) -> Entry:
        check_name(name)
        with self._lock:
            entry = self._entries.get(name)
            if entry is None:
                hostnames = tuple(dict.fromkeys([name] + ([host] if host else [])))
                self._check_hosts(name, hostnames)
                entry = Entry(name, hostnames, dynamic=True)
                self._entries[name] = entry
            elif host and host not in entry.hostnames:
                self._check_hosts(name, (host,))
                entry.hostnames = (*entry.hostnames, host)
            self._rebuild_hosts()
            return entry

    def expect(self, raw: Mapping[str, Any]) -> Expectation:
        """Register an expectation from its wire form (see ``docs/mocks.md``)."""
        allowed = {"mock", "host", "method", "path", "headers", "json_paths", "response",
                   "times", "name"}
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise MockSpecError(
                f"expectation: unknown key(s) {', '.join(map(repr, unknown))}; "
                f"allowed keys are {', '.join(sorted(allowed))}"
            )
        mock = raw.get("mock")
        if not isinstance(mock, str):
            raise MockSpecError("expectation needs 'mock' (the mock or service name)")
        host = check_hostname(raw["host"]) if raw.get("host") else None
        pattern = RequestPattern.parse(
            path=raw.get("path"),
            method=raw.get("method"),
            headers=raw.get("headers"),
            json_paths=raw.get("json_paths"),
            where="expectation",
        )
        response = raw.get("response")
        if isinstance(response, str) and response != "passthrough":
            raise MockSpecError(
                f"expectation.response must be a mapping or \"passthrough\", got {response!r}")
        if response != "passthrough":
            response = ResponseSpec.parse(response, where="expectation.response")
        times = raw.get("times", 1)
        if times is not None and (isinstance(times, bool) or not isinstance(times, int)
                                  or times < 0):
            raise MockSpecError("expectation.times must be a non-negative integer or null")
        self._dynamic_entry(mock, host)
        with self._lock:
            exp = Expectation(
                id=f"exp-{next(self._exp_ids)}",
                mock=mock,
                host=host,
                pattern=pattern,
                response=response if isinstance(response, ResponseSpec) else None,
                times=times,
                since=self._calls[-1].seq if self._calls else 0,
                name=raw.get("name"),
            )
            self._expectations.append(exp)
        self._emit(
            "mocks.expectation.registered",
            {"id": exp.id, "mock": mock},
            entity=entity_path("mocks", mock, "expectations", exp.id),
            state=self.expectation_info(exp, with_count=False),
        )
        return exp

    def set_proxy(self, name: str, target: str, host: str | None = None) -> Entry:
        target = check_upstream_url(target)
        entry = self._dynamic_entry(name, check_hostname(host) if host else None)
        entry.proxy = target
        return entry

    def set_fault(self, raw: Mapping[str, Any]) -> Fault:
        """Add (or replace: same mock, method, path and header) a fault; see
        ``mockyard.runtime.service.Fault``. ``mock`` names the mock (``service`` is accepted
        too)."""
        raw = dict(raw)
        mock = raw.pop("mock", None) or raw.pop("service", None)
        raw.pop("service", None)
        if not isinstance(mock, str) or mock not in self._entries:
            raise MockSpecError(f"fault: unknown mock {mock!r}; known: {self.names()}")
        try:
            return self.faults.add(raw, service=mock, presets=self._errors(mock).presets)
        except FaultError as exc:
            raise MockSpecError(str(exc)) from None

    def clear_faults(self, mock: str | None = None) -> None:
        self.faults.clear(mock)

    def fault_info(self, fault: Fault) -> dict[str, Any]:
        return {"mock": fault.service, **fault.to_dict()}

    def _errors(self, mock: str) -> Any:
        """The mock's own fault renderer (``@mock.fault_response``), else Mockyard's."""
        entry = self._entries.get(mock)
        loaded = entry.loaded if entry is not None else None
        renderer = getattr(loaded.app, "fault_renderer", None) if loaded is not None else None
        return renderer or MockyardErrors(mock, key="mock")

    def remove_expectation(self, exp_id: str) -> bool:
        with self._lock:
            found = [e for e in self._expectations if e.id == exp_id]
            self._expectations = [e for e in self._expectations if e.id != exp_id]
        for exp in found:
            self._emit("mocks.expectation.removed", {"id": exp.id},
                       entity=entity_path("mocks", exp.mock, "expectations", exp.id),
                       deleted=True)
        return bool(found)

    def count(self, exp: Expectation) -> int:
        """Calls matching the expectation's pattern since it was registered."""
        return sum(1 for c in self._calls if c.seq > exp.since and exp.applies(c))

    def expectation_calls(self, exp: Expectation) -> list[Call]:
        return [c for c in self._calls if c.seq > exp.since and exp.applies(c)]

    def expectation_info(self, exp: Expectation, *, with_count: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": exp.id,
            "name": exp.name,
            "mock": exp.mock,
            "host": exp.host,
            **exp.pattern.to_dict(),
            "response": exp.response.to_dict() if exp.response else "passthrough",
            "times": exp.times,
        }
        if with_count:
            out["count"] = self.count(exp)
        return out

    def calls(
        self,
        *,
        mock: str | None = None,
        method: str | None = None,
        path: str | None = None,
        unmatched: bool = False,
        after: int = 0,
    ) -> list[Call]:
        method = method.upper() if method else None
        return [
            c for c in list(self._calls)
            if c.seq > after
            and (mock is None or c.mock == mock)
            and (method is None or c.method == method)
            and (path is None or c.path == path or path_matches(path, c.path))
            and (not unmatched or c.matched_by == "none")
        ]

    def tls_failed(self, info: Mapping[str, Any], *, port: int | None = None) -> dict[str, Any]:
        """A TLS handshake that failed on a serve HTTPS listener (serve/tls.py): recorded
        under the mock that claims the SNI name (or the claimed TLS ``port``; else
        ``_unclaimed``) and journalled as ``mocks.tls.handshake_failed``. The application
        never reached HTTP, so there is no call: without this, "the application does not
        trust the CA" would look like "the application made no call"."""
        target = str(info.get("sni") or info.get("target") or "")
        host = normalize_host(target) if target else ""
        name = self._hosts.get(host) or (self._ports.get(port) if port else None)
        mock = name or UNCLAIMED
        with self._lock:
            n = next(self._tls_numbers.setdefault(mock, itertools.count(1)))
            record = {"id": f"{mock}-tls-{n}", "mock": mock, "host": host or None,
                      **{k: v for k, v in info.items() if v is not None}, "test": self.test,
                      "at": iso_time(time.time())}
            self._tls_failures.append(record)
        self._emit("mocks.tls.handshake_failed", record,
                   entity=entity_path("mocks", mock, "tls_failures", n), state=record)
        return record

    def tls_failures(self, mock: str | None = None) -> list[dict[str, Any]]:
        """Failed handshakes since the last reset (all mocks, or one)."""
        return [r for r in list(self._tls_failures) if mock is None or r["mock"] == mock]

    def verify(self, *, after: int = 0) -> dict[str, Any]:
        """Every expectation saw exactly ``times`` calls and no call with ``seq`` above ``after``
        went unmatched."""
        failures = []
        for exp in list(self._expectations):
            got = self.count(exp)
            if exp.times is not None and got != exp.times:
                label = exp.name or f"{exp.pattern.method or 'ANY'} {exp.pattern.path}"
                near = self._near_miss(exp) if got < exp.times else None
                failures.append(
                    f"expectation {exp.id} ({exp.mock}: {label}) expected {exp.times} call(s), "
                    f"got {got}" + (f"; near miss {near}" if near else "")
                )
        unmatched = self.calls(unmatched=True, after=after)
        for c in unmatched:
            failures.append(
                f"unmatched call {c.id}: {c.method} {c.host}{c.path}; see "
                f"`mockyard mock calls {c.mock} --unmatched` for a ready-to-paste stub"
            )
        return {"ok": not failures, "failures": failures,
                "unmatched": [c.public() for c in unmatched]}

    def _near_miss(self, exp: Expectation) -> str | None:
        """The call to ``exp``'s mock, method and path since it was registered that failed the
        fewest of its other matchers (newest on a tie), described matcher by matcher. Values
        under credential headers or body keys the journal redacts are not shown."""
        route = replace(exp.pattern, headers={}, json_paths={})
        best: tuple[Call, list[str]] | None = None
        for c in list(self._calls):
            if (c.seq <= exp.since or c.mock != exp.mock or exp.applies(c)
                    or not route.matches(c.method, c.path, {}, None)):
                continue
            misses = _mismatches(exp, c)
            if best is None or len(misses) <= len(best[1]):
                best = (c, misses)
        if best is None:
            return None
        return f"{best[0].id} (seq {best[0].seq}): " + "; ".join(best[1])

    def reset(self) -> None:
        """Clear expectations, calls, faults, test-registered services/proxies, and mock state."""
        with self._lock:
            expectations, self._expectations = self._expectations, []
            self._calls = []
            self._tls_failures = []
            self.faults.clear()
            for name, entry in list(self._entries.items()):
                if entry.dynamic:
                    del self._entries[name]
                    continue
                entry.proxy = entry.loaded.config.proxy if entry.loaded else None
                if entry.loaded is not None:
                    try:
                        entry.loaded.reset()
                    except Exception:
                        log.exception("reset of mock %s failed", name)
            self._rebuild_hosts()
        for exp in expectations:
            self._emit("mocks.expectation.removed", {"id": exp.id},
                       entity=entity_path("mocks", exp.mock, "expectations", exp.id),
                       deleted=True)
        self._emit("mocks.reset", {"mocks": self.names()})

    # ------------------------------------------------------------------------- ASGI

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] != "http":
            return
        path = scope["path"]
        root = scope.get("root_path", "")
        if root and path.startswith(root):
            path = path[len(root):] or "/"
        if path == CONTROL_PREFIX or path.startswith(CONTROL_PREFIX + "/"):
            child = dict(scope, path=path[len(CONTROL_PREFIX):] or "/", root_path="")
            await self._control(child, receive, send)
            return
        await self._serve(scope, path, receive, send)

    async def _serve(self, scope: Scope, path: str, receive: Receive, send: Send) -> None:
        started = time.perf_counter()
        headers = _headers(scope)
        host = normalize_host(headers.get("host", ""))
        name = self._hosts.get(host)
        if name is None:  # `serve all` listens on claimed ports: `localhost:9090` is that mock
            port = headers.get("host", "").rpartition(":")[2]
            name = self._ports.get(int(port)) if port.isdigit() else None
        if path.startswith(PATH_PREFIX):
            prefixed, _, rest = path[len(PATH_PREFIX):].partition("/")
            path = "/" + rest
            host = prefixed.lower()
            name = prefixed.lower() if prefixed.lower() in self._entries else None
        entry = self._entries.get(name) if name else None
        raw_body = await _read_body(receive)
        body = _parse_body(raw_body)
        method = scope["method"].upper()
        query = scope.get("query_string", b"").decode("latin-1")
        call = Call(
            seq=0,
            n=next(self._call_numbers.setdefault(
                entry.name if entry else UNCLAIMED, itertools.count(1))),
            mock=entry.name if entry else UNCLAIMED,
            host=host or "",
            scheme=scope.get("scheme", "http"),
            tls=scope_tls(scope),
            via_proxy=PROXY_SCOPE_KEY in scope,
            method=method,
            path=path,
            query=query,
            headers=headers,
            body=body,
            test=self.test,
        )
        try:
            status, resp_headers, content = await self._respond(
                entry, call, scope, path, raw_body, headers
            )
        except Disconnect as exc:
            call.error = ("connection reset before handling (fault)" if exc.how == "reset"
                          else "handled, then connection closed without an answer (fault)")
            call.duration_ms = (time.perf_counter() - started) * 1000
            with self._lock:
                call.seq = next(self._seq)
                self._calls.append(call)
            self._record(call)
            await disconnect(send, exc.how)
            return
        call.status = status
        call.response_headers = _join_headers(resp_headers)
        call.response_body = _parse_body(content)
        call.duration_ms = (time.perf_counter() - started) * 1000
        with self._lock:
            call.seq = next(self._seq)
            self._calls.append(call)
        self._record(call)
        await send_answer(send, (status, resp_headers, content),
                          slow_body_ms=int((call.fault or {}).get("slow_body_ms", 0)))

    async def _respond(
        self,
        entry: Entry | None,
        call: Call,
        scope: Scope,
        path: str,
        raw_body: bytes,
        headers: dict[str, str],
    ) -> tuple[int, list[tuple[str, str]], bytes]:
        if entry is None:
            return self._unmatched(call, unclaimed=True)
        method = call.method
        applying = [e for e in reversed(self._expectations) if e.applies(call)]
        exp = next((e for e in applying if e.response is not None), None)
        call.expectation = (exp or applying[0]).id if applying else None
        loaded = entry.loaded
        stub = None
        if exp is not None:
            call.matched_by, call.route, call.expectation = "expectation", exp.pattern.path, exp.id
        elif loaded is not None and (route := loaded.handler_route(method, path)) is not None:
            call.matched_by, call.route = "handler", route
        elif loaded is not None and (found := loaded.stub_for(method, path, headers, call.body)):
            call.matched_by, call.route = "stub", found[1].pattern.path
            stub = found[1]
        elif entry.proxy:
            call.matched_by = "proxy"
        elif loaded is not None and loaded.config.spec_fallback and loaded.spec is not None and (
            op := openapi.find_operation(loaded.spec, method, path)
        ):
            call.matched_by, call.route = "spec", op.path
        fault = self.faults.pick(entry.name, method, path, headers)
        if fault is None:
            return await self._answer(entry, call, scope, path, raw_body, headers, exp, stub)
        call.fault = fault.to_dict()

        def render(status: int, preset: str | None) -> Answer:
            if call.matched_by == "none":
                self._unmatched(call)
            answer = self._errors(entry.name)(status, preset, scope)
            return response_answer(answer) if isinstance(answer, Response) else answer

        return await run_fault(
            fault,
            lambda: self._answer(entry, call, scope, path, raw_body, headers, exp, stub),
            render,
        )

    async def _answer(
        self,
        entry: Entry,
        call: Call,
        scope: Scope,
        path: str,
        raw_body: bytes,
        headers: dict[str, str],
        exp: Expectation | None,
        stub: Any,
    ) -> tuple[int, list[tuple[str, str]], bytes]:
        loaded = entry.loaded
        if call.matched_by == "expectation" and exp is not None and exp.response is not None:
            await exp.response.wait()
            return exp.response.render()
        if call.matched_by == "handler" and loaded is not None and loaded.app is not None:
            status, resp_headers, content = await self._call_app(loaded, call, scope, path,
                                                                 raw_body)
            derived = _pop_header(resp_headers, DERIVED_HEADER)
            marker = _pop_header(resp_headers, UNHANDLED_HEADER)
            if marker is None:
                call.derived = derived
                return status, resp_headers, content
            return await self._declined(entry, call, path, headers, raw_body, marker,
                                        (status, resp_headers, content), derived)
        if call.matched_by == "stub" and stub is not None:
            await stub.response.wait()
            return stub.response.render()
        if call.matched_by == "proxy" and entry.proxy:
            call.target = entry.proxy
            return await self._proxy(entry.proxy, call, raw_body)
        if call.matched_by == "spec" and loaded is not None and loaded.spec is not None:
            return self._from_spec(loaded, call)
        if entry.status == "error" and loaded is None:
            body = {
                "error": f"mockyard: mock {entry.name!r} failed to load and has no working "
                         "version",
                "mock": entry.name,
                "load_error": entry.error,
                "hint": f"fix the mock and reload it (`mockyard mock check {entry.name}`)",
            }
            call.error = entry.error
            self._unmatched(call)
            return 503, [("content-type", "application/json")], json.dumps(body).encode()
        return self._unmatched(call)

    async def _declined(
        self,
        entry: Entry,
        call: Call,
        path: str,
        headers: dict[str, str],
        raw_body: bytes,
        marker: str,
        answer: tuple[int, list[tuple[str, str]], bytes],
        derived: str | None,
    ) -> tuple[int, list[tuple[str, str]], bytes]:
        """A handler returned ``mock.unhandled()``: go on as if it had not matched (stub,
        proxy, its ``otherwise`` answer, spec fallback, then 501 recorded as unmatched)."""
        loaded = entry.loaded
        call.declined_by, call.route = call.route, None
        if loaded is not None and (found := loaded.stub_for(call.method, path, headers,
                                                             call.body)):
            call.matched_by, call.route = "stub", found[1].pattern.path
            await found[1].response.wait()
            return found[1].response.render()
        if entry.proxy:
            call.matched_by, call.target = "proxy", entry.proxy
            return await self._proxy(entry.proxy, call, raw_body)
        if marker == "otherwise":
            call.matched_by, call.route, call.derived = "handler", call.declined_by, derived
            call.declined_by = None
            return answer
        if loaded is not None and loaded.config.spec_fallback and loaded.spec is not None and (
            op := openapi.find_operation(loaded.spec, call.method, path)
        ):
            call.matched_by, call.route = "spec", op.path
            return self._from_spec(loaded, call)
        detail: dict[str, Any] = {}
        with contextlib.suppress(ValueError):
            parsed = json.loads(answer[2] or b"{}")
            detail = parsed if isinstance(parsed, dict) else {}
        status, resp_headers, content = self._unmatched(call)
        body = json.loads(content)
        body["error"] = detail.pop("error", body["error"])
        body.update({k: v for k, v in detail.items() if k not in body})
        body["hint"] = (f"the handler for {call.declined_by} in mocks/{call.mock}/mock.py "
                        "returned mock.unhandled(): record this request through the proxy "
                        "(`proxy:` in mock.yaml), or model it in the handler")
        return status, resp_headers, json.dumps(body).encode()

    def _from_spec(
        self, loaded: LoadedMock, call: Call
    ) -> tuple[int, list[tuple[str, str]], bytes]:
        assert loaded.spec is not None and loaded.config.openapi
        op = openapi.find_operation(loaded.spec, call.method, call.path)
        assert op is not None
        resp = openapi.operation_response(loaded.spec, op)
        call.synthesised = {
            "spec": loaded.config.openapi,
            "operation": op.label,
            "operation_id": op.operation_id,
            "source": resp.source,
        }
        status, headers, content = ResponseSpec.parse(resp.stub_response()).render()
        return status, [*headers, ("X-Mockyard-Synthesised", f"{op.label} ({resp.source})")], (
            content if call.method != "HEAD" else b""
        )

    def _unmatched(
        self, call: Call, *, unclaimed: bool = False
    ) -> tuple[int, list[tuple[str, str]], bytes]:
        call.matched_by = "none"
        entry = self._entries.get(call.mock)
        loaded = entry.loaded if entry is not None else None
        call.suggestion = skeleton.suggestion(
            call.mock, call.method, call.path, call.body,
            spec=loaded.spec if loaded is not None else None,
            spec_name=(loaded.config.openapi or "openapi") if loaded is not None else "openapi",
        )
        if unclaimed:
            body = {
                "error": f"mockyard: no mock claims host {call.host!r}",
                "mock": None,
                "host": call.host,
                "method": call.method,
                "path": call.path,
                "hint": f"add {call.host!r} to 'hostnames' in a mock.yaml, or create a mock with "
                        f"`mockyard mock new {call.host.split('.')[0] or 'name'}`",
                "call": call.id,
            }
        else:
            body = {
                "error": f"mockyard: mock {call.mock!r} has no route for {call.method} {call.path}",
                "mock": call.mock,
                "method": call.method,
                "path": call.path,
                "hint": f"add a handler to mocks/{call.mock}/mock.py "
                        f"(@mock.{call.method.lower()}(\"{call.path}\")) or a stub to "
                        f"mocks/{call.mock}/stubs.yaml; `mockyard mock calls {call.mock} "
                        "--unmatched` prints ready-to-paste code",
                "call": call.id,
            }
        return 501, [("content-type", "application/json")], json.dumps(body).encode()

    async def _call_app(
        self, loaded: LoadedMock, call: Call, scope: Scope, path: str, raw_body: bytes
    ) -> tuple[int, list[tuple[str, str]], bytes]:
        child = dict(scope, path=path, raw_path=path.encode(), root_path="")
        sent = False

        async def replay() -> Message:
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": raw_body, "more_body": False}
            await asyncio.Event().wait()  # pragma: no cover - waits for disconnect forever
            return {"type": "http.disconnect"}

        status = 500
        headers: list[tuple[str, str]] = []
        chunks: list[bytes] = []

        async def capture(message: Message) -> None:
            nonlocal status, headers
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = [(k.decode("latin-1"), v.decode("latin-1"))
                           for k, v in message.get("headers", [])]
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))

        try:
            assert loaded.app is not None
            await loaded.app(child, replay, capture)
        except Exception as exc:
            frames = [
                f"{Path(f.filename).name}:{f.lineno}"
                for f in traceback.extract_tb(exc.__traceback__)
                if f.filename.startswith(str(loaded.folder))
            ]
            call.error = f"{type(exc).__name__}: {exc}"
            log.exception("mock %s handler raised", loaded.name)
            body = {
                "error": f"mockyard: handler of mock {loaded.name!r} raised {call.error}",
                "mock": loaded.name,
                "at": frames[-1] if frames else None,
                "hint": "fix the handler; the full traceback is in the mock host's log",
            }
            return 500, [("content-type", "application/json")], json.dumps(body).encode()
        return status, headers, b"".join(chunks)

    async def _proxy(
        self, target: str, call: Call, raw_body: bytes
    ) -> tuple[int, list[tuple[str, str]], bytes]:
        url = target + call.path + (f"?{call.query}" if call.query else "")
        fwd = {k: v for k, v in call.headers.items() if k not in HOP_BY_HOP}
        try:
            if self.proxy_transport is not None:
                client = httpx.AsyncClient(transport=self.proxy_transport, timeout=PROXY_TIMEOUT)
                resp = await client.request(call.method, url, headers=fwd, content=raw_body)
            else:
                async with httpx.AsyncClient(timeout=PROXY_TIMEOUT) as client:
                    resp = await client.request(call.method, url, headers=fwd, content=raw_body)
        except httpx.HTTPError as exc:
            call.error = f"{type(exc).__name__}: {exc}"
            body = {
                "error": f"mockyard: proxy {call.mock!r} could not reach {target}: {call.error}",
                "mock": call.mock,
                "target": target,
            }
            return 502, [("content-type", "application/json")], json.dumps(body).encode()
        headers = [(k, v) for k, v in resp.headers.multi_items() if k.lower() not in HOP_BY_HOP]
        return resp.status_code, headers, resp.content

    # ------------------------------------------------------------------------- journal

    def _emit(self, kind: str, data: Mapping[str, Any] | None = None, **kw: Any) -> None:
        if self.sink is None:
            return
        try:
            self.sink.emit(kind, data, **kw)
        except (TypeError, ValueError):
            log.exception("could not journal %s", kind)

    def _record(self, call: Call) -> None:
        record = call.public()
        suggestion = record.pop("suggestion", None)
        data = {"id": call.id, "method": call.method, "host": call.host, "path": call.path,
                "status": call.status, "matched_by": call.matched_by}
        self._emit("mocks.call", data, entity=entity_path("mocks", call.mock, "calls", call.n),
                   state=record)
        if call.matched_by == "none":
            self._emit(
                "mocks.unmatched",
                data,
                entity=entity_path("mocks", call.mock, "unmatched", call.n),
                state={**record, "suggestion": suggestion},
            )

# ------------------------------------------------------------------------------- helpers


def _mismatches(exp: Expectation, call: Call) -> list[str]:
    """Each host, header and JSON-path matcher of ``exp`` that ``call`` fails, as text."""
    out = []
    if exp.host is not None and call.host != exp.host:
        out.append(f"host: expected {exp.host!r}, got {call.host!r}")
    for name, want in exp.pattern.headers.items():
        got = call.headers.get(name)
        if got == want:
            continue
        secret = is_sensitive_key(name)
        if got is None:
            out.append(f"header {name}: " + ("" if secret else f"expected {json.dumps(want)}, ")
                       + "missing")
        else:
            out.append(f"header {name}: " + ("differs" if secret else
                                             f"expected {json.dumps(want)}, got {json.dumps(got)}"))
    for path, want in exp.pattern.json_paths.items():
        got = jsonpath.lookup(call.body, path)
        if got is not jsonpath.MISSING and jsonpath.as_string(got) == jsonpath.as_string(want):
            continue
        secret = any(isinstance(s, str) and is_sensitive_key(s) for s in jsonpath.parse(path))
        expected = "" if secret else f"expected {json.dumps(want)}, "
        if not isinstance(call.body, dict | list):
            out.append(f"{path}: {expected}body is not JSON")
        elif got is jsonpath.MISSING:
            out.append(f"{path}: {expected}missing")
        else:
            out.append(f"{path}: " + ("differs" if secret else
                                      f"{expected}got {json.dumps(got)}"))
    return out


def offline_host(loaded: LoadedMock) -> MockHost:
    """A host serving one loaded mock in-process exactly as `mock run` would (expectations,
    handlers, stubs, spec fallback, 501), except that it never forwards to the proxy: the
    self-tests, the recordings replay and `check`'s probes use it. Do not ``close()`` it: that
    would unload ``loaded``, which the caller owns."""
    host = MockHost(None)
    host.add_mock(loaded)
    entry = host.entry(loaded.name)
    assert entry is not None
    entry.proxy = None
    return host


def iso_time(t: float) -> str:
    """UTC ISO-8601 to the second, e.g. ``2026-11-14T09:30:00Z``."""
    return datetime.fromtimestamp(t, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _headers(scope: Scope) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in scope.get("headers", []):
        key, value = k.decode("latin-1").lower(), v.decode("latin-1")
        out[key] = f"{out[key]}, {value}" if key in out else value
    return out


def _pop_header(pairs: list[tuple[str, str]], name: str) -> str | None:
    """Remove every ``name`` header from ``pairs`` (in place); the last value, or None."""
    found = [v for k, v in pairs if k.lower() == name]
    pairs[:] = [(k, v) for k, v in pairs if k.lower() != name]
    return found[-1] if found else None


def _join_headers(pairs: list[tuple[str, str]]) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in pairs:
        key = k.lower()
        out[key] = f"{out[key]}, {v}" if key in out else v
    return out


async def _read_body(receive: Receive) -> bytes:
    chunks = []
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            break
        chunks.append(message.get("body", b""))
        if not message.get("more_body"):
            break
    return b"".join(chunks)


def _parse_body(raw: bytes) -> Any:
    if not raw:
        return None
    text = raw.decode("utf-8", errors="replace")
    try:
        return json.loads(text)
    except ValueError:
        return text
