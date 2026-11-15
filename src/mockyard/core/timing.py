"""Where the time goes: a small, thread-safe span recorder (docs/performance.md).

A `Recorder` collects `Span`s: a name, an optional cluster key, free-form detail (an image
reference, a Helm release, bytes, "cache": "hit"), monotonic start and end times and a parent.
Code anywhere marks a phase with the module-level `span()`:

    with timing.span("helm install", cluster=h.key, release=name) as s:
        ...
        s.detail["revision"] = 2

`span()` records into the recorder that is *active* in the current context (a
`contextvars.ContextVar`), nested under the span that is open there; with no active recorder it
is a no-op (one ContextVar lookup), so library code can be instrumented unconditionally and
behaviour never changes. Worker threads inherit nothing by default: run their work through
`timing.wrap(fn)` (or `contextvars.copy_context().run`) and their spans nest under the span that
was open when the work was submitted. A span whose children run concurrently is marked
`parallel=True`; summaries then show its wall time and the summed time of its children.

`recording(name)` opens a span in the active recorder or, when none is active, starts a new
recorder with that span as its root. `Environment.up/wire/down` use it, so a test session that
records into its own recorder gets the environment's tree nested inside its own.
"""

from __future__ import annotations

import contextvars
import itertools
import json
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ParamSpec, TypeVar

P = ParamSpec("P")
T = TypeVar("T")

SCHEMA = 1


@dataclass
class Span:
    id: int
    name: str
    parent: int | None
    start: float
    end: float | None = None
    cluster: str | None = None
    parallel: bool = False
    detail: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    thread: str = ""

    @property
    def seconds(self) -> float:
        """Wall time; a span still open counts up to now."""
        return (self.end if self.end is not None else time.monotonic()) - self.start

    @property
    def label(self) -> str:
        return f"{self.name} [{self.cluster}]" if self.cluster else self.name


class _NullSpan:
    """What `span()` yields with no active recorder: accepts detail, records nothing."""

    __slots__ = ("detail",)

    def __init__(self) -> None:
        self.detail: dict[str, Any] = {}


_RECORDER: contextvars.ContextVar[Recorder | None] = contextvars.ContextVar(
    "mockyard_timing_recorder", default=None)
_CURRENT: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "mockyard_timing_span", default=None)


