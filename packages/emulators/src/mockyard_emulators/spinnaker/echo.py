"""Echo REST event forwarding, fed by the executor's state changes.

Shapes from ``echo/examples/<plain|wrap|flatten>/*.json`` (complete deliveries; content by
Orca 2.19.0, forwarding by Echo 2.15.0):

* plain: ``{details: {source: "orca", type, created (ms as string), application,
  requestHeaders: {}}, content, eventId}``; pipeline content ``{execution, executionId}``;
  stage content ``{standalone, canceled, context, startTime, [endTime], executionId, stageId,
  isSynthetic, name, execution}``; task content adds ``taskName`` (``<stage type>.<task>``)
  and has no ``endTime``;
* ``wrap: true``: ``{payload: <plain>, eventName: "spinnaker_events"}``;
* ``flatten: true``: ``details`` and ``content`` are compact JSON strings;
* ``POST <url>/`` with ``Content-Type: application/json; charset=UTF-8``,
  ``User-Agent: okhttp/3.14.9``;
* event types ``orca:{pipeline,stage,task}:{starting,complete,failed}`` and
  ``orca:stage:skipped``; a failing receiver gets exactly ``retryCount`` attempts ~200 ms apart
  (``echo/toggle-500``), then the event is dropped.

Real arrival order is not emission order; ``order: shuffled`` (seeded) reorders deliveries
within ``timing.echo_shuffle_window``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from mockyard_emulators.core import EventSink, entity_path
from mockyard_emulators.spinnaker.config import EchoConfig, EchoEndpoint
from mockyard_emulators.spinnaker.model import Execution, Stage, Task, new_uuid, now_ms
from mockyard_emulators.spinnaker.timing import Timing

log = logging.getLogger(__name__)
USER_AGENT = "okhttp/3.14.9"
EVENTS_KEPT = 5000
"""Emitted events kept for ``GET /__spinnaker/echo`` (the most recent; each holds a copy of
the execution)."""


@dataclass
class EchoEvent:
    type: str
    execution_id: str
    body: dict[str, Any]
    stage: str | None
    task: str | None


def echo_trigger(trigger: Mapping[str, Any]) -> dict[str, Any]:
    """The trigger as Orca's Echo listener serializes it (``echo/examples/*``): the whole
    trigger again under ``other``, then the typed fields (no ``expectedArtifacts``)."""
    out: dict[str, Any] = {"other": dict(trigger),
                           "resolvedExpectedArtifacts": trigger.get("resolvedExpectedArtifacts",
                                                                    [])}
    for key in ("type", "user", "parameters", "artifacts", "notifications", "strategy",
                "dryRun", "rebake"):
        if key in trigger:
            out[key] = trigger[key]
    return out


def build_event(kind: str, execution: Execution, stage: Stage | None = None,
                task: Task | None = None) -> EchoEvent:
    etype = f"orca:{kind}"
    body_exec = execution.to_json()
    body_exec["trigger"] = echo_trigger(body_exec["trigger"])
    if stage is None:
        content: dict[str, Any] = {"execution": body_exec, "executionId": execution.id}
    else:
        content = {"standalone": False, "canceled": execution.canceled,
                   "context": stage.context}
        if stage.start_time is not None:
            content["startTime"] = stage.start_time
        if task is None and kind.endswith((":complete", ":failed", ":skipped")) and \
                stage.end_time is not None:
            content["endTime"] = stage.end_time
        content.update({"executionId": execution.id, "stageId": stage.id,
                        "isSynthetic": stage.synthetic, "name": stage.name})
        if task is not None:
            content["taskName"] = f"{stage.type}.{task.name}"
        content["execution"] = body_exec
    body = {
        "details": {"source": "orca", "type": etype, "created": str(now_ms()),
                    "application": execution.application, "requestHeaders": {}},
        "content": content,
        "eventId": new_uuid(),
    }
    # Serialize now: the execution keeps changing after the event is emitted.
    frozen = json.loads(json.dumps(body))
    return EchoEvent(etype, execution.id, frozen, stage.name if stage else None,
                     task.name if task else None)


def shape_for(endpoint: EchoEndpoint, body: Mapping[str, Any]) -> dict[str, Any]:
    if endpoint.flatten:
        return {"details": json.dumps(body["details"], separators=(",", ":")),
                "content": json.dumps(body["content"], separators=(",", ":")),
                "eventId": body["eventId"]}
    if endpoint.wrap:
        return {endpoint.field_name: dict(body), "eventName": endpoint.event_name}
    return dict(body)


def endpoint_url(endpoint: EchoEndpoint) -> str:
    return endpoint.url if endpoint.url.endswith("/") else endpoint.url + "/"


class EchoPublisher:
    """Executor listener: builds each event once and delivers it to every endpoint."""

    def __init__(self, config: EchoConfig, timing: Timing, sink: EventSink, store: Any,
                 client_factory: Any) -> None:
        self.config = config
        self.timing = timing
        self.sink = sink
        self.store = store
        self.client_factory = client_factory
        self.rng = random.Random(config.seed)
        self.queues: list[asyncio.Queue[EchoEvent | None]] = []
        self.workers: list[asyncio.Task[None]] = []
        self.inflight: set[asyncio.Task[None]] = set()
        self.deliveries: list[dict[str, Any]] = []
        """Every attempt (also reported as ``spinnaker/echo/<n>-<type>`` entities)."""
        self.events: deque[EchoEvent] = deque(maxlen=EVENTS_KEPT)
        self.pending = 0
        self._serving: list[EchoEndpoint] = []
        """The endpoints the workers were started for."""
        self._retired: list[asyncio.Task[None]] = []
        """Workers of a previous endpoint list, finishing what was queued for them."""

    def start(self) -> None:
        if self.workers:
            return
        self._serving = list(self.config.endpoints)
        for endpoint in self._serving:
            q: asyncio.Queue[EchoEvent | None] = asyncio.Queue()
            self.queues.append(q)
            self.workers.append(asyncio.create_task(self._worker(endpoint, q)))

    def _follow_config(self) -> None:
        """A config reload changed the endpoint list: the old workers deliver what is
        already queued for them and end; new events go to new workers (assumed)."""
        if not self.workers or self._serving == list(self.config.endpoints):
            return
        for q in self.queues:
            q.put_nowait(None)
        self._retired = [t for t in self._retired if not t.done()] + self.workers
        self.workers, self.queues = [], []
        self.start()

    async def stop(self) -> None:
        tasks = self.workers + self._retired + list(self.inflight)
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self.workers.clear()
        self.queues.clear()
        self._retired.clear()
        self.inflight.clear()

    async def reset(self) -> None:
        await self.stop()
        self.rng = random.Random(self.config.seed)
        self.deliveries.clear()
        self.events.clear()
        self.pending = 0
        self.start()

    def on_event(self, kind: str, execution: Execution, stage: Stage | None = None,
                 task: Task | None = None) -> None:
        event = build_event(kind, execution, stage, task)
        self.events.append(event)
        if not self.config.endpoints:
            return
        self._follow_config()
        if not self.workers:
            self.start()
        self.pending += len(self.config.endpoints)
        if self.config.order == "shuffled":
            for endpoint in self.config.endpoints:
                delay = self.rng.uniform(0, self.timing.echo_shuffle_window)
                t = asyncio.create_task(self._delayed(endpoint, event, delay))
                self.inflight.add(t)
                t.add_done_callback(self.inflight.discard)
            return
        for q in self.queues:
            q.put_nowait(event)

    async def _delayed(self, endpoint: EchoEndpoint, event: EchoEvent, delay: float) -> None:
        await self.timing.sleep(delay)
        await self._deliver(endpoint, event)

    async def _worker(self, endpoint: EchoEndpoint, q: asyncio.Queue[EchoEvent | None]) -> None:
        while True:
            event = await q.get()
            if event is None:
                return
            try:
                await self._deliver(endpoint, event)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("echo delivery failed unexpectedly")

    async def drain(self, timeout: float = 10.0) -> bool:
        """Wait until every emitted event was delivered or dropped."""
        deadline = time.monotonic() + timeout
        while self.pending > 0:
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.005)
        return True

    async def _deliver(self, endpoint: EchoEndpoint, event: EchoEvent) -> None:
        try:
            await self._attempts(endpoint, event)
        finally:
            self.pending = max(0, self.pending - 1)

    async def _attempts(self, endpoint: EchoEndpoint, event: EchoEvent) -> None:
        body = shape_for(endpoint, event.body)
        data = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode()
        url = endpoint_url(endpoint)
        client = self.client_factory()
        for attempt in range(1, endpoint.retry_count + 1):
            started = time.monotonic()
            status: int | None = None
            error: str | None = None
            try:
                request = client.build_request("POST", url, content=data)
                parts = request.url
                headers = [("Content-Type", "application/json; charset=UTF-8"),
                           ("Content-Length", str(len(data)))]
                headers += list(endpoint.headers.items())
                host = parts.host + (f":{parts.port}" if parts.port else "")
                headers += [("Host", host), ("Connection", "Keep-Alive"),
                            ("Accept-Encoding", "gzip"), ("User-Agent", USER_AGENT)]
                request.headers = httpx.Headers(headers)
                # OkHttp follows redirects (307/308 keep method and body): a receiver that
                # redirects "<path>/" to "<path>" still gets the event.
                with self.timing.io():
                    # Not wait_for: before Python 3.12 it swallows a cancel that arrives as the
                    # answer completes, and stop() then waits for this worker forever.
                    async with asyncio.timeout(self.timing.read_timeout()):
                        resp = await client.send(request, follow_redirects=True)
                    await resp.aread()
                status = resp.status_code
                if status >= 300:
                    error = f"HTTP {status}"
            except (httpx.HTTPError, TimeoutError) as exc:
                error = f"{type(exc).__name__}: {exc}"
            self._record(endpoint, event, attempt, status, error,
                         int((time.monotonic() - started) * 1000))
            if error is None:
                return
            if attempt < endpoint.retry_count:
                await self.timing.sleep(self.timing.echo_retry)

    def _record(self, endpoint: EchoEndpoint, event: EchoEvent, attempt: int,
                status: int | None, error: str | None, ms: int) -> None:
        n = self.store.next_echo()
        record = {
            "n": n, "type": event.type, "endpoint": endpoint_url(endpoint),
            "wrap": endpoint.wrap, "flatten": endpoint.flatten,
            "eventId": event.body["eventId"], "execution": event.execution_id,
            "stage": event.stage, "task": event.task, "attempt": attempt,
            "attempts": endpoint.retry_count, "status": status, "error": error,
            "delivered": error is None, "ms": ms,
            "dropped": error is not None and attempt >= endpoint.retry_count,
        }
        self.deliveries.append(record)
        self.sink.emit("spinnaker.echo.delivery", {k: record[k] for k in (
            "type", "endpoint", "eventId", "execution", "attempt", "status", "error")},
            entity=entity_path("spinnaker", "echo", f"{n}-{event.type.replace(':', '_')}"),
            state=record, correlation=event.execution_id)
