"""``Mock``: the small helper a project's ``mock.py`` uses (a thin layer over Starlette).

    mock = Mock("scanner")

    @mock.post("/v1/scans")
    async def create_scan(request):
        body = await request.json()
        scan_id = mock.state.next_id("scan")
        mock.state["scans"][scan_id] = {"id": scan_id, "status": "queued"}
        return {"scanId": scan_id}, 202

Handlers may be sync or async; sync handlers run on the event loop (keep them tiny and never
sleep). Return a ``Response``, a dict/list (JSON), a str (text), bytes, ``None`` (204), or a
tuple ``(body, status)`` / ``(body, status, headers)``.
"""

from __future__ import annotations

import copy
import inspect
import itertools
from collections.abc import Awaitable, Callable, Iterator, Mapping, MutableMapping
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import BaseRoute, Match, Mount, Route, Router
from starlette.testclient import TestClient
from starlette.types import Receive, Scope, Send

from mockyard.mocks.spec import MockSpecError, check_method, check_name

UNHANDLED_HEADER = "x-mockyard-unhandled"
"""Set by :meth:`Mock.unhandled`; the mock host acts on it and strips it."""
DERIVED_HEADER = "x-mockyard-derived"
"""Set by :meth:`Mock.derived`: the answer was derived from another recording."""

Handler = Callable[..., Any]
Observer = Callable[[str, str, int, bytes, str], None]


