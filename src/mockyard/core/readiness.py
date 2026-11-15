"""Bounded polling helpers."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TypeVar

from mockyard.core.errors import MockyardError, WaitTimeout

T = TypeVar("T")


def wait_until(
    probe: Callable[[], T | None],
    *,
    timeout: float,
    what: str,
    interval: float = 1.0,
    hint: str | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    """Call `probe` until it returns a truthy value, and return that value.

    Expected failures (`MockyardError`, including failed commands) raised by the probe count as
    "not yet"; the last one is reported if the wait times out. Other exceptions propagate.
    """
    deadline = clock() + timeout
    last: str = ""
    while True:
        try:
            value = probe()
            if value:
                return value
        except MockyardError as e:
            last = str(e).splitlines()[0] if str(e) else type(e).__name__
        if clock() >= deadline:
            detail = f" (last error: {last})" if last else ""
            raise WaitTimeout(f"timed out after {timeout:.0f}s waiting for {what}{detail}", hint)
        sleep(interval)
