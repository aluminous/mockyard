"""Cumulative cost ceiling: no new run starts once the spend reached the ceiling."""

from __future__ import annotations

import threading


class Budget:
    def __init__(self, max_usd: float | None) -> None:
        self.max_usd = max_usd
        self.spent = 0.0
        self.estimated = False  # True once any added cost was an estimate
        self._lock = threading.Lock()
        self.refused: list[str] = []

    def can_start(self, label: str = "") -> bool:
        """Checked before each run launches; overrun is bounded to the runs in flight."""
        with self._lock:
            if self.max_usd is not None and self.spent >= self.max_usd:
                if label:
                    self.refused.append(label)
                return False
            return True

    def add(self, usd: float | None, *, estimated: bool = False) -> None:
        with self._lock:
            if usd:
                self.spent += usd
            self.estimated = self.estimated or estimated

    def remaining(self) -> float | None:
        return None if self.max_usd is None else max(0.0, self.max_usd - self.spent)
