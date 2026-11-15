"""Where a test session's time goes (``yard.timings``; docs/performance.md, docs/testing.md).

One :class:`SessionTimings` per session: a :class:`~mockyard.core.timing.Recorder` whose spans
are the backend's start (attach or bring-up, with the environment's own ``up`` tree nested
inside, the port-forwards and health waits), and per test the fixture's setup (the reset, with
control's per-phase numbers and the application's reset and quiet period as children), the
test body and the teardown. Time spent inside ``wait_*`` helpers during test bodies is counted
by :data:`mockyard.core.timing.WAITS` and attributed to each test.
"""

from __future__ import annotations

import statistics
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from mockyard.core import timing

CONTROL_PHASES = ("reset", "quiesce", "epoch", "baseline", "settle", "projected")
"""Control's reset reports cumulative milliseconds at these marks (serve/control.py)."""


@dataclass
class TestTimings:
    test: str
    setup: float = 0.0
    """The fixture's setup: test id + reset (seconds)."""
    body: float = 0.0
    teardown: float = 0.0
    waits: float = 0.0
    """Seconds inside ``wait_*`` helpers during the body."""
    wait_calls: int = 0
    waits_by_helper: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"test": self.test, "setup": round(self.setup, 3), "body": round(self.body, 3),
                "teardown": round(self.teardown, 3), "waits": round(self.waits, 3),
                "wait_calls": self.wait_calls,
                "waits_by_helper": {k: round(v, 3) for k, v in self.waits_by_helper.items()}}


