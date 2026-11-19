"""Recording a Rollout's status timeline as a JSON fixture (docs/testing.md, "Recorder").

One file per Rollout, plain JSON, readable without Mockyard::

    {"format": "mockyard.rollout-timeline/1", "cluster": "main", "namespace": "demo",
     "name": "demo", "controller": "1.8.3", "time_scale": 1, "normalised": true,
     "volatile": [...], "entries": [{"seq": 0, "t": 0.0, "cause": "rollout ADDED",
     "generation": 1, "spec": {...}, "status": {...}, "analysis_runs": [...],
     "replica_sets": [...]}, ...], "time_scale_actions": [...]}

An entry is written for every distinct (normalised) combination of the Rollout's status,
generation and spec summary, its AnalysisRuns' phases and its ReplicaSets' counts, as seen by
three watches (nothing is polled). `load_timeline` reads one back.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mockyard.cluster.kubectl import Kubectl
from mockyard.cluster.rollout import HASH_LABEL, SCALE_DOWN_ANNOTATIONS
from mockyard.cluster.rollout_watch import Feed, Opener, WatchEvent, WatchSpec

FORMAT = "mockyard.rollout-timeline/1"
TIME_SCALE_ANNOTATION = "mockyard.io/time-scale"

VOLATILE_KEYS = ("lastUpdateTime", "lastTransitionTime", "startTime", "abortedAt",
                 "restartedAt", "startedAt", "finishedAt", "resumeAt")
"""Timestamp fields removed (at any depth of `status`) by normalisation: they differ on every
run, so a re-recorded fixture would differ everywhere. Ordering, names, hashes, counts,
messages and generations are kept: they are deterministic for the same manifests."""

ROLLOUT_RES = "rollouts.argoproj.io"
ANALYSIS_RES = "analysisruns.argoproj.io"
RS_RES = "replicasets.apps"


def _strip(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip(v) for k, v in value.items() if k not in VOLATILE_KEYS}
    if isinstance(value, list):
        return [_strip(v) for v in value]
    return value


def normalise_status(status: dict[str, Any]) -> dict[str, Any]:
    out = _strip(status)
    if isinstance(out.get("conditions"), list):
        out["conditions"] = sorted(out["conditions"], key=lambda c: str(c.get("type", "")))
    return out


def _owned_by(obj: dict[str, Any], kind: str, name: str) -> bool:
    return any(o.get("kind") == kind and o.get("name") == name
               for o in (obj.get("metadata") or {}).get("ownerReferences") or [])


def spec_summary(ro: dict[str, Any]) -> dict[str, Any]:
    spec = ro.get("spec") or {}
    containers = ((spec.get("template") or {}).get("spec") or {}).get("containers") or []
    strategy = spec.get("strategy") or {}
    out: dict[str, Any] = {
        "replicas": spec.get("replicas"),
        "paused": bool(spec.get("paused")),
        "images": [c.get("image") for c in containers],
        "strategy": next(iter(strategy), None),
    }
    steps = (strategy.get("canary") or {}).get("steps")
    if steps is not None:
        out["steps"] = len(steps)
    return out


def analysis_summary(run: dict[str, Any], *, normalised: bool) -> dict[str, Any]:
    status = run.get("status") or {}
    meta = run.get("metadata") or {}
    out: dict[str, Any] = {"name": meta.get("name"), "phase": status.get("phase", ""),
                           "message": status.get("message", "")}
    metrics = []
    for m in status.get("metricResults") or []:
        entry = {k: m.get(k) for k in ("name", "phase", "count", "successful", "failed",
                                        "inconclusive", "error", "consecutiveError")
                 if m.get(k) is not None}
        if not normalised:
            entry["measurements"] = m.get("measurements", [])
        metrics.append(entry)
    out["metrics"] = metrics
    if TIME_SCALE_ANNOTATION in (meta.get("annotations") or {}):
        out["time_scale"] = meta["annotations"][TIME_SCALE_ANNOTATION]
    return out


def replicaset_summary(rs: dict[str, Any]) -> dict[str, Any]:
    meta, spec, status = rs.get("metadata") or {}, rs.get("spec") or {}, rs.get("status") or {}
    ann = meta.get("annotations") or {}
    return {
        "name": meta.get("name"),
        "hash": (meta.get("labels") or {}).get(HASH_LABEL, ""),
        "revision": ann.get("rollout.argoproj.io/revision"),
        "replicas": int(spec.get("replicas") or 0),
        "ready": int(status.get("readyReplicas") or 0),
        "available": int(status.get("availableReplicas") or 0),
        "scale_down_pending": any(a in ann for a in SCALE_DOWN_ANNOTATIONS),
    }


@dataclass
class Timeline:
    cluster: str
    namespace: str
    name: str
    controller: str | None = None
    normalised: bool = True
    times: bool = True
    entries: list[dict[str, Any]] = field(default_factory=list)
    time_scale: float = 1.0
    time_scale_actions: list[dict[str, Any]] = field(default_factory=list)
    started: float = field(default_factory=time.time)
    # current objects
    rollout: dict[str, Any] | None = None
    runs: dict[str, dict[str, Any]] = field(default_factory=dict)
    sets: dict[str, dict[str, Any]] = field(default_factory=dict)
    _last: dict[str, Any] | None = None

    def snapshot(self) -> dict[str, Any] | None:
        if self.rollout is None:
            return None
        ro = self.rollout
        status = ro.get("status") or {}
        meta = ro.get("metadata") or {}
        ann = meta.get("annotations") or {}
        if TIME_SCALE_ANNOTATION in ann:
            try:
                self.time_scale = min(self.time_scale, float(ann[TIME_SCALE_ANNOTATION]))
            except ValueError:
                pass
        return {
            "generation": meta.get("generation"),
            "spec": spec_summary(ro),
            "status": normalise_status(status) if self.normalised else status,
            "analysis_runs": [analysis_summary(r, normalised=self.normalised)
                              for _, r in sorted(self.runs.items())],
            "replica_sets": [replicaset_summary(s) for _, s in sorted(self.sets.items())],
        }

    def observe(self, ev: WatchEvent) -> bool:
        """Apply one event; True when it produced a new entry."""
        obj = ev.object
        meta = obj.get("metadata") or {}
        if meta.get("namespace") != self.namespace:
            return False
        res = ev.spec.resource
        deleted = ev.type == "DELETED"
        if res == ROLLOUT_RES:
            if meta.get("name") != self.name:
                return False
            self.rollout = None if deleted else obj
            if deleted:
                self.entries.append(self._entry({"deleted": True}, ev))
                self._last = None
                return True
        elif res == ANALYSIS_RES:
            if not _owned_by(obj, "Rollout", self.name):
                return False
            (self.runs.pop(meta["name"], None) if deleted
             else self.runs.__setitem__(meta["name"], obj))
        elif res == RS_RES:
            if not _owned_by(obj, "Rollout", self.name):
                return False
            (self.sets.pop(meta["name"], None) if deleted
             else self.sets.__setitem__(meta["name"], obj))
        else:
            return False
        snap = self.snapshot()
        if snap is None or snap == self._last:
            return False
        self._last = snap
        self.entries.append(self._entry(snap, ev))
        return True

    def _entry(self, snap: dict[str, Any], ev: WatchEvent) -> dict[str, Any]:
        kind = {ROLLOUT_RES: "rollout", ANALYSIS_RES: "analysisrun", RS_RES: "replicaset"}
        head: dict[str, Any] = {"seq": len(self.entries)}
        if self.times:
            head["t"] = round(max(0.0, ev.received - self.started), 1)
        if not self.normalised:
            head["time"] = ev.received
        head["cause"] = (f"{kind.get(ev.spec.resource, ev.spec.resource)} {ev.type} "
                         f"{(ev.object.get('metadata') or {}).get('name')}")
        return {**head, **snap}

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": FORMAT,
            "cluster": self.cluster,
            "namespace": self.namespace,
            "name": self.name,
            "controller": self.controller,
            "time_scale": self.time_scale,
            "normalised": self.normalised,
            "volatile": list(VOLATILE_KEYS) if self.normalised else [],
            "entries": self.entries,
            "time_scale_actions": self.time_scale_actions,
        }

    def write(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_text(json.dumps(self.to_dict(), indent=1, sort_keys=False) + "\n")
        os.replace(tmp, path)


@dataclass(frozen=True)
class Target:
    """A Rollout to record: cluster key, its kubectl, namespace, name."""

    cluster: str
    kubectl: Kubectl
    namespace: str
    name: str
    controller: str | None = None

    @property
    def file_name(self) -> str:
        return f"{self.cluster}.{self.namespace}.{self.name}.json"


class RolloutRecorder:
    """Watches Rollouts (in one or more clusters) and writes one timeline file per Rollout
    into `out` after every new entry (so a crash keeps what was seen). Use as a context
    manager, or `start()` / `stop()`; `timelines` holds the data in memory.

    `normalised` (default) removes the `VOLATILE_KEYS` timestamps from statuses and AnalysisRun
    measurements; `times=False` also leaves out each entry's `t` (seconds since the recording
    started), for a byte-stable fixture that keeps only the order. `accelerator` (a
    `RolloutAccelerator`) marks the files with its time scale and lists its actions."""

    def __init__(self, targets: Sequence[Target], out: Path | None, *, normalised: bool = True,
                 times: bool = True, opener: Opener | None = None,
                 accelerator: Any = None) -> None:
        if not targets:
            raise ValueError("nothing to record")
        self.targets = list(targets)
        self.out = Path(out) if out is not None else None
        self.accelerator = accelerator
        now = time.time()
        self.timelines: dict[Target, Timeline] = {
            t: Timeline(t.cluster, t.namespace, t.name, controller=t.controller,
                        normalised=normalised, times=times, started=now) for t in self.targets}
        specs: dict[tuple[str, str, str], WatchSpec] = {}
        for t in self.targets:
            for res in (ROLLOUT_RES, ANALYSIS_RES, RS_RES):
                specs.setdefault((t.cluster, t.namespace, res),
                                 WatchSpec(t.cluster, t.kubectl, res, namespace=t.namespace))
        self.feed = Feed(specs.values(), opener=opener)
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._changed = threading.Condition()

    def paths(self) -> dict[Target, Path]:
        assert self.out is not None
        return {t: self.out / t.file_name for t in self.targets}

    def start(self) -> RolloutRecorder:
        if self._thread is not None:  # `with yard.rollouts.record(...)`: already running
            return self
        self.feed.start()
        self._thread = threading.Thread(target=self._run, daemon=True, name="rollout recorder")
        self._thread.start()
        return self

    def _apply_scale(self, tl: Timeline) -> None:
        acc = self.accelerator
        if acc is None:
            return
        tl.time_scale = min(tl.time_scale, float(acc.scale))
        tl.time_scale_actions = [
            {**{k: v for k, v in a.items() if k != "time"},
             **({"t": round(max(0.0, a["time"] - tl.started), 1)} if tl.times else {})}
            for a in acc.actions_for(tl.cluster, tl.namespace, tl.name)
            if a["time"] >= tl.started]

    def _run(self) -> None:
        while not self._stop.is_set():
            ev = self.feed.get(0.2)
            if ev is None:
                continue
            for t, tl in self.timelines.items():
                if t.cluster != ev.spec.key or not tl.observe(ev):
                    continue
                self._apply_scale(tl)
                if self.out is not None:
                    tl.write(self.out / t.file_name)
            with self._changed:
                self._changed.notify_all()

    def wait(self, predicate: Any, *, timeout: float = 300) -> None:
        """Block until `predicate(timelines)` is true (each entry is applied first)."""
        deadline = time.monotonic() + timeout
        with self._changed:
            while not predicate(self.timelines):
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError("recorder: condition not reached")
                self._changed.wait(min(left, 0.5))

    def stop(self) -> dict[Target, Timeline]:
        # drain what the watches already delivered
        time.sleep(0.3)
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        self.feed.stop()
        while (ev := self.feed.get(0)) is not None:
            for t, tl in self.timelines.items():
                if t.cluster == ev.spec.key:
                    tl.observe(ev)
        for t, tl in self.timelines.items():
            self._apply_scale(tl)
            if self.out is not None:
                tl.write(self.out / t.file_name)
        return self.timelines

    def __enter__(self) -> RolloutRecorder:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()


def load_timeline(path: str | Path) -> dict[str, Any]:
    """A recorded timeline (plain JSON; checks the format marker). Consumers without Mockyard
    can `json.load` the file directly."""
    doc = json.loads(Path(path).read_text())
    if doc.get("format") != FORMAT:
        raise ValueError(f"{path}: not a {FORMAT} file (format: {doc.get('format')!r})")
    return dict(doc)


def statuses(doc: dict[str, Any]) -> Iterable[dict[str, Any]]:
    """The recorded `status` objects in order (deleted markers skipped)."""
    return [e["status"] for e in doc.get("entries", []) if "status" in e]
