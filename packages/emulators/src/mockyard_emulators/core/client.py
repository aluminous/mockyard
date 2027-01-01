"""Clients for the admin API, and the :class:`EventSink` emulators report through."""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

import httpx

from mockyard_emulators.core.http import trust_env
from mockyard_emulators.core.journal import Event, EventDraft, Journal, Redactor
from mockyard_emulators.core.store import EntityRecord

log = logging.getLogger(__name__)

# ------------------------------------------------------------------------------- admin clients


@dataclass(frozen=True, slots=True)
class EventPage:
    events: list[Event]
    last_seq: int
    epoch: int


@dataclass(frozen=True, slots=True)
class Watermark:
    journal: int
    projected: int | None


def _drafts_payload(
    events: Sequence[EventDraft], batch_id: str | None, exempt_keys: Iterable[str] = ()
) -> dict[str, Any]:
    body: dict[str, Any] = {"events": [d.to_dict() for d in events]}
    if batch_id is not None:
        body["batch_id"] = batch_id
    exempt = sorted(exempt_keys)
    if exempt:
        body["exempt_keys"] = exempt
    return body


def _page(raw: dict[str, Any]) -> EventPage:
    return EventPage([Event.from_dict(e) for e in raw["events"]], raw["last_seq"], raw["epoch"])


def _events_params(after: int, limit: int, wait: float) -> dict[str, Any]:
    return {"after": after, "limit": limit, "wait": wait}


class AdminClient:
    """Synchronous client. ``base_url`` points at the admin mount, e.g. ``http://h:8080/__admin``."""

    def __init__(
        self, base_url: str, *, timeout: float = 10.0, transport: httpx.BaseTransport | None = None
    ) -> None:
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"), timeout=timeout, transport=transport,
            trust_env=trust_env(base_url),
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> AdminClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _json(self, method: str, url: str, **kw: Any) -> Any:
        resp = self._http.request(method, url, **kw)
        resp.raise_for_status()
        return resp.json()

    def append(
        self,
        events: Sequence[EventDraft],
        *,
        batch_id: str | None = None,
        exempt_keys: Iterable[str] = (),
    ) -> list[int]:
        body = _drafts_payload(events, batch_id, exempt_keys)
        return self._json("POST", "/events", json=body)["seqs"]

    def events(self, after: int = 0, *, limit: int = 1000, wait: float = 0.0) -> EventPage:
        kw: dict[str, Any] = {"params": _events_params(after, limit, wait)}
        if wait:
            kw["timeout"] = httpx.Timeout(wait + 10.0)
        return _page(self._json("GET", "/events", **kw))

    def entities(self, prefix: str = "") -> list[EntityRecord]:
        raw = self._json("GET", "/entities", params={"prefix": prefix})
        return [EntityRecord.from_dict(r) for r in raw["entities"]]

    def entity(self, path: str) -> EntityRecord | None:
        resp = self._http.get(f"/entities/{path}")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return EntityRecord.from_dict(resp.json())

    def watermark(self) -> Watermark:
        raw = self._json("GET", "/watermark")
        return Watermark(raw["journal"], raw["projected"])

    def bump_epoch(self) -> int:
        return self._json("POST", "/epoch")["epoch"]

    def set_test(self, test_id: str | None) -> int:
        return self._json("PUT", "/test", json={"test": test_id})["seq"]

    def reconcile(self) -> dict[str, Any]:
        return self._json("POST", "/reconcile")

    def healthz(self) -> dict[str, Any]:
        return self._json("GET", "/healthz")