class SessionTimings:
    """Timings of one test session (thread-safe through the recorder)."""

    def __init__(self, backend: str = "") -> None:
        self.backend = backend
        self.recorder = timing.Recorder()
        self.root = self.recorder.open("session", detail={"backend": backend})
        self.created = time.monotonic()
        self.start_span: timing.Span | None = None
        self.first_body_at: float | None = None
        self.resets: list[dict[str, Any]] = []
        self.tests: dict[str, TestTimings] = {}
        self._test_spans: dict[str, timing.Span] = {}
        self._wait_mark: tuple[float, int, dict[str, float]] | None = None

    # -- recording ---------------------------------------------------------------------------
    @contextmanager
    def phase(self, name: str, *, parent: timing.Span | None = None,
              **detail: Any) -> Iterator[timing.Span]:
        """A span (active for module-level `timing.span` calls inside it) under `parent`
        (default: the session root)."""
        p = parent or self.root
        s = self.recorder.open(name, parent=p.id, detail=detail)
        rtok = timing._RECORDER.set(self.recorder)
        ctok = timing._CURRENT.set(s.id)
        try:
            yield s
        except BaseException as e:
            self.recorder.close(s, e)
            raise
        else:
            self.recorder.close(s)
        finally:
            timing._CURRENT.reset(ctok)
            timing._RECORDER.reset(rtok)

    @contextmanager
    def session_start(self, **detail: Any) -> Iterator[timing.Span]:
        with self.phase("session start", **detail) as s:
            self.start_span = s
            yield s

    def _test(self, test: str) -> tuple[TestTimings, timing.Span]:
        if test not in self.tests:
            self.tests[test] = TestTimings(test)
            self._test_spans[test] = self.recorder.open("test", parent=self.root.id,
                                                        detail={"test": test})
        return self.tests[test], self._test_spans[test]

    @contextmanager
    def test_phase(self, test: str, phase: str) -> Iterator[timing.Span]:
        """`setup`, `body` or `teardown` of one test; the body arms the wait clock."""
        tt, ts = self._test(test)
        if phase == "body":
            if self.first_body_at is None:
                self.first_body_at = time.monotonic()
            self._wait_mark = timing.WAITS.snapshot()
            timing.WAITS.armed = True
        span: timing.Span | None = None
        try:
            with self.phase(phase, parent=ts) as span:
                yield span
        finally:
            if span is not None:
                setattr(tt, phase, getattr(tt, phase) + span.seconds)
            if phase == "body":
                timing.WAITS.armed = False
                total, calls, by = timing.WAITS.snapshot()
                t0, c0, b0 = self._wait_mark or (0.0, 0, {})
                tt.waits += total - t0
                tt.wait_calls += calls - c0
                for k, v in by.items():
                    d = v - b0.get(k, 0.0)
                    if d > 0:
                        tt.waits_by_helper[k] = tt.waits_by_helper.get(k, 0.0) + d
            if phase == "teardown":
                self.recorder.close(ts)

    def record_reset(self, span: timing.Span, control: timing.Span | None,
                     result: dict[str, Any], *, test: str | None) -> None:
        """Turn control's cumulative `timings_ms` into child spans of `control` and remember
        the reset's numbers."""
        phases: dict[str, float] = {}
        ms = result.get("timings_ms") or {}
        if control is not None and ms:
            prev = 0.0
            for name in CONTROL_PHASES:
                if name not in ms:
                    continue
                cur = float(ms[name])
                phases[name] = round((cur - prev) / 1000, 4)
                self.recorder.add(name, max(cur - prev, 0.0) / 1000, parent=control,
                                  start=control.start + prev / 1000)
                prev = cur
        entry = {"test": test, "seconds": round(span.seconds, 4), "control_phases": phases}
        for child in self.recorder.children(span):
            entry[child.name.replace(" ", "_")] = round(
                entry.get(child.name.replace(" ", "_"), 0.0) + child.seconds, 4)
        self.resets.append(entry)

    def close(self) -> None:
        for s in self._test_spans.values():
            if s.end is None:
                self.recorder.close(s)
        if self.root.end is None:
            self.recorder.close(self.root)

    # -- reading -----------------------------------------------------------------------------
    @property
    def session_setup(self) -> float:
        """Seconds the backend took to start (attach or bring-up, forwards, health)."""
        return self.start_span.seconds if self.start_span is not None else 0.0

    @property
    def to_first_body(self) -> float | None:
        """Seconds from the session's timing start to the first test body."""
        return None if self.first_body_at is None else self.first_body_at - self.created

    def reset_stats(self) -> dict[str, float]:
        secs = [r["seconds"] for r in self.resets]
        if not secs:
            return {"count": 0}
        return {"count": len(secs), "mean": round(statistics.fmean(secs), 3),
                "median": round(statistics.median(secs), 3), "min": round(min(secs), 3),
                "max": round(max(secs), 3), "total": round(sum(secs), 3)}

    @property
    def waits(self) -> float:
        return sum(t.waits for t in self.tests.values())

    def to_dict(self) -> dict[str, Any]:
        return {"backend": self.backend, "session_setup": round(self.session_setup, 3),
                "to_first_body": None if self.to_first_body is None
                else round(self.to_first_body, 3),
                "resets": self.resets, "reset_stats": self.reset_stats(),
                "waits": round(self.waits, 3),
                "tests": [t.to_dict() for t in self.tests.values()],
                "tree": self.recorder.to_dict(self.root)}

    def summary_lines(self) -> list[str]:
        st = self.reset_stats()
        lines = [f"session setup {self.session_setup:.1f}s ({self.backend} backend)"
                 + (f", first test body after {self.to_first_body:.1f}s"
                    if self.to_first_body is not None else "")]
        if self.start_span is not None:
            top = sorted(self.recorder.children(self.start_span), key=lambda s: -s.seconds)[:4]
            if top:
                lines.append("  " + ", ".join(f"{s.label} {s.seconds:.1f}s" for s in top))
        if st["count"]:
            lines.append(f"resets: {st['count']}, mean {st['mean']:.2f}s, max {st['max']:.2f}s, "
                         f"total {st['total']:.1f}s")
        bodies = sum(t.body for t in self.tests.values())
        overhead = sum(t.setup + t.teardown for t in self.tests.values())
        if self.tests:
            lines.append(f"tests: {len(self.tests)}, bodies {bodies:.1f}s (waiting in wait_* "
                         f"helpers {self.waits:.1f}s), fixture overhead {overhead:.1f}s")
        return lines

    def tree(self) -> str:
        return timing.tree(self.recorder, self.root)


__all__ = ["CONTROL_PHASES", "SessionTimings", "TestTimings"]
