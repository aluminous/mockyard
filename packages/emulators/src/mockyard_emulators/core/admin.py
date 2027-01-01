"""The admin API (Starlette), mounted under ``/__admin`` in the control process."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from mockyard_emulators.core.config import ConfigRegistry
from mockyard_emulators.core.journal import Event, EventDraft, Journal
from mockyard_emulators.core.projector import Projector
from mockyard_emulators.core.store import StateStore

MAX_WAIT = 60.0
MAX_LIMIT = 5000
DEFAULT_LIMIT = 1000
MAX_BATCH = 1000
BATCH_ID_MEMORY = 4096

HealthProvider = Callable[[], dict[str, Any]]


def healthz_route(path: str = "/healthz", **providers: HealthProvider) -> Route:
    """A ``GET /healthz`` route reporting each provider's dict; ``ok`` is false when any of them
    reports ``healthy: false``. Emulators add one with ``sink=my_sink.stats``."""

    async def healthz(request: Request) -> JSONResponse:
        body: dict[str, Any] = {name: fn() for name, fn in providers.items()}
        ok = all(v.get("healthy", True) for v in body.values() if isinstance(v, dict))
        return JSONResponse({"ok": ok, **body}, status_code=200)

    return Route(path, healthz, methods=["GET"])


def _bad(message: str, status: int = 422) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def _float_param(request: Request, name: str, default: float) -> float:
    raw = request.query_params.get(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        raise HTTPException(422, f"{name} must be a number") from None


def _int_param(request: Request, name: str, default: int) -> int:
    raw = request.query_params.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        raise HTTPException(422, f"{name} must be an integer") from None


async def _wait_unless_disconnected(
    request: Request, journal: Journal, after: int, wait: float, limit: int
) -> list[Event]:
    """Long-poll, but give up as soon as the client goes away (so shutdown is not held up)."""
    if wait <= 0 or journal.last_seq > after:
        return journal.read(after, limit)

    async def disconnected() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass

    waiter = asyncio.ensure_future(journal.wait_for(after, wait, limit))
    watcher = asyncio.ensure_future(disconnected())
    try:
        await asyncio.wait({waiter, watcher}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        watcher.cancel()
        if not waiter.done():
            waiter.cancel()
    return waiter.result() if waiter.done() and not waiter.cancelled() else []


def create_admin_app(
    journal: Journal,
    store: StateStore,
    *,
    projector: Projector | None = None,
    config: ConfigRegistry | None = None,
    health: dict[str, HealthProvider] | None = None,
) -> Starlette:
    """Build the admin ASGI app. ``store`` must be fed by ``journal`` (``add_listener``)."""
    recent_batches: OrderedDict[str, list[int]] = OrderedDict()

    async def post_events(request: Request) -> Response:
        try:
            body = await request.json()
        except ValueError:
            return _bad("body must be JSON", 400)
        batch_id = None
        exempt: list[str] = []
        if isinstance(body, dict) and "events" in body:
            batch_id = body.get("batch_id")
            exempt = body.get("exempt_keys") or []
            if not isinstance(exempt, list) or not all(isinstance(k, str) for k in exempt):
                return _bad("exempt_keys must be a list of strings")
            items = body["events"]
            single = False
        elif isinstance(body, list):
            items, single = body, False
        else:
            items, single = [body], True
        if not isinstance(items, list) or len(items) > MAX_BATCH:
            return _bad(f"events must be a list of at most {MAX_BATCH}")
        if batch_id is not None and batch_id in recent_batches:
            return JSONResponse({"seqs": recent_batches[batch_id], "duplicate": True})
        try:
            drafts = [EventDraft.from_dict(raw) for raw in items]
            events = journal.append_many(drafts, exempt_keys=exempt)
        except (ValueError, TypeError) as exc:
            return _bad(str(exc))
        seqs = [e.seq for e in events]
        if batch_id is not None:
            recent_batches[str(batch_id)] = seqs
            while len(recent_batches) > BATCH_ID_MEMORY:
                recent_batches.popitem(last=False)
        out: dict[str, Any] = {"seqs": seqs}
        if single:
            out["seq"] = seqs[0]
        return JSONResponse(out)

    async def get_events(request: Request) -> Response:
        after = _int_param(request, "after", 0)
        limit = min(max(_int_param(request, "limit", DEFAULT_LIMIT), 1), MAX_LIMIT)
        wait = min(max(_float_param(request, "wait", 0.0), 0.0), MAX_WAIT)
        events = await _wait_unless_disconnected(request, journal, after, wait, limit)
        return JSONResponse(
            {
                "events": [e.to_dict() for e in events],
                "last_seq": journal.last_seq,
                "epoch": journal.epoch,
            }
        )

    async def list_entities(request: Request) -> Response:
        prefix = request.query_params.get("prefix", "")
        seq, epoch, records = store.snapshot(prefix)
        return JSONResponse(
            {"entities": [r.to_dict() for r in records], "seq": seq, "epoch": epoch}
        )

    async def get_entity(request: Request) -> Response:
        record = store.get(request.path_params["path"])
        if record is None:
            return _bad("no such entity", 404)
        return JSONResponse(record.to_dict())

    async def get_watermark(request: Request) -> Response:
        return JSONResponse(
            {
                "journal": journal.last_seq,
                "projected": None if projector is None else projector.watermark,
            }
        )

    async def post_epoch(request: Request) -> Response:
        event = journal.bump_epoch()
        return JSONResponse({"epoch": event.epoch, "seq": event.seq})

    async def put_test(request: Request) -> Response:
        try:
            body = await request.json()
        except ValueError:
            return _bad("body must be JSON", 400)
        if not isinstance(body, dict) or "test" not in body:
            return _bad('body must be {"test": <id or null>}')
        try:
            event = journal.set_test(body["test"])
        except ValueError as exc:
            return _bad(str(exc))
        return JSONResponse({"test": event.test, "seq": event.seq})

    async def post_reconcile(request: Request) -> Response:
        if config is None:
            return _bad("no config registry in this process", 404)
        return JSONResponse(await run_in_threadpool(config.reconcile))

    def control_health() -> dict[str, Any]:
        out: dict[str, Any] = {
            "seq": journal.last_seq,
            "epoch": journal.epoch,
            "test": journal.test,
        }
        if projector is not None:
            out["projector"] = projector.stats()
            out["healthy"] = projector.last_error is None
        return out

    routes = [
        Route("/events", post_events, methods=["POST"]),
        Route("/events", get_events, methods=["GET"]),
        Route("/entities", list_entities, methods=["GET"]),
        Route("/entities/{path:path}", get_entity, methods=["GET"]),
        Route("/watermark", get_watermark, methods=["GET"]),
        Route("/epoch", post_epoch, methods=["POST"]),
        Route("/test", put_test, methods=["PUT"]),
        Route("/reconcile", post_reconcile, methods=["POST"]),
        healthz_route(control=control_health, **(health or {})),
    ]

    async def http_error(request: Request, exc: Exception) -> Response:
        assert isinstance(exc, HTTPException)
        return _bad(str(exc.detail), exc.status_code)

    return Starlette(routes=routes, exception_handlers={HTTPException: http_error})
