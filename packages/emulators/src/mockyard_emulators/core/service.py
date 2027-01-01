"""Service capabilities shared by the mock host and the emulators: faults and the call journal.

One model for every service (a project mock, ``ghes``, ``spinnaker``), see docs/runtime.md
("Service capabilities"):

* :class:`Fault` (one rule: matcher + effects), parsed by :func:`parse_fault`, kept in a
  :class:`FaultSet` (newest matching rule wins; count-limited and probabilistic rules);
* :func:`run_fault` applies a rule around the real handling, :func:`send_answer` writes the
  answer (optionally a slow body), :func:`disconnect` closes the connection without one;
* :class:`NativeErrors`: how a service renders an injected status (each emulator supplies its
  own; mocks may too); :class:`MockyardErrors` is the default;
* :class:`ServiceLayer`: the above plus a bounded call journal in front of an emulator's ASGI
  app, with the admin endpoints ``<prefix>/faults`` and ``<prefix>/calls``;
* :class:`FaultsClient` / :class:`InjectedFault`: the test-side API (``yard.spinnaker.fault``,
  ``yard.ghes.fault`` and ``mocks.service(name).fault`` all return an ``InjectedFault``).
"""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import itertools
import json
import random
import re
import socket
import struct
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any, Protocol
from urllib.parse import unquote

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

Answer = tuple[int, list[tuple[str, str]], bytes]
"""A complete response: status, headers, body."""

MATCH_KEYS = ("service", "mock", "method", "path", "header", "times", "probability")
EFFECT_KEYS = ("delay_ms", "delay_after_ms", "status", "body", "headers", "preset", "handled",
               "reset", "drop", "slow_body_ms")
FAULT_KEYS = MATCH_KEYS + EFFECT_KEYS
METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
BODY_CAP = 64 * 1024
"""Request and response bodies larger than this are not kept in call records."""


class FaultError(ValueError):
    """An invalid fault (the admin endpoint answers 422 with the message)."""


# ------------------------------------------------------------------------------------ rules


@dataclass
class Fault:
    """One rule. Matcher: ``service``, ``method``, ``path`` (``{param}`` = one segment, ``*``
    within a segment, ``**`` any rest), ``header`` (name -> glob; ``*`` = present), ``times``
    (the next N matching requests), ``probability``. Effects, in this order: wait ``delay_ms``;
    ``reset`` the connection (nothing handled); answer ``status`` without handling (or, with
    ``handled``, after the real handler ran); otherwise handle, wait ``delay_after_ms``, then
    ``drop`` the connection without an answer or send the real answer (over
    ``slow_body_ms``)."""

    id: str
    service: str
    method: str | None = None
    path: str | None = None
    header: dict[str, str] = field(default_factory=dict)
    times: int | None = None
    probability: float | None = None
    delay_ms: int = 0
    delay_after_ms: int = 0
    status: int | None = None
    body: Any = None
    headers: dict[str, str] = field(default_factory=dict)
    preset: str | None = None
    handled: bool = False
    reset: bool = False
    drop: bool = False
    slow_body_ms: int = 0
    hits: int = 0

    def key(self) -> tuple[Any, ...]:
        """Rules with the same matcher replace each other."""
        return (self.service, self.method, self.path, tuple(sorted(self.header.items())))

    @property
    def exhausted(self) -> bool:
        return self.times is not None and self.hits >= self.times

    def matches(self, service: str, method: str, path: str, headers: Mapping[str, str]) -> bool:
        if self.exhausted or service != self.service:
            return False
        if self.method is not None and self.method != method.upper():
            return False
        if self.path is not None and not path_matches(self.path, path):
            return False
        for name, pattern in self.header.items():
            value = headers.get(name)
            if value is None or not fnmatch.fnmatchcase(value, pattern):
                return False
        return True

    @property
    def effect(self) -> str:
        """A one-word summary for records and events."""
        if self.reset:
            return "reset"
        if self.drop:
            return "drop"
        if self.status is not None:
            return "status_after_handling" if self.handled else "status"
        if self.delay_after_ms:
            return "delay_after"
        if self.slow_body_ms:
            return "slow_body"
        return "delay"

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"id": self.id, "service": self.service, "method": self.method,
                               "path": self.path, "delay_ms": self.delay_ms,
                               "status": self.status}
        optional = {"header": self.header, "times": self.times,
                    "probability": self.probability, "delay_after_ms": self.delay_after_ms,
                    "body": self.body, "headers": self.headers, "preset": self.preset,
                    "handled": self.handled, "reset": self.reset, "drop": self.drop,
                    "slow_body_ms": self.slow_body_ms}
        out.update({k: v for k, v in optional.items() if v not in (None, {}, False, 0)})
        out["hits"] = self.hits
        out["effect"] = self.effect
        if self.exhausted:
            out["spent"] = True  # its ``times`` are used up: it no longer applies
        return out