class MockState(MutableMapping[str, Any]):
    """Per-mock in-memory state. Missing keys read as a new empty dict (``state["scans"][id]``).

    ``reset()`` restores a deep copy of the initial state and restarts :meth:`next_id` counters.
    """

    def __init__(self, initial: Mapping[str, Any] | None = None) -> None:
        self._initial = copy.deepcopy(dict(initial or {}))
        self._data: dict[str, Any] = {}
        self._counters: dict[str, itertools.count[int]] = {}
        self.reset()

    def reset(self) -> None:
        self._data = copy.deepcopy(self._initial)
        self._counters = {}

    def next_id(self, prefix: str = "", start: int = 1) -> str:
        """A string: ``next_id("scan")`` -> ``"scan-1"``, ``"scan-2"``...; ``next_id()`` ->
        ``"1"``...; ``next_id(start=100001)`` -> ``"100001"``... One counter per prefix;
        ``start`` applies when that counter is first used (after a reset too)."""
        if prefix not in self._counters:
            self._counters[prefix] = itertools.count(start)
        n = next(self._counters[prefix])
        return f"{prefix}-{n}" if prefix else str(n)

    def __getitem__(self, key: str) -> Any:
        if key not in self._data:
            self._data[key] = {}
        return self._data[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self._data[key] = value

    def __delitem__(self, key: str) -> None:
        del self._data[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __repr__(self) -> str:
        return f"MockState({self._data!r})"


def to_response(result: Any, *, where: str = "handler") -> Response:
    """Apply the return-value conventions."""
    if isinstance(result, Response):
        return result
    status, headers = 200, None
    if isinstance(result, tuple):
        if not 2 <= len(result) <= 3 or not isinstance(result[1], int):
            raise TypeError(
                f"{where} returned a tuple; use (body, status) or (body, status, headers)"
            )
        if len(result) == 3:
            headers = dict(result[2])
        result, status = result[0], result[1]
        if isinstance(result, Response):
            result.status_code = status
            for k, v in (headers or {}).items():
                result.headers[k] = v
            return result
    if result is None:
        return Response(status_code=204 if status == 200 else status, headers=headers)
    if isinstance(result, dict | list):
        return JSONResponse(result, status_code=status, headers=headers)
    if isinstance(result, str):
        return PlainTextResponse(result, status_code=status, headers=headers)
    if isinstance(result, bytes):
        return Response(result, status_code=status, headers=headers)
    raise TypeError(
        f"{where} returned {type(result).__name__}; return a dict/list (JSON), str, bytes, None, "
        "a Response, or a (body, status[, headers]) tuple"
    )


def route_template(routes: list[BaseRoute], method: str, path: str) -> str | None:
    """Template of the first route that fully matches, else None (also used for plain apps)."""
    scope = {"type": "http", "method": method, "path": path, "root_path": "", "headers": []}
    for route in routes:
        match, _ = route.matches(scope)
        if match == Match.FULL:
            if isinstance(route, Mount):
                return route.path.rstrip("/") + "/{path}"
            return getattr(route, "path", path)
    return None


def route_list(routes: list[BaseRoute]) -> list[tuple[str, str]]:
    """``[(method, template)]`` for Starlette-style routes (HEAD is implied by GET)."""
    out = []
    for route in routes:
        if isinstance(route, Route):
            for m in sorted(route.methods or {"GET"}):
                if m != "HEAD" or "GET" not in (route.methods or ()):
                    out.append((m, route.path))
        elif isinstance(route, Mount):
            for m, p in route_list(list(route.routes)):
                out.append((m, route.path.rstrip("/") + p))
    return out


class Mock:
    """A named mock: routes, per-mock :class:`MockState`, and a ``test_client()``."""

    def __init__(self, name: str, *, state: Mapping[str, Any] | None = None) -> None:
        self.name = check_name(name)
        self.state = MockState(state)
        self._routes: list[Route] = []
        self._keys: set[tuple[str, str]] = set()
        self._router: Router | None = None
        self._observers: list[Observer] = []
        self.fault_renderer: FaultRenderer | None = None
        """Set by :meth:`fault_response`: how injected fault statuses look for this mock."""

    # ---------------------------------------------------------------------------- routing

    def route(
        self, path: str, methods: list[str] | tuple[str, ...]
    ) -> Callable[[Handler], Handler]:
        if not isinstance(path, str) or not path.startswith("/"):
            raise MockSpecError(f"route path must start with '/', got {path!r}")
        methods = [check_method(m) for m in methods]

        def decorator(fn: Handler) -> Handler:
            for m in methods:
                key = (m, path)
                if key in self._keys:
                    raise MockSpecError(f"mock {self.name!r}: route {m} {path} is defined twice")
                self._keys.add(key)
            self._routes.append(Route(path, self._endpoint(fn, path), methods=methods))
            self._router = None
            return fn

        return decorator

    def get(self, path: str) -> Callable[[Handler], Handler]:
        return self.route(path, ["GET"])

    def post(self, path: str) -> Callable[[Handler], Handler]:
        return self.route(path, ["POST"])

    def put(self, path: str) -> Callable[[Handler], Handler]:
        return self.route(path, ["PUT"])

    def patch(self, path: str) -> Callable[[Handler], Handler]:
        return self.route(path, ["PATCH"])

    def delete(self, path: str) -> Callable[[Handler], Handler]:
        return self.route(path, ["DELETE"])

    def _endpoint(self, fn: Handler, path: str) -> Callable[[Request], Awaitable[Response]]:
        sig = inspect.signature(fn)
        params = list(sig.parameters.values())
        if not params or params[0].kind not in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        ):
            raise MockSpecError(
                f"handler {fn.__name__} for {path} must take the request as its first argument"
            )
        path_names = {
            seg[1:-1].split(":")[0]
            for seg in path.split("/")
            if seg.startswith("{") and seg.endswith("}")
        }
        takes_any = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params)
        wanted = {p.name for p in params[1:] if p.kind is not inspect.Parameter.VAR_KEYWORD}
        missing = {
            p.name
            for p in params[1:]
            if p.kind is not inspect.Parameter.VAR_KEYWORD
            and p.default is inspect.Parameter.empty
            and p.name not in path_names
        }
        if missing:
            have = ", ".join("{" + n + "}" for n in sorted(path_names)) or "no parameters"
            raise MockSpecError(
                f"handler {fn.__name__} takes {', '.join(sorted(missing))} but path {path} has "
                f"{have}; rename the argument to match the path or give it a default"
            )
        where = f"handler {fn.__name__} ({path})"

        async def endpoint(request: Request) -> Response:
            kwargs = {
                k: v for k, v in request.path_params.items() if takes_any or k in wanted
            }
            result = fn(request, **kwargs)
            if inspect.isawaitable(result):
                result = await result
            return to_response(result, where=where)

        endpoint.__name__ = fn.__name__
        return endpoint

    @property
    def routes(self) -> list[BaseRoute]:
        return list(self._routes)

    def route_list(self) -> list[tuple[str, str]]:
        return route_list(self.routes)

    def match(self, method: str, path: str) -> str | None:
        """Route template that serves ``method path``, or None."""
        return route_template(self.routes, method, path)

    def fault_response(
        self, *, presets: Mapping[str, int] | None = None
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Render injected fault statuses the way the real service does::

            @mock.fault_response(presets={"throttled": 429})
            def error(request, status, preset):
                return {"code": preset or status, "message": "Service unavailable"}, status

        A plain (not async) function returning what a handler returns. ``presets`` names
        errors a fault can ask for (``preset="throttled"``) with their default status."""

        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            self.fault_renderer = FaultRenderer(fn, dict(presets or {}))
            return fn

        return decorator

    # ---------------------------------------------------------------------------- helpers

    def reset(self) -> None:
        self.state.reset()

    def not_found(self, detail: Any = "not found") -> Response:
        return self.error(404, detail)

    def error(self, status: int, detail: Any = None) -> Response:
        """JSON error response: a str becomes ``{"error": detail}``; a dict/list is sent as-is."""
        body = {"error": detail or "error"} if detail is None or isinstance(detail, str) else detail
        return JSONResponse(body, status_code=status)

    def unhandled(self, detail: str | None = None, *, otherwise: Any = None,
                  **info: Any) -> Response:
        """The handler does not know this request: the mock host goes on as if no handler
        matched. While the mock has ``proxy:``, the call is forwarded and recorded; otherwise
        it gets ``otherwise`` (any handler return value, e.g. a recorded 404) when given, else
        a 501 naming ``detail`` and ``info`` (e.g. ``recorded=[...]``), recorded as unmatched
        (``mockyard mock calls <name> --unmatched``). Outside a host (``test_client()``) the
        answer is ``otherwise`` or that 501."""
        if otherwise is not None:
            resp = to_response(otherwise, where="mock.unhandled(otherwise=...)")
            resp.headers[UNHANDLED_HEADER] = "otherwise"
            return resp
        body: dict[str, Any] = {"error": f"mockyard: mock {self.name!r}: "
                                         f"{detail or 'the handler does not know this request'}"}
        body.update(info)
        return JSONResponse(body, status_code=501, headers={UNHANDLED_HEADER: "501"})

    @staticmethod
    def derived(body: Any, status: int = 200, *, source: str) -> Response:
        """A response built from another recorded response (``source`` says which), not
        recorded itself; the host notes it in the call record (``derived``)."""
        resp = to_response((body, status), where="mock.derived")
        resp.headers[DERIVED_HEADER] = source
        return resp

    def test_client(self) -> TestClient:
        """Sync httpx client calling this mock in-process (no network)."""
        return TestClient(self, base_url=f"http://{self.name}")

    # ---------------------------------------------------------------------------- ASGI

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self._router is None:
            self._router = Router(routes=list(self._routes))
        if scope["type"] != "http" or not self._observers:
            await self._router(scope, receive, send)
            return
        status = 0
        chunks: list[bytes] = []
        ctype = ""

        async def observe(message: Any) -> None:
            nonlocal status, ctype
            if message["type"] == "http.response.start":
                status = message["status"]
                for k, v in message.get("headers", []):
                    if k.lower() == b"content-type":
                        ctype = v.decode("latin-1")
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))
            await send(message)

        await self._router(scope, receive, observe)
        for obs in list(self._observers):
            obs(scope["method"], scope["path"], status, b"".join(chunks), ctype)


class FaultRenderer:
    """A mock's ``@mock.fault_response`` (``mockyard_emulators.core.service.NativeErrors``)."""

    def __init__(self, fn: Callable[..., Any], presets: dict[str, int]) -> None:
        self.fn = fn
        self.presets = presets

    def __call__(self, status: int, preset: str | None, scope: Scope) -> Any:
        from mockyard_emulators.core.service import response_answer

        result = self.fn(Request(scope), status, preset)
        return response_answer(to_response(result, where=f"fault_response {self.fn.__name__}"))