class Recorder:
    """Thread-safe store of spans. Spans are appended under a lock; reading is a snapshot."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self._spans: dict[int, Span] = {}
        self.started_at = datetime.now(UTC)
        self.origin = clock()

    # -- recording ---------------------------------------------------------------------------
    def open(self, name: str, *, cluster: str | None = None, parallel: bool = False,
             parent: int | None = None, detail: dict[str, Any] | None = None) -> Span:
        with self._lock:
            s = Span(next(self._ids), name, parent, self.clock(), cluster=cluster,
                     parallel=parallel, detail=dict(detail or {}),
                     thread=threading.current_thread().name)
            self._spans[s.id] = s
        return s

    def close(self, s: Span, error: BaseException | None = None) -> None:
        with self._lock:
            s.end = self.clock()
            if error is not None:
                s.error = f"{type(error).__name__}: {str(error).splitlines()[0][:200]}" \
                    if str(error) else type(error).__name__

    def add(self, name: str, seconds: float, *, parent: Span | int | None = None,
            start: float | None = None, cluster: str | None = None,
            **detail: Any) -> Span:
        """Record a span measured elsewhere (e.g. the phases control's reset reports)."""
        pid = parent.id if isinstance(parent, Span) else parent
        t0 = self.clock() - seconds if start is None else start
        with self._lock:
            s = Span(next(self._ids), name, pid, t0, t0 + seconds, cluster=cluster,
                     detail=dict(detail), thread=threading.current_thread().name)
            self._spans[s.id] = s
        return s

    @contextmanager
    def span(self, name: str, *, cluster: str | None = None, parallel: bool = False,
             **detail: Any) -> Iterator[Span]:
        """A span under the current one (in this recorder), current while the block runs."""
        parent = _CURRENT.get() if _RECORDER.get() is self else None
        s = self.open(name, cluster=cluster, parallel=parallel, parent=parent, detail=detail)
        rtok = _RECORDER.set(self)
        ctok = _CURRENT.set(s.id)
        try:
            yield s
        except BaseException as e:
            self.close(s, e)
            raise
        else:
            self.close(s)
        finally:
            _CURRENT.reset(ctok)
            _RECORDER.reset(rtok)

    @contextmanager
    def activate(self) -> Iterator[Recorder]:
        """Make this the active recorder (spans open at top level) for the block."""
        rtok = _RECORDER.set(self)
        ctok = _CURRENT.set(None)
        try:
            yield self
        finally:
            _CURRENT.reset(ctok)
            _RECORDER.reset(rtok)

    # -- reading -----------------------------------------------------------------------------
    @property
    def spans(self) -> list[Span]:
        with self._lock:
            return sorted(self._spans.values(), key=lambda s: (s.start, s.id))

    def get(self, span_id: int) -> Span:
        with self._lock:
            return self._spans[span_id]

    def children(self, parent: Span | int | None) -> list[Span]:
        pid = parent.id if isinstance(parent, Span) else parent
        return [s for s in self.spans if s.parent == pid]

    def roots(self) -> list[Span]:
        ids = {s.id for s in self.spans}
        return [s for s in self.spans if s.parent is None or s.parent not in ids]

    def find(self, name: str, *, cluster: str | None = None) -> list[Span]:
        return [s for s in self.spans if s.name == name and (cluster is None or
                                                              s.cluster == cluster)]

    def total(self, root: Span | None = None) -> float:
        if root is not None:
            return root.seconds
        roots = self.roots()
        if not roots:
            return 0.0
        return max(s.start + s.seconds for s in roots) - min(s.start for s in roots)

    # -- output ------------------------------------------------------------------------------
    def to_dict(self, root: Span | None = None, **meta: Any) -> dict[str, Any]:
        """JSON-ready tree (times in seconds, `start` relative to the root's start)."""
        spans = self.spans
        by_parent: dict[int | None, list[Span]] = {}
        ids = {s.id for s in spans}
        for s in spans:
            key = s.parent if s.parent in ids else None
            by_parent.setdefault(key, []).append(s)
        tops = [root] if root is not None else by_parent.get(None, [])
        base = min((s.start for s in tops), default=self.origin)

        def node(s: Span) -> dict[str, Any]:
            kids = by_parent.get(s.id, [])
            d: dict[str, Any] = {"name": s.name, "seconds": round(s.seconds, 3),
                                 "start": round(s.start - base, 3)}
            if s.cluster:
                d["cluster"] = s.cluster
            if s.parallel:
                d["parallel"] = True
                d["summed_seconds"] = round(sum(k.seconds for k in kids), 3)
            if s.detail:
                d["detail"] = _jsonable(s.detail)
            if s.error:
                d["error"] = s.error
            if s.end is None:
                d["open"] = True
            if kids:
                d["children"] = [node(k) for k in kids]
            return d

        total = tops[0].seconds if root is not None else self.total()
        return {"schema": SCHEMA, **meta,
                "started_at": self.started_at.isoformat(timespec="seconds"),
                "total_seconds": round(total, 3), "spans": [node(s) for s in tops]}


def _jsonable(value: Any) -> Any:
    try:
        json.dumps(value)
        return value
    except (TypeError, ValueError):
        if isinstance(value, dict):
            return {str(k): _jsonable(v) for k, v in value.items()}
        if isinstance(value, list | tuple | set):
            return [_jsonable(v) for v in value]
        return str(value)


# -- module-level API (what instrumented code calls) ---------------------------------------------
def active() -> Recorder | None:
    return _RECORDER.get()


@contextmanager
def span(name: str, *, cluster: str | None = None, parallel: bool = False,
         **detail: Any) -> Iterator[Span | _NullSpan]:
    """A span in the active recorder, nested under the current span; a no-op without one."""
    rec = _RECORDER.get()
    if rec is None:
        yield _NullSpan()
        return
    with rec.span(name, cluster=cluster, parallel=parallel, **detail) as s:
        yield s


def annotate(**detail: Any) -> None:
    """Add detail to the current span (no-op without one)."""
    rec, sid = _RECORDER.get(), _CURRENT.get()
    if rec is not None and sid is not None:
        with rec._lock:
            span_ = rec._spans.get(sid)
            if span_ is not None:
                span_.detail.update(detail)


@contextmanager
def recording(name: str, **detail: Any) -> Iterator[tuple[Recorder, Span]]:
    """A span in the active recorder, or the root span of a new recorder when none is active."""
    rec = _RECORDER.get()
    if rec is None:
        rec = Recorder()
        with rec.activate(), rec.span(name, **detail) as s:
            yield rec, s
        return
    with rec.span(name, **detail) as s:
        yield rec, s


def wrap(fn: Callable[P, T]) -> Callable[P, T]:
    """`fn` bound to a copy of the current context: run in another thread, its spans nest
    under the span open here. Cheap enough to use unconditionally."""
    ctx = contextvars.copy_context()

    def run(*args: P.args, **kwargs: P.kwargs) -> T:
        return ctx.copy().run(fn, *args, **kwargs)

    return run


# -- summaries ----------------------------------------------------------------------------------
def fmt_seconds(seconds: float) -> str:
    return f"{seconds:.1f}s" if seconds < 600 else f"{seconds / 60:.1f}min"


def _detail_text(s: Span) -> str:
    parts = []
    for k, v in s.detail.items():
        if k == "bytes" and isinstance(v, int | float):
            parts.append(f"{v / 1e6:.0f} MB" if v >= 1e6 else f"{v / 1e3:.0f} kB")
        elif isinstance(v, bool):
            if v:
                parts.append(k)
        elif v not in (None, "", [], {}):
            parts.append(f"{k}={v}" if k not in ("cache", "image", "release", "ref") else str(v))
    return ", ".join(parts)


def summary_rows(rec: Recorder, root: Span, *, top: int = 6) -> list[tuple[str, float, float, str]]:
    """The top phases under `root`: (label, wall seconds, share of total, note). Parallel
    phases note their summed child time; the rest of the root's time is one `other` row."""
    total = root.seconds or 1e-9
    kids = sorted(rec.children(root), key=lambda s: s.seconds, reverse=True)
    rows: list[tuple[str, float, float, str]] = []
    for s in kids[:top]:
        note = ""
        if s.parallel:
            grand = rec.children(s)
            summed = sum(g.seconds for g in grand)
            note = f"parallel x{len(grand)}, {fmt_seconds(summed)} summed"
            slowest = max(grand, key=lambda g: g.seconds, default=None)
            if slowest is not None and slowest.cluster:
                note += f", slowest {slowest.cluster}"
        rows.append((s.label, s.seconds, s.seconds / total, note))
    rest = total - sum(s.seconds for s in kids[:top])
    if rest > 0.05:
        rows.append(("other", rest, rest / total, f"{max(len(kids) - top, 0)} more phases"
                     if len(kids) > top else "outside any phase"))
    return rows


def summary(rec: Recorder, root: Span | None = None, *, top: int = 6) -> str:
    """A compact, readable breakdown (a few lines)."""
    if root is None:
        roots = rec.roots()
        if not roots:
            return "timings: nothing recorded"
        root = roots[0]
    lines = [f"timings: {root.label} {fmt_seconds(root.seconds)}"]
    rows = summary_rows(rec, root, top=top)
    width = max((len(r[0]) for r in rows), default=0)
    for label, secs, share, note in rows:
        lines.append(f"  {label.ljust(width)}  {fmt_seconds(secs):>7}  {share * 100:3.0f}%"
                     + (f"  ({note})" if note else ""))
    return "\n".join(lines)


def tree(rec: Recorder, root: Span | None = None, *, min_seconds: float = 0.0) -> str:
    """The full tree, one span per line, indented; `min_seconds` hides tiny leaves."""
    roots = [root] if root is not None else rec.roots()
    if not roots:
        return "timings: nothing recorded"
    total = roots[0].seconds or 1e-9
    base = roots[0].start
    lines: list[str] = []

    def walk(s: Span, depth: int) -> None:
        kids = rec.children(s)
        if depth and not kids and s.seconds < min_seconds:
            return
        note = []
        if s.parallel:
            note.append(f"parallel, {fmt_seconds(sum(k.seconds for k in kids))} summed")
        d = _detail_text(s)
        if d:
            note.append(d)
        if s.error:
            note.append(f"FAILED {s.error}")
        extra = f"  ({'; '.join(note)})" if note else ""
        lines.append(f"{'  ' * depth}{s.label}  {fmt_seconds(s.seconds)}  "
                     f"{s.seconds / total * 100:.0f}%  @{s.start - base:.1f}s{extra}")
        for k in kids:
            walk(k, depth + 1)

    for r in roots:
        walk(r, 0)
    return "\n".join(lines)


def tree_from_dict(data: dict[str, Any]) -> str:
    """`tree()` for a persisted JSON document (`mockyard status --timings`)."""
    lines: list[str] = []
    spans = data.get("spans") or []
    total = float(data.get("total_seconds") or 0) or 1e-9

    def walk(d: dict[str, Any], depth: int) -> None:
        label = d["name"] + (f" [{d['cluster']}]" if d.get("cluster") else "")
        note = []
        if d.get("parallel"):
            note.append(f"parallel, {fmt_seconds(float(d.get('summed_seconds', 0)))} summed")
        detail = d.get("detail") or {}
        if detail:
            note.append(", ".join(f"{k}={v}" for k, v in detail.items()))
        if d.get("error"):
            note.append(f"FAILED {d['error']}")
        extra = f"  ({'; '.join(note)})" if note else ""
        secs = float(d["seconds"])
        lines.append(f"{'  ' * depth}{label}  {fmt_seconds(secs)}  {secs / total * 100:.0f}%  "
                     f"@{float(d.get('start', 0)):.1f}s{extra}")
        for k in d.get("children") or []:
            walk(k, depth + 1)

    for s in spans:
        walk(s, 0)
    return "\n".join(lines) or "timings: nothing recorded"


# -- persistence --------------------------------------------------------------------------------
def persist(data: dict[str, Any], directory: Path, command: str) -> Path | None:
    """Write `<command>-<timestamp>.json` and copies `<command>-latest.json` and `latest.json`
    under `directory`; returns the timestamped path. Never raises (timings are best effort)."""
    try:
        directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        text = json.dumps(data, indent=2, default=str) + "\n"
        path = directory / f"{command}-{stamp}.json"
        path.write_text(text)
        for name in (f"{command}-latest.json", "latest.json"):
            tmp = directory / f".{name}.tmp"
            tmp.write_text(text)
            tmp.replace(directory / name)
        return path
    except OSError:
        return None


def load_latest(directory: Path, command: str) -> dict[str, Any] | None:
    path = directory / f"{command}-latest.json"
    try:
        return dict(json.loads(path.read_text()))
    except (OSError, ValueError):
        return None




@dataclass
class Run:
    """One timed command (`up`, `wire`, `down`, a test session): its recorder and root span."""

    command: str
    recorder: Recorder
    root: Span
    path: Path | None = None
    """Where it was persisted, if it was."""

    @property
    def seconds(self) -> float:
        return self.root.seconds

    def summary(self, *, top: int = 6) -> str:
        return summary(self.recorder, self.root, top=top)

    def tree(self, *, min_seconds: float = 0.0) -> str:
        return tree(self.recorder, self.root, min_seconds=min_seconds)

    def to_dict(self, **meta: Any) -> dict[str, Any]:
        return self.recorder.to_dict(self.root, command=self.command, **meta)



# -- time spent waiting in test helpers ----------------------------------------------------------
class WaitClock:
    """Accumulates the wall time spent inside `wait_*` helpers (outermost call only, so a
    helper built on another counts once). Counts only while `armed` (the pytest plugin arms
    it for test bodies), so waits inside the harness's own reset are not attributed to tests.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._local = threading.local()
        self.armed = False
        self.total = 0.0
        self.calls = 0
        self.by_name: dict[str, float] = {}

    def snapshot(self) -> tuple[float, int, dict[str, float]]:
        with self._lock:
            return self.total, self.calls, dict(self.by_name)

    @contextmanager
    def measure(self, name: str) -> Iterator[None]:
        depth = getattr(self._local, "depth", 0)
        self._local.depth = depth + 1
        t0 = time.monotonic()
        try:
            yield
        finally:
            self._local.depth = depth
            if depth == 0 and self.armed:
                dt = time.monotonic() - t0
                with self._lock:
                    self.total += dt
                    self.calls += 1
                    self.by_name[name] = self.by_name.get(name, 0.0) + dt


WAITS = WaitClock()


def timed_wait(fn: Callable[P, T]) -> Callable[P, T]:
    """Decorator for test-facing `wait_*` helpers: their time goes to `WAITS`."""
    import functools

    name = fn.__qualname__

    @functools.wraps(fn)
    def run(*args: P.args, **kwargs: P.kwargs) -> T:
        with WAITS.measure(name):
            return fn(*args, **kwargs)

    return run


__all__ = [
    "WAITS",
    "Recorder",
    "Run",
    "Span",
    "active",
    "annotate",
    "fmt_seconds",
    "load_latest",
    "persist",
    "recording",
    "span",
    "summary",
    "summary_rows",
    "tree",
    "timed_wait",
    "tree_from_dict",
    "wrap",
]