def path_matches(pattern: str, path: str) -> bool:
    """``{param}`` matches one non-empty segment, ``*`` any characters within a segment, ``**``
    anything (including ``/``). Compared with and without percent-decoding; a trailing ``/``
    is ignored."""
    regex = _pattern_regex(pattern)
    path = path.split("?", 1)[0]
    candidates = {path.rstrip("/") or "/", unquote(path).rstrip("/") or "/"}
    return any(regex.fullmatch(p) for p in candidates)


_REGEX_CACHE: dict[str, re.Pattern[str]] = {}


def _pattern_regex(pattern: str) -> re.Pattern[str]:
    found = _REGEX_CACHE.get(pattern)
    if found is None:
        out = []
        for token in re.split(r"(\{[^/{}]+\}|\*\*|\*)", pattern.rstrip("/") or "/"):
            if token == "**":
                out.append(".*")
            elif token == "*":
                out.append("[^/]*")
            elif token.startswith("{") and token.endswith("}"):
                out.append("[^/]+")
            else:
                out.append(re.escape(token))
        found = _REGEX_CACHE[pattern] = re.compile("".join(out))
    return found


def _ms(raw: Mapping[str, Any], key: str) -> int:
    value = raw.get(key)
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        raise FaultError(f"fault.{key} must be a non-negative number of milliseconds")
    return int(value)


def _flag(raw: Mapping[str, Any], key: str) -> bool:
    value = raw.get(key, False)
    if value is None:
        return False
    if not isinstance(value, bool):
        raise FaultError(f"fault.{key} must be true or false")
    return value


def _str_map(raw: Mapping[str, Any], key: str, *, lower: bool) -> dict[str, str]:
    value = raw.get(key) or {}
    if not isinstance(value, Mapping) or not all(
        isinstance(k, str) and isinstance(v, str | int) for k, v in value.items()
    ):
        raise FaultError(f"fault.{key} must map header names to string values")
    return {(k.lower() if lower else k): str(v) for k, v in value.items()}


