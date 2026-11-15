"""A fixed-window rate limit per client token (FX quotes are expensive upstream)."""

import math
import time

from fastapi import HTTPException, status

QUOTES_PER_WINDOW = 3
WINDOW_SECONDS = 60


class RateLimiter:
    def __init__(self, limit: int = QUOTES_PER_WINDOW, window: float = WINDOW_SECONDS) -> None:
        self.limit = limit
        self.window = window
        self._windows: dict[str, tuple[float, int]] = {}

    def hit(self, token: str) -> None:
        now = time.monotonic()
        start, count = self._windows.get(token, (now, 0))
        if now - start >= self.window:
            start, count = now, 0
        if count >= self.limit:
            retry_after = max(1, math.ceil(self.window - (now - start)))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"rate limit exceeded: {self.limit} quotes per {int(self.window)} s",
                headers={"Retry-After": str(retry_after)},
            )
        self._windows[token] = (start, count + 1)
