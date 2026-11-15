"""Time-bounded outbound HTTP with a small retry, shared by the GHES, Gate and Kubernetes
clients. Every attempt is logged as one structured line."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

import httpx

from mockyard.standin.config import HttpConfig

log = logging.getLogger("mockyard.standin.outbound")

RETRYABLE = frozenset({502, 503, 504})
Sleep = Callable[[float], Awaitable[None]]


class OutboundError(RuntimeError):
    """A call failed for good: ``status`` is None for transport errors."""

    def __init__(self, target: str, method: str, url: str, message: str,
                 status: int | None = None, body: Any = None) -> None:
        super().__init__(f"{target} {method} {url}: {message}")
        self.target = target
        self.status = status
        self.body = body


def body_of(resp: httpx.Response) -> Any:
    if not resp.content:
        return None
    try:
        return resp.json()
    except ValueError:
        return resp.text[:2000]


async def call(
    client: httpx.AsyncClient,
    target: str,
    method: str,
    url: str,
    cfg: HttpConfig,
    *,
    retry_statuses: Iterable[int] = RETRYABLE,
    retry_transport: bool = True,
    sleep: Sleep = asyncio.sleep,
    **kw: Any,
) -> httpx.Response:
    """One request with ``cfg.retries`` extra attempts on transport errors (when
    ``retry_transport``) and on ``retry_statuses``. Returns the last response (any status);
    raises :class:`OutboundError` only for transport errors after the last attempt."""
    statuses = frozenset(retry_statuses)
    delay = cfg.backoff
    attempts = cfg.retries + 1
    for attempt in range(1, attempts + 1):
        started = time.monotonic()
        try:
            resp = await client.request(method, url, timeout=cfg.timeout, **kw)
        except httpx.TransportError as exc:
            log.warning("outbound error", extra={
                "target": target, "method": method, "url": url, "attempt": attempt,
                "error": f"{type(exc).__name__}: {exc}"})
            if not retry_transport or attempt == attempts:
                raise OutboundError(target, method, url, f"{type(exc).__name__}: {exc}") from exc
        else:
            log.info("outbound", extra={
                "target": target, "method": method, "url": url, "status": resp.status_code,
                "attempt": attempt, "ms": round((time.monotonic() - started) * 1000, 1)})
            if resp.status_code not in statuses or attempt == attempts:
                return resp
        await sleep(delay)
        delay *= 2
    raise AssertionError("unreachable")  # pragma: no cover