def parse_fault(raw: Mapping[str, Any], *, service: str, fault_id: str,
                presets: Mapping[str, int] | None = None) -> Fault:
    """Validate one fault payload (``service`` is the one it is for)."""
    if not isinstance(raw, Mapping):
        raise FaultError("a fault is a JSON object")
    unknown = sorted(set(raw) - set(FAULT_KEYS))
    if unknown:
        raise FaultError(f"fault: unknown key(s) {', '.join(map(repr, unknown))}; allowed keys "
                         f"are {', '.join(k for k in FAULT_KEYS if k != 'service')}")
    method = raw.get("method")
    if method is not None:
        if not isinstance(method, str) or method.upper() not in METHODS:
            raise FaultError(f"fault.method must be one of {', '.join(sorted(METHODS))}")
        method = method.upper()
    path = raw.get("path")
    if path is not None and (not isinstance(path, str) or not path.startswith("/")):
        raise FaultError("fault.path must start with '/' ({param}, * and ** allowed)")
    times = raw.get("times")
    if times is not None and (isinstance(times, bool) or not isinstance(times, int)
                              or times < 1):
        raise FaultError("fault.times must be a positive integer (the next N matching calls)")
    probability = raw.get("probability")
    if probability is not None and (isinstance(probability, bool)
                                    or not isinstance(probability, int | float)
                                    or not 0 < probability <= 1):
        raise FaultError("fault.probability must be a number in (0, 1]")
    presets = presets or {}
    preset = raw.get("preset")
    if preset is not None and preset not in presets:
        known = ", ".join(sorted(presets)) or "none"
        raise FaultError(f"fault.preset {preset!r} is not known for {service}; known: {known}")
    status = raw.get("status")
    if status is None and preset is not None:
        status = presets[preset]
    if status is not None and (isinstance(status, bool) or not isinstance(status, int)
                               or not 100 <= status <= 599):
        raise FaultError(f"fault.status must be an integer HTTP status, got {status!r}")
    body = raw.get("body")
    if body is not None and status is None:
        raise FaultError("fault.body needs a status (or a preset)")
    try:
        json.dumps(body)
    except (TypeError, ValueError) as exc:
        raise FaultError(f"fault.body is not JSON-serializable: {exc}") from exc
    fault = Fault(
        id=fault_id, service=service, method=method, path=path,
        header=_str_map(raw, "header", lower=True), times=times,
        probability=float(probability) if probability is not None else None,
        delay_ms=_ms(raw, "delay_ms"), delay_after_ms=_ms(raw, "delay_after_ms"),
        status=status, body=body, headers=_str_map(raw, "headers", lower=False),
        preset=preset, handled=_flag(raw, "handled"), reset=_flag(raw, "reset"),
        drop=_flag(raw, "drop"), slow_body_ms=_ms(raw, "slow_body_ms"),
    )
    effects = [n for n, on in (("reset", fault.reset), ("drop", fault.drop),
                               ("status", fault.status is not None)) if on]
    if len(effects) > 1:
        raise FaultError(f"fault: {' and '.join(effects)} exclude each other (reset: before "
                         "handling; drop: after handling, no answer; status: this answer)")
    if fault.handled and fault.status is None:
        raise FaultError("fault.handled needs a status (drop already implies handling)")
    if fault.reset and (fault.delay_after_ms or fault.slow_body_ms):
        raise FaultError("fault.reset closes the connection before handling: delay_after_ms "
                         "and slow_body_ms do not apply")
    if fault.drop and fault.slow_body_ms:
        raise FaultError("fault.drop sends no answer: slow_body_ms does not apply")
    if not (effects or fault.delay_ms or fault.delay_after_ms or fault.slow_body_ms):
        raise FaultError("fault: give at least one effect: delay_ms, delay_after_ms, status "
                         "(or preset), reset, drop, slow_body_ms")
    return fault


class FaultSet:
    """The rules of one or more services (thread-safe; the mock host keeps all its mocks')."""

    def __init__(self, *, rng: random.Random | None = None) -> None:
        self._lock = threading.Lock()
        self._faults: list[Fault] = []
        self._ids = itertools.count(1)
        self._rng = rng or random.Random()

    def add(self, raw: Mapping[str, Any], *, service: str,
            presets: Mapping[str, int] | None = None) -> Fault:
        with self._lock:
            fault = parse_fault(raw, service=service, fault_id=f"f{next(self._ids)}",
                                presets=presets)
            self._faults = [f for f in self._faults if f.key() != fault.key()]
            self._faults.append(fault)
        return fault

    def pick(self, service: str, method: str, path: str,
             headers: Mapping[str, str]) -> Fault | None:
        """The newest rule that applies to this request (its ``hits`` counted), or None."""
        with self._lock:
            for fault in reversed(self._faults):
                if not fault.matches(service, method, path, headers):
                    continue
                if fault.probability is not None and self._rng.random() >= fault.probability:
                    continue
                fault.hits += 1
                return fault
        return None

    def get(self, fault_id: str) -> Fault | None:
        return next((f for f in self._faults if f.id == fault_id), None)

    def remove(self, fault_id: str) -> bool:
        with self._lock:
            before = len(self._faults)
            self._faults = [f for f in self._faults if f.id != fault_id]
            return len(self._faults) != before

    def clear(self, service: str | None = None) -> None:
        with self._lock:
            self._faults = [f for f in self._faults if service is not None
                            and f.service != service]

    def list(self) -> list[Fault]:
        return list(self._faults)


# ---------------------------------------------------------------------------------- effects


