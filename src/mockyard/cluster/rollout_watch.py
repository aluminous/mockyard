"""Kubernetes watches through `kubectl get -w`, for the Rollouts recorder, `wait_for` and the
time scale (docs/testing.md, "Rollouts in tests").

A watch, not polling: the API server sends every write of a watched object, so a status that
lasts 50 ms is seen. `kubectl get <resource> -w --output-watch-events -o json` prints one JSON
document per event (`{"type": "ADDED"|"MODIFIED"|"DELETED", "object": {...}}`), starting with
an ADDED event per existing object. When kubectl exits (the server closes long watches, the API
server restarts), the watch is restarted after a second: the relist repeats the current objects
as ADDED events, so consumers keep state by object, not by event. A write that happens during
that second and is overwritten before the relist is not seen (the only gap).

An API server that stops answering (a paused node, `yard.cluster(k).unreachable()`) ends the
watch after about 45 s (kubectl's HTTP/2 health check): kubectl prints an `ERROR` event, whose
object is a `Status`, not a watched object, and exits. `ERROR` events are kept in
`Feed.errors`, never queued. Restarts fail fast (TLS handshake timeout) until the server is
back; then the relist brings every object, also those created or changed during the outage.
"""

from __future__ import annotations

import json
import queue
import subprocess
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Any

from mockyard.cluster.kubectl import Kubectl

RESTART_DELAY = 1.0


@dataclass(frozen=True)
class WatchSpec:
    """One watch: `resource` in `namespace` (None: all namespaces) of one cluster."""

    key: str
    """The caller's name for the cluster (a topology key)."""
    kubectl: Kubectl
    resource: str
    namespace: str | None = None
    field_selector: str | None = None

    def argv(self) -> list[str]:
        ns = ["-n", self.namespace] if self.namespace else ["-A"]
        fs = ["--field-selector", self.field_selector] if self.field_selector else []
        return [*self.kubectl.base_args(), "get", self.resource, *ns, *fs, "-w",
                "--output-watch-events", "-o", "json"]


@dataclass(frozen=True)
class WatchEvent:
    spec: WatchSpec
    type: str
    object: dict[str, Any]
    received: float
    """`time.time()` when the event was read."""


Opener = Callable[[WatchSpec], Iterable[Any]]
"""Opens one watch and yields its decoded JSON documents until it ends (tests replace it)."""


def iter_json_documents(lines: Iterable[str]) -> Iterator[Any]:
    """Decode a stream of concatenated (pretty-printed) JSON documents, line by line."""
    decoder = json.JSONDecoder()
    buf = ""
    for line in lines:
        buf += line
        # A document can only end on a line ending in "}" (kubectl pretty-prints; an
        # incomplete document never decodes, so trying at nested closings is only work).
        if not line.rstrip().endswith("}"):
            continue
        while True:
            stripped = buf.lstrip()
            if not stripped:
                buf = ""
                break
            try:
                doc, end = decoder.raw_decode(stripped)
            except json.JSONDecodeError:
                buf = stripped
                break
            yield doc
            buf = stripped[end:]


def kubectl_opener(spec: WatchSpec, procs: list[subprocess.Popen[str]] | None = None
                   ) -> Iterator[Any]:
    """The real opener: a `kubectl get -w` process (registered in `procs` so it can be
    killed)."""
    proc = subprocess.Popen(spec.argv(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            stdin=subprocess.DEVNULL, text=True, bufsize=1)
    if procs is not None:
        procs.append(proc)
    try:
        assert proc.stdout is not None
        yield from iter_json_documents(proc.stdout)
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        if procs is not None and proc in procs:
            procs.remove(proc)


class Feed:
    """Several watches (one thread each) feeding one queue of `WatchEvent`s."""

    def __init__(self, specs: Iterable[WatchSpec] = (), *, opener: Opener | None = None,
                 restart_delay: float = RESTART_DELAY) -> None:
        self.specs = list(specs)
        self._procs: list[subprocess.Popen[str]] = []
        self.opener: Opener = opener or (lambda s: kubectl_opener(s, self._procs))
        self.restart_delay = restart_delay
        self.queue: queue.Queue[WatchEvent] = queue.Queue()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self.restarts = 0
        self.errors: list[str] = []
        """The messages of the `ERROR` events that ended watches (the last 20)."""

    def start(self) -> Feed:
        for spec in self.specs:
            t = threading.Thread(target=self._run, args=(spec,), daemon=True,
                                 name=f"watch {spec.key} {spec.resource}")
            t.start()
            self._threads.append(t)
        return self

    def _run(self, spec: WatchSpec) -> None:
        while not self._stop.is_set():
            try:
                for doc in self.opener(spec):
                    if self._stop.is_set():
                        return
                    if not isinstance(doc, dict) or not isinstance(doc.get("object"), dict):
                        continue
                    if doc.get("type") == "ERROR":  # a Status, not an object; kubectl exits
                        msg = f"{spec.key} {spec.resource}: {doc['object'].get('message')}"
                        self.errors = [*self.errors[-19:], msg]
                        continue
                    self.queue.put(WatchEvent(spec, str(doc.get("type", "")), doc["object"],
                                              time.time()))
            except Exception:  # a failed start (kubectl missing, cluster down): retry
                pass
            if self._stop.wait(self.restart_delay):
                return
            self.restarts += 1

    def get(self, timeout: float | None) -> WatchEvent | None:
        try:
            return self.queue.get(timeout=None if timeout is None else max(0.0, timeout))
        except queue.Empty:
            return None

    def stop(self) -> None:
        self._stop.set()
        for p in list(self._procs):
            if p.poll() is None:
                p.kill()
        deadline = time.monotonic() + 1.0  # the threads are daemons: do not wait long
        for t in self._threads:
            t.join(timeout=max(0.0, deadline - time.monotonic()))

    def __enter__(self) -> Feed:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()