class AsyncAdminClient:
    """Async twin of :class:`AdminClient`."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"), timeout=timeout, transport=transport,
            trust_env=trust_env(base_url),
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> AsyncAdminClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def _json(self, method: str, url: str, **kw: Any) -> Any:
        resp = await self._http.request(method, url, **kw)
        resp.raise_for_status()
        return resp.json()

    async def append(
        self,
        events: Sequence[EventDraft],
        *,
        batch_id: str | None = None,
        exempt_keys: Iterable[str] = (),
    ) -> list[int]:
        body = _drafts_payload(events, batch_id, exempt_keys)
        raw = await self._json("POST", "/events", json=body)
        return raw["seqs"]

    async def events(self, after: int = 0, *, limit: int = 1000, wait: float = 0.0) -> EventPage:
        kw: dict[str, Any] = {"params": _events_params(after, limit, wait)}
        if wait:
            kw["timeout"] = httpx.Timeout(wait + 10.0)
        return _page(await self._json("GET", "/events", **kw))

    async def entities(self, prefix: str = "") -> list[EntityRecord]:
        raw = await self._json("GET", "/entities", params={"prefix": prefix})
        return [EntityRecord.from_dict(r) for r in raw["entities"]]

    async def entity(self, path: str) -> EntityRecord | None:
        resp = await self._http.get(f"/entities/{path}")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return EntityRecord.from_dict(resp.json())

    async def watermark(self) -> Watermark:
        raw = await self._json("GET", "/watermark")
        return Watermark(raw["journal"], raw["projected"])

    async def bump_epoch(self) -> int:
        return (await self._json("POST", "/epoch"))["epoch"]

    async def set_test(self, test_id: str | None) -> int:
        return (await self._json("PUT", "/test", json={"test": test_id}))["seq"]

    async def reconcile(self) -> dict[str, Any]:
        return await self._json("POST", "/reconcile")

    async def healthz(self) -> dict[str, Any]:
        return await self._json("GET", "/healthz")


# ----------------------------------------------------------------------------------- EventSink


@runtime_checkable
class EventSink(Protocol):
    """What an emulator reports through. ``emit`` never raises for transport problems.

    It does raise ``ValueError``/``TypeError`` for programming errors (bad kind or entity path,
    non-JSON data), in every implementation, so they surface in unit tests.
    """

    source: str

    def emit(
        self,
        kind: str,
        data: Mapping[str, Any] | None = None,
        *,
        entity: str | None = None,
        state: Mapping[str, Any] | None = None,
        deleted: bool = False,
        correlation: str | None = None,
    ) -> None: ...

    def register_secret(self, value: str) -> None: ...

    def flush(self, timeout: float = 5.0) -> bool: ...

    def stats(self) -> dict[str, Any]: ...

    def close(self) -> None: ...


class InProcessEventSink:
    """Appends straight to a :class:`Journal` in the same process."""

    def __init__(self, journal: Journal, source: str, *, exempt_keys: Iterable[str] = ()) -> None:
        self.journal = journal
        self.source = source
        self.exempt_keys = tuple(exempt_keys)
        self._sent = 0
        self._failed = 0
        self._last_error: str | None = None

    def emit(
        self,
        kind: str,
        data: Mapping[str, Any] | None = None,
        *,
        entity: str | None = None,
        state: Mapping[str, Any] | None = None,
        deleted: bool = False,
        correlation: str | None = None,
    ) -> None:
        draft = EventDraft(self.source, kind, data, entity, state, deleted, correlation)
        try:
            self.journal.append_many([draft], exempt_keys=self.exempt_keys)
        except OSError as exc:  # journal file trouble must not break the emulator
            self._failed += 1
            self._last_error = f"{type(exc).__name__}: {exc}"
            log.warning("journal append failed: %s", exc)
            return
        self._sent += 1

    def register_secret(self, value: str) -> None:
        self.journal.register_secret(value)

    def flush(self, timeout: float = 5.0) -> bool:
        return True

    def stats(self) -> dict[str, Any]:
        return {
            "sink": "in-process",
            "sent": self._sent,
            "dropped": self._failed,
            "failed_attempts": self._failed,
            "queued": 0,
            "last_error": self._last_error,
            "healthy": self._failed == 0,
        }

    def close(self) -> None:
        pass


class HttpEventSink:
    """Posts events to ``control`` from a background thread; never raises into the caller.

    ``emit`` redacts locally (secrets registered here never leave the process), enqueues and
    returns. The worker sends batches of up to ``batch_size`` events, waiting at most ``linger``
    seconds to fill one. A failed batch is retried indefinitely with capped exponential backoff,
    keeping its ``batch_id``, so control drops the duplicate if an earlier attempt was applied;
    events emitted before control is reachable are delivered, in order, once it comes up.
    The queue holds at most ``max_queue`` events; when it is full the OLDEST queued events are
    dropped and counted. :meth:`stats` reports unhealthy while a failing backlog exists or after
    any drop; serve it from the emitting process's ``/healthz``.
    """

    def __init__(
        self,
        base_url: str,
        source: str,
        *,
        batch_size: int = 100,
        linger: float = 0.01,
        max_queue: int = 10_000,
        backoff: float = 0.1,
        max_backoff: float = 2.0,
        timeout: float = 5.0,
        redactor: Redactor | None = None,
        exempt_keys: Iterable[str] = (),
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.source = source
        self.redactor = redactor or Redactor(exempt_keys=exempt_keys)
        self.exempt_keys = tuple(exempt_keys)
        self.batch_size = batch_size
        self.linger = linger
        self.max_queue = max_queue
        self.backoff = backoff
        self.max_backoff = max_backoff
        self._client = AdminClient(base_url, timeout=timeout, transport=transport)
        self._queue: deque[EventDraft] = deque()
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._in_flight = 0  # events in the batch being sent
        self._sent = 0
        self._dropped = 0
        self._failed_attempts = 0
        self._batches = 0
        self._last_error: str | None = None
        self._failing = False
        self._closed = False
        self._thread = threading.Thread(target=self._run, name=f"sink-{source}", daemon=True)
        self._thread.start()

    def emit(
        self,
        kind: str,
        data: Mapping[str, Any] | None = None,
        *,
        entity: str | None = None,
        state: Mapping[str, Any] | None = None,
        deleted: bool = False,
        correlation: str | None = None,
    ) -> None:
        draft = EventDraft(
            self.source,
            kind,
            self.redactor.redact(dict(data or {})),
            entity,
            None if state is None else self.redactor.redact(state),
            deleted,
            correlation,
        )
        with self._cond:
            if self._closed:
                self._dropped += 1
                self._last_error = "sink closed"
                return
            if len(self._queue) >= self.max_queue:
                self._queue.popleft()
                self._dropped += 1
                self._last_error = "queue full: dropped the oldest event"
            self._queue.append(draft)
            self._cond.notify_all()

    def register_secret(self, value: str) -> None:
        self.redactor.register_secret(value)

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait until every queued event was delivered (or dropped). False on timeout."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._queue or self._in_flight:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)
        return True

    def stats(self) -> dict[str, Any]:
        with self._cond:
            queued = len(self._queue) + self._in_flight
            return {
                "sink": "http",
                "sent": self._sent,
                "batches": self._batches,
                "dropped": self._dropped,
                "failed_attempts": self._failed_attempts,
                "queued": queued,
                "last_error": self._last_error,
                "healthy": self._dropped == 0 and not (self._failing and queued),
            }

    def close(self, timeout: float = 5.0) -> None:
        """Try to deliver what is queued for up to ``timeout``, then stop (the rest is dropped)."""
        if self._closed:
            return
        self.flush(timeout)
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        self._stop.set()
        self._thread.join(timeout)
        with self._cond:
            self._dropped += len(self._queue) + self._in_flight
            self._queue.clear()
        self._client.close()

    # -- worker

    def _take_batch(self) -> list[EventDraft] | None:
        with self._cond:
            while not self._queue:
                if self._closed:
                    return None
                self._cond.wait()
            deadline = time.monotonic() + self.linger
            while len(self._queue) < self.batch_size and not self._closed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(remaining)
            n = min(len(self._queue), self.batch_size)
            batch = [self._queue.popleft() for _ in range(n)]
            self._in_flight = n
            return batch

    def _run(self) -> None:
        while True:
            batch = self._take_batch()
            if batch is None:
                return
            delivered = self._send(batch)
            with self._cond:
                if delivered:
                    self._in_flight = 0
                self._cond.notify_all()
            if not delivered:
                return  # stopping; close() counts the in-flight batch as dropped

    def _send(self, batch: list[EventDraft]) -> bool:
        """Deliver ``batch`` (retrying forever, same batch_id). False only when stopping."""
        batch_id = uuid.uuid4().hex
        delay = self.backoff
        while not self._stop.is_set():
            try:
                self._client.append(batch, batch_id=batch_id, exempt_keys=self.exempt_keys)
            except (httpx.HTTPError, ValueError) as exc:
                rejected = isinstance(exc, httpx.HTTPStatusError) and (
                    exc.response.status_code < 500
                )
                with self._cond:
                    self._failed_attempts += 1
                    self._last_error = f"{type(exc).__name__}: {exc}"
                    self._failing = True
                    if rejected:  # control refused the batch: retrying will not help
                        self._dropped += len(batch)
                        log.warning("control rejected %d events: %s", len(batch), exc)
                        return True
                self._stop.wait(delay)
                delay = min(delay * 2, self.max_backoff)
                continue
            with self._cond:
                self._sent += len(batch)
                self._batches += 1
                self._failing = False
            return True
        return False