class Disconnect(Exception):  # noqa: N818 - a signal, not an error
    """The fault closes the connection: ``how`` is ``reset`` (before handling) or ``drop``."""

    def __init__(self, how: str) -> None:
        super().__init__(how)
        self.how = how


Render = Callable[[int, str | None], Answer]


def fault_answer(fault: Fault, render: Render) -> Answer:
    """The injected answer: the service's native error for the status (or preset), with the
    fault's ``body`` and ``headers`` replacing what they name."""
    assert fault.status is not None
    status, headers, content = render(fault.status, fault.preset)
    if fault.body is not None:
        if isinstance(fault.body, str):
            content, ctype = fault.body.encode(), "text/plain; charset=utf-8"
        else:
            content, ctype = json.dumps(fault.body).encode(), "application/json"
        headers = [(k, v) for k, v in headers
                   if k.lower() not in ("content-type", "content-length")]
        headers.append(("content-type", ctype))
    if fault.headers:
        names = {k.lower() for k in fault.headers}
        headers = [(k, v) for k, v in headers if k.lower() not in names]
        headers += list(fault.headers.items())
    headers = [(k, v) for k, v in headers if k.lower() != "content-length"]
    return status, headers, content


async def run_fault(fault: Fault, handle: Callable[[], Awaitable[Answer]],
                    render: Render) -> Answer:
    """Apply ``fault`` around ``handle`` (the real handling); raises :class:`Disconnect`."""
    if fault.delay_ms:
        await asyncio.sleep(fault.delay_ms / 1000)
    if fault.reset:
        raise Disconnect("reset")
    if fault.status is not None and not fault.handled:
        return fault_answer(fault, render)
    answer = await handle()
    if fault.delay_after_ms:
        await asyncio.sleep(fault.delay_after_ms / 1000)
    if fault.drop:
        raise Disconnect("drop")
    if fault.status is not None:
        return fault_answer(fault, render)
    return answer


