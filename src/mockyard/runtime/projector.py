"""Write-behind projection of the event stream into a ``state/`` directory.

The output is a pure function of the events: the same events give the same tree byte for byte,
whatever the batching, debounce timing or transport (direct, or synced over the admin API).

Layout under the root::

    .mockyard-state         sentinel: this directory is a projection and may be rewritten
    .watermark              last fully projected seq, "<seq>\\n" (written atomically, last)
    events.jsonl            events of the current epoch, one JSON object per line
    <entity>.yaml           one file per entity, e.g. ghes/repos/acme/app/pulls/1.yaml
    bodies/<sha256>         large string values, stored once
    history/epoch-<n>/      previous epochs (same layout, without the dot files)
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import itertools
import json
import logging
import os
import shutil
import time
from collections.abc import AsyncIterable, Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import yaml

from mockyard.runtime.journal import Event, dumps

log = logging.getLogger(__name__)

SENTINEL = ".mockyard-state"
WATERMARK = ".watermark"
EVENTS = "events.jsonl"
BODIES = "bodies"
HISTORY = "history"
DEFAULT_BODY_THRESHOLD = 64 * 1024
DEFAULT_DEBOUNCE = 0.2
DEFAULT_HISTORY_KEEP = 5

# ----------------------------------------------------------------------------------------- yaml

_BaseDumper: type = getattr(yaml, "CSafeDumper", yaml.SafeDumper)
HAVE_LIBYAML = _BaseDumper is not yaml.SafeDumper


class _Dumper(_BaseDumper):  # type: ignore[misc, valid-type]
    pass


def _represent_str(dumper: yaml.SafeDumper, value: str) -> yaml.Node:
    style = "|" if "\n" in value else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_Dumper.add_representer(str, _represent_str)


def dump_yaml(data: Any) -> str:
    """Block style, insertion key order (no sorting), literal blocks for multi-line strings.

    PyYAML falls back to a quoted scalar when a string cannot be a literal block (e.g. trailing
    spaces on a line). Long lines are not folded.
    """
    return yaml.dump(
        data,
        Dumper=_Dumper,
        sort_keys=False,
        default_flow_style=False,
        allow_unicode=True,
        width=1_000_000,
    )


# ---------------------------------------------------------------------------------------- files

_tmp_counter = itertools.count()


def atomic_write(path: Path, content: bytes, *, fsync: bool = False) -> None:
    """Write via a dot-prefixed temp file in the same directory, then ``os.replace``."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{next(_tmp_counter)}.tmp")
    with open(tmp, "wb") as fh:
        fh.write(content)
        if fsync:
            fh.flush()
            os.fsync(fh.fileno())
    os.replace(tmp, path)


def read_watermark(root: str | os.PathLike[str]) -> int:
    """The last fully projected seq of a state directory (0 if none)."""
    try:
        return int((Path(root) / WATERMARK).read_text().strip() or 0)
    except FileNotFoundError:
        return 0


class ProjectionError(RuntimeError):
    pass


