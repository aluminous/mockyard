"""The ``/__mocks`` control API of a :class:`~mockyard.mocks.host.MockHost` (see docs/mocks.md)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, Router

from mockyard.mocks.spec import MockSpecError
from mockyard_emulators.core.service import faults_endpoint

if TYPE_CHECKING:
    from mockyard.mocks.host import Expectation, MockHost

CONTROL_PREFIX = "/__mocks"


class ControlError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def build_control_router(host: MockHost) -> Router:
    def route(path: str, methods: list[str]) -> Callable[[Any], Route]:
        def wrap(fn: Any) -> Route:
            async def endpoint(request: Request) -> Response:
                try:
                    result = fn(request, await _json_body(request))
                    if asyncio.iscoroutine(result):
                        result = await result
                except ControlError as exc:
                    return JSONResponse({"error": str(exc)}, status_code=exc.status)
                except MockSpecError as exc:
                    return JSONResponse({"error": str(exc)}, status_code=422)
                if isinstance(result, Response):
                    return result
                return JSONResponse(result)

            return Route(path, endpoint, methods=methods)

        return wrap

    def find_exp(exp_id: str) -> Expectation:
        for exp in host._expectations:
            if exp.id == exp_id:
                return exp
        raise ControlError(404, f"no expectation {exp_id!r} (expectations clear on reset)")

    @route("/healthz", ["GET"])
    def healthz(request: Request, body: Any) -> Any:
        errors = {e.name: e.error for e in host._entries.values() if e.status == "error"}
        return {"ok": True, "mocks": host.names(), "errors": errors, "test": host.test,
                **({"tls": host.tls_info} if host.tls_info else {})}

    @route("/mocks", ["GET"])
    def mocks(request: Request, body: Any) -> Any:
        return {"mocks": [host._entries[n].info() for n in host.names()]}

    @route("/mocks/{name}", ["GET"])
    def mock_info(request: Request, body: Any) -> Any:
        entry = host._entries.get(request.path_params["name"])
        if entry is None:
            raise ControlError(404, f"no mock {request.path_params['name']!r}")
        return entry.info()

    @route("/mocks/{name}/reload", ["POST"])
    def reload_one(request: Request, body: Any) -> Any:
        return host.reload(request.path_params["name"], force=bool((body or {}).get("force")))

    @route("/mocks/{name}/state", ["GET", "PUT", "PATCH"])
    def mock_state(request: Request, body: Any) -> Any:
        """A test's view of `mock.state` (a `Mock` folder mock): GET it, PUT replaces it,
        PATCH sets the given top-level keys. Reset with the mock (next test: initial)."""
        name = request.path_params["name"]
        entry = host._entries.get(name)
        loaded = entry.loaded if entry is not None else None
        if loaded is None or loaded.mock is None:
            raise ControlError(404, f"mock {name!r} has no state: only a folder mock whose "
                               "mock.py defines `mock = Mock(...)` has `mock.state`")
        state = loaded.mock.state
        if request.method != "GET":
            if not isinstance(body, dict):
                raise ControlError(400, f"{request.method} state needs a JSON object")
            with host._lock:
                if request.method == "PUT":
                    for key in list(state):
                        del state[key]
                for key, value in body.items():
                    state[key] = value
        try:
            return json.loads(json.dumps({key: state[key] for key in state}))
        except (TypeError, ValueError) as exc:
            raise ControlError(409, f"mock {name!r} state is not JSON: {exc}") from exc

    @route("/reload", ["POST"])
    def reload_all(request: Request, body: Any) -> Any:
        return {"results": host.reload_all(force=bool((body or {}).get("force")))}

    @route("/expectations", ["GET", "POST"])
    def expectations(request: Request, body: Any) -> Any:
        if request.method == "GET":
            return {"expectations": [host.expectation_info(e) for e in host._expectations]}
        if not isinstance(body, dict):
            raise ControlError(400, "POST /__mocks/expectations needs a JSON object")
        exp = host.expect(body)
        return JSONResponse(host.expectation_info(exp), status_code=201)

    @route("/expectations/{id}", ["GET", "DELETE"])
    def expectation(request: Request, body: Any) -> Any:
        exp = find_exp(request.path_params["id"])
        if request.method == "DELETE":
            host.remove_expectation(exp.id)
            return Response(status_code=204)
        return host.expectation_info(exp)

    @route("/expectations/{id}/calls", ["GET"])
    def expectation_calls(request: Request, body: Any) -> Any:
        exp = find_exp(request.path_params["id"])
        return {"calls": [c.public() for c in host.expectation_calls(exp)]}

    @route("/proxies", ["POST"])
    def proxies(request: Request, body: Any) -> Any:
        if not isinstance(body, dict) or not body.get("name") or not body.get("target"):
            raise ControlError(400, "POST /__mocks/proxies needs {name, target, host?}")
        return host.set_proxy(body["name"], body["target"], body.get("host")).info()

    @route("/calls", ["GET"])
    def calls(request: Request, body: Any) -> Any:
        q = request.query_params
        found = host.calls(
            mock=q.get("mock"),
            method=q.get("method"),
            path=q.get("path"),
            unmatched=q.get("unmatched", "").lower() in ("1", "true", "yes"),
            after=int(q.get("after", "0") or 0),
        )
        if q.get("status"):
            found = [c for c in found if str(c.status) == q["status"]]
        return {"calls": [c.public() for c in found],
                "tls_failures": host.tls_failures(q.get("mock"))}

    @route("/verify", ["POST"])
    def verify(request: Request, body: Any) -> Any:
        return host.verify(after=int(request.query_params.get("after", "0") or 0))

    @route("/reset", ["POST"])
    def reset(request: Request, body: Any) -> Any:
        host.reset()
        return {"ok": True}

    @route("/faults", ["GET", "PUT", "DELETE"])
    async def faults(request: Request, body: Any) -> Any:
        if request.method == "PUT" and not isinstance(body, dict):
            raise ControlError(400, "PUT /__mocks/faults needs a JSON object")
        return await fault_endpoint(request, "/faults")

    @route("/faults/{id}", ["GET", "DELETE"])
    async def fault_one(request: Request, body: Any) -> Any:
        return await fault_endpoint(request, f"/faults/{request.path_params['id']}")

    async def fault_endpoint(request: Request, sub: str) -> Response:
        return await faults_endpoint(request, sub, host.faults, host.set_fault,
                                     clear=host.clear_faults, decorate=host_fault)

    def host_fault(info: dict[str, Any]) -> dict[str, Any]:
        return {"mock": info["service"], **info}

    @route("/test", ["PUT"])
    def test(request: Request, body: Any) -> Any:
        if not isinstance(body, dict) or "test" not in body:
            raise ControlError(400, 'PUT /__mocks/test needs {"test": "<id>" or null}')
        host.set_test(body["test"])
        return {"test": host.test}

    @route("/shutdown", ["POST"])
    def shutdown(request: Request, body: Any) -> Any:
        if host.shutdown_hook is None:
            raise ControlError(
                409, "this mock host does not stop on request: only a host started with "
                "`mockyard mock run` does. In an environment the mocks run in the emulator "
                "Pod (`mockyard down` stops the environment); a host embedded in a test "
                "process stops with it")
        host.shutdown_hook()
        return {"ok": True, "stopping": True}

    async def not_found(request: Request) -> Response:
        return JSONResponse(
            {"error": f"no control endpoint {request.method} {CONTROL_PREFIX}"
                      f"{request.url.path}; see docs/mocks.md"},
            status_code=404,
        )

    routes = [healthz, mocks, mock_info, mock_state, reload_one, reload_all, expectations,
              expectation, expectation_calls, proxies, calls, verify, reset, faults, fault_one,
              test, shutdown]
    router = Router(routes=routes)
    router.default = not_found  # type: ignore[assignment]
    return router


async def _json_body(request: Request) -> Any:
    raw = await request.body()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise ControlError(400, f"request body is not JSON: {exc}") from exc