async def send_answer(send: Send, answer: Answer, *, slow_body_ms: int = 0) -> None:
    status, headers, content = answer
    await send({"type": "http.response.start", "status": status,
                "headers": [(k.lower().encode("latin-1"), str(v).encode("latin-1"))
                            for k, v in headers]})
    if not slow_body_ms or len(content) < 2:
        await send({"type": "http.response.body", "body": content})
        return
    pieces = min(10, len(content))
    size = -(-len(content) // pieces)
    chunks = [content[i:i + size] for i in range(0, len(content), size)]
    for i, chunk in enumerate(chunks):
        await send({"type": "http.response.body", "body": chunk,
                    "more_body": i < len(chunks) - 1})
        if i < len(chunks) - 1:
            await asyncio.sleep(slow_body_ms / 1000 / (len(chunks) - 1))


async def disconnect(send: Send, how: str) -> None:
    """Close the client connection without an answer: ``reset`` sends a TCP RST, ``drop`` a
    plain close. Under uvicorn this reaches the socket (``send`` is the request cycle's bound
    method); in-process (httpx's ASGI transport, Starlette's TestClient) it raises the error an
    httpx client sees for the same thing on a real connection."""
    transport = getattr(getattr(send, "__self__", None), "transport", None)
    if transport is None:
        if how == "reset":
            raise httpx.ReadError("[Errno 54] Connection reset by peer (mockyard fault)")
        raise httpx.RemoteProtocolError(
            "Server disconnected without sending a response. (mockyard fault)")
    if how == "reset":
        sock = transport.get_extra_info("socket")
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        transport.abort()
    else:
        transport.close()
    for _ in range(3):  # let the server notice (connection_lost) before the app returns
        await asyncio.sleep(0)


# ------------------------------------------------------------------------------ native errors


class NativeErrors(Protocol):
    """How a service answers an injected ``status`` (or ``preset``) when the fault gives no
    body: the body and headers that system (or what sits in front of it) would send."""

    presets: Mapping[str, int]
    """Named errors (name -> default status), e.g. GHES ``bad_credentials``."""

    def __call__(self, status: int, preset: str | None, scope: Scope) -> Answer: ...


class MockyardErrors:
    """The default: ``{"error": "mockyard: injected fault", "service": ..., "status": ...}``."""

    presets: Mapping[str, int] = {}

    def __init__(self, service: str, key: str = "service") -> None:
        self.service = service
        self.key = key

    def __call__(self, status: int, preset: str | None, scope: Scope) -> Answer:
        body = {"error": "mockyard: injected fault", self.key: self.service, "status": status}
        return status, [("content-type", "application/json")], json.dumps(body).encode()


def response_answer(response: Response) -> Answer:
    """A built Starlette response as an :data:`Answer`."""
    return (response.status_code,
            [(k.decode("latin-1"), v.decode("latin-1")) for k, v in response.raw_headers],
            bytes(response.body))


def phrase(status: int) -> str:
    try:
        return HTTPStatus(status).phrase
    except ValueError:
        return "Error"


# ------------------------------------------------------------------------------- the layer


def iso_time(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z")


def _record_body(raw: bytes, total: int) -> Any:
    if total == 0:
        return None
    if total > BODY_CAP:
        return f"<{total} bytes, not recorded>"
    try:
        return json.loads(raw)
    except ValueError:
        pass
    try:
        return raw.decode()
    except UnicodeDecodeError:
        return f"<{total} bytes>"


def _gone(send: Send) -> str | None:
    """The call record's note when the client closed the connection before the whole answer
    was written (uvicorn's request cycle drops what is sent after that; in-process
    transports never disconnect)."""
    cycle = getattr(send, "__self__", None)
    if getattr(cycle, "disconnected", False) and not getattr(cycle, "response_complete", True):
        return "client disconnected before the answer was sent (handled, answer not received)"
    return None


TLS_SCOPE_KEY = "mockyard.tls"
"""Where the serve layer's HTTPS listeners put ``{sni, version}`` in a request's scope
(serve/tls.py); absent on plain HTTP."""


PROXY_SCOPE_KEY = "mockyard.proxy"
"""Set on every request that came through the serve proxy port (``{connect, absolute?}``)."""


def scope_tls(scope: Scope) -> dict[str, Any] | None:
    """The record field ``tls`` (``{sni, version}``) of a request that came over TLS."""
    info = scope.get(TLS_SCOPE_KEY)
    return {"sni": info.get("sni"), "version": info.get("version")} if info else None


def scope_headers(scope: Scope) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in scope.get("headers", []):
        name = k.decode("latin-1").lower()
        value = v.decode("latin-1")
        out[name] = f"{out[name]}, {value}" if name in out else value
    return out


class ServiceLayer:
    """Faults and the call journal in front of one emulator's ASGI app.

    ``await layer(scope, receive, send, app)`` serves one HTTP request: ``<admin_prefix>/faults``
    and ``<admin_prefix>/calls`` itself, other admin paths straight to ``app``, everything else
    through the fault rules and into the call journal (the last ``max_calls`` calls, credentials
    redacted, bodies up to 64 KiB). ``reset()`` clears both.
    """

    def __init__(self, service: str, admin_prefix: str, *, errors: NativeErrors | None = None,
                 sink: Any = None, max_calls: int = 500) -> None:
        self.service = service
        self.admin_prefix = admin_prefix
        self.errors: NativeErrors = errors or MockyardErrors(service)
        self.sink = sink
        self.faults = FaultSet()
        self.calls: deque[dict[str, Any]] = deque(maxlen=max_calls)
        self._seq = itertools.count(1)

    def reset(self) -> None:
        self.faults.clear()
        self.calls.clear()

    def add_fault(self, raw: Mapping[str, Any]) -> Fault:
        raw = dict(raw)
        named = raw.pop("service", None)
        if named not in (None, self.service):
            raise FaultError(f"fault.service is {named!r}, but this is {self.service!r}")
        return self.faults.add(raw, service=self.service, presets=self.errors.presets)

    def find_calls(self, *, method: str | None = None, path: str | None = None,
                   status: int | None = None, after: int = 0) -> list[dict[str, Any]]:
        method = method.upper() if method else None
        return [c for c in list(self.calls)
                if c["seq"] > after
                and (method is None or c["request"]["method"] == method)
                and (path is None or c["request"]["path"] == path
                     or path_matches(path, c["request"]["path"]))
                and (status is None or c["response"]["status"] == status)]

    async def __call__(self, scope: Scope, receive: Receive, send: Send, app: ASGIApp) -> None:
        root = scope.get("root_path", "")
        path = scope["path"]
        rel = path[len(root):] if root and path.startswith(root) else path
        prefix = self.admin_prefix
        if rel == prefix or rel.startswith(prefix + "/"):
            sub = rel[len(prefix):]
            if sub == "/faults" or sub.startswith("/faults/") or sub == "/calls":
                response = await self._admin(sub, Request(scope, receive))
                await response(scope, receive, send)
                return
            await app(scope, receive, send)
            return
        await self._serve(scope, receive, send, app, rel or "/")

    async def _serve(self, scope: Scope, receive: Receive, send: Send, app: ASGIApp,
                     rel: str) -> None:
        started = time.perf_counter()
        at = time.time()
        headers = scope_headers(scope)
        method = scope["method"].upper()
        fault = self.faults.pick(self.service, method, rel, headers)
        req_chunks: list[bytes] = []
        req_total = 0
        resp_chunks: list[bytes] = []
        resp_total = 0
        status = 0
        resp_headers: list[tuple[str, str]] = []

        body_done = False

        async def tee_receive() -> Message:
            nonlocal req_total, body_done
            message = await receive()
            if message["type"] != "http.request" or not message.get("more_body", False):
                body_done = True
            if message["type"] == "http.request":
                chunk = message.get("body", b"")
                req_total += len(chunk)
                if req_total <= BODY_CAP:
                    req_chunks.append(chunk)
            return message

        async def tee_send(message: Message) -> None:
            nonlocal status, resp_headers, resp_total
            if message["type"] == "http.response.start":
                status = message["status"]
                resp_headers = [(k.decode("latin-1"), v.decode("latin-1"))
                                for k, v in message.get("headers", [])]
            elif message["type"] == "http.response.body":
                chunk = message.get("body", b"")
                resp_total += len(chunk)
                if resp_total <= BODY_CAP:
                    resp_chunks.append(chunk)
            await send(message)

        error: str | None = None
        if fault is None:
            try:
                await app(scope, tee_receive, tee_send)
            finally:
                self._record(scope, rel, method, headers, at, started, req_chunks, req_total,
                             status, resp_headers, resp_chunks, resp_total, None,
                             _gone(send))
            return

        # The request is read before the fault applies (as the mock host does, and as a
        # server that has received a request handles it even if the client goes away during
        # a delay): the handler then sees the body, not the client's disconnect.
        buffered: list[Message] = []
        while not body_done:
            buffered.append(await tee_receive())
        if any(m["type"] == "http.disconnect" for m in buffered):
            self._record(scope, rel, method, headers, at, started, req_chunks, req_total,
                         0, [], [], 0, fault,
                         "client disconnected before the request was complete")
            return

        async def replay_receive() -> Message:
            return buffered.pop(0) if buffered else await receive()

        async def handle() -> Answer:
            captured: dict[str, Any] = {"status": 500, "headers": [], "body": []}

            async def capture(message: Message) -> None:
                if message["type"] == "http.response.start":
                    captured["status"] = message["status"]
                    captured["headers"] = [(k.decode("latin-1"), v.decode("latin-1"))
                                           for k, v in message.get("headers", [])]
                elif message["type"] == "http.response.body":
                    captured["body"].append(message.get("body", b""))

            await app(scope, replay_receive, capture)
            return captured["status"], captured["headers"], b"".join(captured["body"])

        def render(code: int, preset: str | None) -> Answer:
            return self.errors(code, preset, scope)

        async def drain() -> None:
            """Read what the request still sends: for the record of a short-circuited call,
            and so that closing the connection is not turned into a reset by unread data."""
            while not body_done:
                await tee_receive()

        self._emit_fault(fault, method, rel)
        try:
            answer = await run_fault(fault, handle, render)
            await drain()
        except Disconnect as exc:
            await drain()
            error = ("connection reset before handling (fault)" if exc.how == "reset"
                     else "handled, then connection closed without an answer (fault)")
            self._record(scope, rel, method, headers, at, started, req_chunks, req_total,
                         0, [], [], 0, fault, error)
            await disconnect(send, exc.how)
            return
        status, resp_headers, content = answer
        try:
            await send_answer(send, answer, slow_body_ms=fault.slow_body_ms)
        finally:
            self._record(scope, rel, method, headers, at, started, req_chunks, req_total,
                         status, resp_headers, [content], len(content), fault, _gone(send))

    def _emit_fault(self, fault: Fault, method: str, path: str) -> None:
        if self.sink is None:
            return
        with contextlib.suppress(TypeError, ValueError):
            self.sink.emit(f"{self.service}.fault.injected",
                           {"fault": fault.id, "effect": fault.effect, "method": method,
                            "path": path, "status": fault.status})

    def _record(self, scope: Scope, rel: str, method: str, headers: dict[str, str], at: float,
                started: float, req_chunks: list[bytes], req_total: int, status: int,
                resp_headers: list[tuple[str, str]], resp_chunks: list[bytes], resp_total: int,
                fault: Fault | None, error: str | None) -> None:
        from mockyard_emulators.core.journal import redact_headers, redact_query

        n = next(self._seq)
        query = redact_query(scope.get("query_string", b"").decode("latin-1"))
        host = headers.get("host", "")
        joined: dict[str, str] = {}
        for k, v in resp_headers:
            joined[k] = f"{joined[k]}, {v}" if k in joined else v
        record: dict[str, Any] = {
            "id": f"{self.service}-{n}", "seq": n, "service": self.service, "n": n,
            "scheme": scope.get("scheme", "http"),
            "request": {
                "method": method, "host": host, "path": rel, "query": query,
                "url": f"{scope.get('scheme', 'http')}://{host}{rel}"
                       + (f"?{query}" if query else ""),
                "headers": redact_headers(headers),
                "body": _record_body(b"".join(req_chunks), req_total),
            },
            "response": {"status": status, "headers": redact_headers(joined),
                         "body": _record_body(b"".join(resp_chunks), resp_total)},
            "matched_by": "fault" if fault is not None and (
                fault.reset or (fault.status is not None and not fault.handled)) else "emulator",
            "duration_ms": round((time.perf_counter() - started) * 1000, 3),
            "at": iso_time(at),
        }
        if fault is not None:
            record["fault"] = fault.to_dict()
        if error:
            record["error"] = error
        tls = scope_tls(scope)
        if tls is not None:
            record["tls"] = tls
        if PROXY_SCOPE_KEY in scope:
            record["via_proxy"] = True
        self.calls.append(record)

    async def _admin(self, sub: str, request: Request) -> Response:
        if sub == "/calls":
            return await calls_endpoint(request, self.find_calls)
        return await faults_endpoint(request, sub, self.faults, self.add_fault,
                                     clear=lambda _service: self.faults.clear())


async def faults_endpoint(request: Request, sub: str, faults: FaultSet,
                          add: Callable[[Mapping[str, Any]], Fault],
                          clear: Callable[[str | None], None],
                          decorate: Callable[[dict[str, Any]], dict[str, Any]] = dict,
                          ) -> Response:
    """``GET|PUT|DELETE <prefix>/faults`` and ``GET|DELETE <prefix>/faults/<id>``: the same
    shape for every service (the mock host adds ``mock`` to each fault)."""
    def error(status: int, message: str) -> Response:
        return JSONResponse({"error": message}, status_code=status)

    method = request.method
    if sub.startswith("/faults/"):
        fault = faults.get(sub[len("/faults/"):])
        if fault is None:
            return error(404, f"no fault {sub[len('/faults/'):]!r} (faults clear on reset)")
        if method == "DELETE":
            faults.remove(fault.id)
            return JSONResponse({"ok": True, "removed": fault.id})
        if method == "GET":
            return JSONResponse(decorate(fault.to_dict()))
        return error(405, f"{method} is not allowed here (GET, DELETE)")
    if method == "PUT":
        raw = await request.body()
        try:
            body = json.loads(raw) if raw else None
        except ValueError as exc:
            return error(400, f"request body is not JSON: {exc}")
        if not isinstance(body, dict):
            return error(400, f"PUT {request.url.path} needs a JSON object")
        try:
            return JSONResponse(decorate(add(body).to_dict()))
        except FaultError as exc:
            return error(422, str(exc))
    if method == "DELETE":
        q = request.query_params
        clear(q.get("service") or q.get("mock"))
    elif method != "GET":
        return error(405, f"{method} is not allowed here (GET, PUT, DELETE)")
    return JSONResponse({"faults": [decorate(f.to_dict()) for f in faults.list()]})


async def calls_endpoint(request: Request, find: Callable[..., list[dict[str, Any]]]
                         ) -> Response:
    """``GET <prefix>/calls?method=&path=&status=&after=``."""
    q = request.query_params
    try:
        status = int(q["status"]) if q.get("status") else None
        after = int(q.get("after", "0") or 0)
    except ValueError:
        return JSONResponse({"error": "status and after must be integers"}, status_code=400)
    return JSONResponse({"calls": find(method=q.get("method"), path=q.get("path"),
                                       status=status, after=after)})


# ------------------------------------------------------------------------------ test side


class FaultsClient:
    """The test-side API of one service's ``<prefix>/faults`` and ``<prefix>/calls``."""

    def __init__(self, http: httpx.Client, prefix: str, service: str | None = None, *,
                 service_key: str = "service") -> None:
        self.http = http
        self.prefix = prefix
        self.service = service
        self.service_key = service_key

    def _call(self, method: str, path: str, **kw: Any) -> Any:
        resp = self.http.request(method, self.prefix + path, **kw)
        if resp.status_code == 422:
            raise ValueError(resp.json().get("error", resp.text))
        if resp.status_code >= 400:
            try:
                message = resp.json().get("error", resp.text)
            except ValueError:
                message = resp.text
            raise RuntimeError(f"{method} {self.prefix}{path}: {resp.status_code}: {message}")
        return resp.json()

    def fault(self, **kw: Any) -> InjectedFault:
        body = {k: v for k, v in kw.items() if v is not None and v is not False}
        if self.service is not None:
            body[self.service_key] = self.service
        return InjectedFault(self, self._call("PUT", "/faults", json=body))

    def faults(self) -> list[InjectedFault]:
        found = self._call("GET", "/faults")["faults"]
        return [InjectedFault(self, f) for f in found
                if self.service is None or f.get("service") == self.service]

    def clear_faults(self) -> None:
        params = {self.service_key: self.service} if self.service is not None else None
        self._call("DELETE", "/faults", params=params)

    def calls(self, *, method: str | None = None, path: str | None = None,
              status: int | None = None, after: int = 0) -> list[dict[str, Any]]:
        params = {k: v for k, v in {"method": method, "path": path, "status": status,
                                    "after": after or None}.items() if v is not None}
        if self.service is not None and self.service_key == "mock":
            params["mock"] = self.service
        return list(self._call("GET", "/calls", params=params)["calls"])


class InjectedFault(dict):  # type: ignore[type-arg]
    """One injected fault as the service reported it (a dict: ``id``, ``service``, matcher,
    effects, ``hits``), plus ``clear()``, ``refresh()`` and use as a context manager (cleared
    on exit, also when the block raises). A reset clears it too."""

    def __init__(self, client: FaultsClient, data: Mapping[str, Any]) -> None:
        super().__init__(data)
        self._client = client

    @property
    def id(self) -> str:
        return str(self["id"])

    @property
    def hits(self) -> int:
        return int(self.get("hits", 0))

    def refresh(self) -> InjectedFault:
        """Re-read it (``hits``); raises RuntimeError once it was cleared or reset away."""
        self.update(self._client._call("GET", f"/faults/{self.id}"))
        return self

    def clear(self) -> None:  # type: ignore[override]
        resp = self._client.http.request("DELETE", f"{self._client.prefix}/faults/{self.id}")
        if resp.status_code not in (200, 404):
            raise RuntimeError(f"clearing fault {self.id}: {resp.status_code}: {resp.text}")

    def __enter__(self) -> InjectedFault:
        return self

    def __exit__(self, *exc: object) -> None:
        self.clear()