class TreeWriter:
    """Synchronous, deterministic file writer. Not thread-safe: use from one thread at a time."""

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        body_threshold: int = DEFAULT_BODY_THRESHOLD,
        history_keep: int = DEFAULT_HISTORY_KEEP,
        fsync: bool = False,
    ) -> None:
        self.root = Path(root)
        self.body_threshold = body_threshold
        self.history_keep = history_keep
        self.fsync = fsync
        self._prepare_root()
        self.watermark = read_watermark(self.root)
        self.tree_epoch = self._recover()

    # -- setup / recovery

    def _prepare_root(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        sentinel = self.root / SENTINEL
        if not sentinel.exists():
            if any(self.root.iterdir()):
                raise ProjectionError(
                    f"{self.root} is not empty and has no {SENTINEL}; refusing to project into it"
                )
            atomic_write(sentinel, b"mockyard state projection\n")

    def _recover(self) -> int | None:
        """Drop events.jsonl lines past the watermark; return the tree's epoch (None if empty)."""
        path = self.root / EVENTS
        if not path.exists():
            return None
        epoch: int | None = None
        keep = 0
        with open(path, "rb") as fh:
            for line in fh:
                if not line.endswith(b"\n"):
                    break
                try:
                    raw = json.loads(line)
                except ValueError:
                    break
                if raw["seq"] > self.watermark:
                    break
                epoch = raw["epoch"]
                keep += len(line)
        if keep != path.stat().st_size:
            with open(path, "r+b") as fh:
                fh.truncate(keep)
        return epoch

    def reset(self) -> None:
        """Remove the whole projection (including history) and start from seq 0."""
        for child in self.root.iterdir():
            if child.name == SENTINEL:
                continue
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()
        self.watermark = 0
        self.tree_epoch = None

    # -- apply

    def apply(self, events: Iterable[Event]) -> int:
        """Project a batch (seq order). Returns the new watermark. Idempotent for replays, and
        safe to retry after a failure: each epoch segment advances the watermark once it is
        fully written, and a segment that fails leaves ``events.jsonl`` as it was."""
        segment: list[Event] = []
        last = self.watermark
        for event in events:
            if event.seq <= last:
                continue
            last = event.seq
            if self.tree_epoch is not None and event.epoch > self.tree_epoch:
                self._write_segment(segment)
                segment = []
                self._rotate()
            if self.tree_epoch is None or event.epoch > self.tree_epoch:
                self.tree_epoch = event.epoch
            segment.append(event)
        self._write_segment(segment)
        return self.watermark

    def _write_segment(self, events: list[Event]) -> None:
        """Append the lines and write the entity files of one epoch's events, then advance
        the watermark. On failure (the watermark write included) ``events.jsonl`` is cut back
        to its size before the append, so a retry does not duplicate lines."""
        if not events:
            return
        path = self.root / EVENTS
        try:
            size: int | None = path.stat().st_size
        except FileNotFoundError:
            size = None
        last = events[-1].seq
        try:
            self._write_events(events)
            atomic_write(self.root / WATERMARK, f"{last}\n".encode(), fsync=self.fsync)
        except BaseException:
            with contextlib.suppress(OSError):
                if size is None:
                    path.unlink(missing_ok=True)
                else:
                    with open(path, "r+b") as fh:
                        fh.truncate(size)
            raise
        self.watermark = last

    def _write_events(self, events: list[Event]) -> None:
        lines: list[str] = []
        latest: dict[str, Event] = {}
        offloaded: dict[int, tuple[Any, Any]] = {}
        for event in events:
            data = self._offload(event.data)
            state = None if event.state is None else self._offload(event.state)
            offloaded[event.seq] = (data, state)
            record = event.to_dict()
            record["data"] = data
            if "state" in record:
                record["state"] = state
            lines.append(dumps(record) + "\n")
            if event.entity is not None:
                latest[event.entity] = event
        with open(self.root / EVENTS, "ab") as fh:
            fh.write("".join(lines).encode())
            if self.fsync:
                fh.flush()
                os.fsync(fh.fileno())
        for path, event in latest.items():
            target = self.root / f"{path}.yaml"
            if event.deleted:
                self._delete(target)
                continue
            doc = dict(offloaded[event.seq][1])
            doc["meta"] = {"seq": event.seq, "epoch": event.epoch, "updated": event.ts}
            target.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(target, dump_yaml(doc).encode(), fsync=self.fsync)

    def _delete(self, target: Path) -> None:
        with contextlib.suppress(FileNotFoundError):
            target.unlink()
        parent = target.parent
        while parent != self.root:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent

    def _offload(self, value: Any) -> Any:
        if isinstance(value, str):
            if len(value) <= self.body_threshold // 4:  # cheap pre-check before encoding
                return value
            raw = value.encode()
            if len(raw) <= self.body_threshold:
                return value
            digest = hashlib.sha256(raw).hexdigest()
            body = self.root / BODIES / digest
            if not body.exists():
                body.parent.mkdir(exist_ok=True)
                atomic_write(body, raw, fsync=self.fsync)
            return {"body_ref": f"{BODIES}/{digest}", "bytes": len(raw)}
        if isinstance(value, dict):
            return {k: self._offload(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._offload(v) for v in value]
        return value

    def _rotate(self) -> None:
        assert self.tree_epoch is not None
        history = self.root / HISTORY
        dest = history / f"epoch-{self.tree_epoch}"
        if self.history_keep > 0:
            # An existing destination is a rotation that was interrupted: resume into it (what
            # it already moved stays). A name in both places can only be stale history of the
            # same epoch number; the current tree's copy replaces it.
            dest.mkdir(parents=True, exist_ok=True)
        for child in sorted(self.root.iterdir()):
            if child.name in (HISTORY, SENTINEL, WATERMARK) or child.name.startswith("."):
                continue
            if self.history_keep > 0:
                target = dest / child.name
                if target.is_dir() and not target.is_symlink() and child.is_dir():
                    shutil.rmtree(target)
                os.replace(child, target)
            elif child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()
        if history.exists():
            epochs = sorted(
                (p for p in history.iterdir() if p.name.startswith("epoch-")),
                key=lambda p: int(p.name.removeprefix("epoch-")),
            )
            for old in epochs[: max(len(epochs) - self.history_keep, 0)]:
                shutil.rmtree(old)


def project(root: str | os.PathLike[str], events: Iterable[Event], **options: Any) -> int:
    """Synchronously project ``events`` into ``root``; returns the watermark."""
    return TreeWriter(root, **options).apply(events)


# ------------------------------------------------------------------------------------ projector


class Projector:
    """Async write-behind wrapper around :class:`TreeWriter`.

    Feed it with :meth:`run` (an async iterable of Events in seq order: ``journal.follow()`` in
    ``control``, or the remote follower in :mod:`mockyard.runtime.sync`). Events are buffered and
    flushed at most ``debounce`` seconds after the first unflushed one arrives; repeated updates
    of an entity within a flush are coalesced into one file write. All file I/O runs on a
    dedicated worker thread, so the event loop is never blocked by disk.
    """

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        debounce: float = DEFAULT_DEBOUNCE,
        body_threshold: int = DEFAULT_BODY_THRESHOLD,
        history_keep: int = DEFAULT_HISTORY_KEEP,
        fsync: bool = False,
    ) -> None:
        self.root = Path(root)
        self.debounce = debounce
        self._writer = TreeWriter(
            root, body_threshold=body_threshold, history_keep=history_keep, fsync=fsync
        )
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="projector")
        self._pending: list[Event] = []
        self._accepted = self._writer.watermark
        self._watermark = self._writer.watermark
        self._flush_lock: asyncio.Lock | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._flush_task: asyncio.Task[None] | None = None
        self._waiters: list[tuple[int, asyncio.Future[None]]] = []
        self.flushes = 0
        self.errors = 0
        self.last_error: str | None = None
        self.last_flush_seconds = 0.0

    @property
    def watermark(self) -> int:
        """Last seq whose effects are fully on disk (also in ``<root>/.watermark``)."""
        return self._watermark

    @property
    def accepted(self) -> int:
        """Last seq handed to the projector (projected or pending)."""
        return self._accepted

    def stats(self) -> dict[str, Any]:
        return {
            "watermark": self._watermark,
            "accepted": self._accepted,
            "pending": len(self._pending),
            "flushes": self.flushes,
            "errors": self.errors,
            "last_error": self.last_error,
            "last_flush_seconds": round(self.last_flush_seconds, 4),
        }

    async def reset(self) -> None:
        """Wipe the projection (e.g. the journal behind it was replaced) and restart at seq 0."""
        await self.flush()
        await self._in_worker(self._writer.reset)
        self._accepted = self._watermark = 0

    async def run(self, events: AsyncIterable[Event]) -> None:
        """Consume ``events`` until exhausted (then flush) or cancelled (pending stays buffered)."""
        async for event in events:
            self.submit(event)
        await self.flush()

    def submit(self, event: Event) -> None:
        """Buffer one event (must be called on the projector's event loop)."""
        if event.seq <= self._accepted:
            return
        self._pending.append(event)
        self._accepted = event.seq
        if self._timer is None and self._flush_task is None:
            loop = asyncio.get_running_loop()
            self._timer = loop.call_later(self.debounce, self._start_flush)

    def _start_flush(self) -> None:
        self._timer = None
        self._flush_task = asyncio.get_running_loop().create_task(self._flush_loop())

    async def _flush_loop(self) -> None:
        try:
            await self._flush_once()
        finally:
            self._flush_task = None
            if self._pending and self._timer is None:
                loop = asyncio.get_running_loop()
                delay = self.debounce if self.errors == 0 else max(self.debounce, 1.0)
                self._timer = loop.call_later(delay, self._start_flush)

    async def _flush_once(self) -> None:
        if self._flush_lock is None:
            self._flush_lock = asyncio.Lock()
        async with self._flush_lock:
            if not self._pending:
                return
            batch, self._pending = self._pending, []
            started = time.perf_counter()
            try:
                watermark = await self._in_worker(self._writer.apply, batch)
            except Exception as exc:  # disk full, permissions: keep the batch and retry later
                self.errors += 1
                self.last_error = f"{type(exc).__name__}: {exc}"
                log.exception("projection failed; will retry")
                self._pending = batch + self._pending
                return
            self.last_flush_seconds = time.perf_counter() - started
            self.flushes += 1
            self.last_error = None
            self._watermark = watermark
            self._wake()

    async def flush(self) -> None:
        """Project everything accepted so far, now."""
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        while self._pending or self._flush_task is not None:
            if self._flush_task is not None:
                with contextlib.suppress(Exception):
                    await asyncio.shield(self._flush_task)
                continue
            before = self.errors
            await self._flush_once()
            if self.errors != before:
                raise ProjectionError(self.last_error or "projection failed")

    async def wait_projected(self, seq: int, timeout: float) -> bool:
        """Wait until the watermark reaches ``seq``; False on timeout."""
        if self._watermark >= seq:
            return True
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._waiters.append((seq, fut))
        try:
            await asyncio.wait_for(fut, timeout)
            return True
        except TimeoutError:
            return self._watermark >= seq
        finally:
            self._waiters = [w for w in self._waiters if w[1] is not fut]

    def _wake(self) -> None:
        for seq, fut in self._waiters:
            if seq <= self._watermark and not fut.done():
                fut.set_result(None)

    async def _in_worker(self, fn: Any, *args: Any) -> Any:
        return await asyncio.get_running_loop().run_in_executor(self._executor, fn, *args)

    async def aclose(self) -> None:
        """Flush and stop the worker thread."""
        try:
            await self.flush()
        finally:
            self._executor.shutdown(wait=True)
