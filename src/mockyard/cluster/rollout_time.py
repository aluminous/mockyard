"""Rollouts time scale: get a 10-minute canary through in seconds without editing the manifests
under test (docs/testing.md, "Time scale").

The controllers run in real time; nothing in them is patched. The `RolloutAccelerator` watches
every Rollout, AnalysisRun and ReplicaSet of the clusters it is given and does, with `scale`
(0 < scale <= 1; 1 does nothing):

* **timed pauses** (a canary `pause: {duration: D}` step, a blue-green `autoPromotionSeconds`):
  after `scale x D` it moves the pause condition's `startTime` back to `now - D - 1 s` (a
  status-subresource merge patch, guarded by the resourceVersion it decided on), so the
  controller finds the pause expired and ends it the way a real expiry ends
  (rollout/pause.go `CompletedCanaryPauseStep`, "has waited the duration"). Clearing
  `pauseConditions` as `kubectl argo rollouts promote` does was tried first: it takes the
  "has been unpaused" branch, which shows two statuses a real expiry never shows (`Paused`
  with no pause condition and `controllerPause: true`, then `Progressing` at the same step).
  Indefinite pauses (`pause: {}`, `spec.paused`, an inconclusive analysis) are never touched.
* **analysis timing**: an AnalysisRun that is not finished gets `interval` and `initialDelay`
  of each metric multiplied by `scale` (interval at least 1 s), once, with the originals in the
  annotation `mockyard.io/time-scale-original`. The analysis controller recomputes its next
  measurement from the spec on every reconcile (analysis/analysis.go
  `calculateNextReconcileTime`), and the patch itself triggers one.
* **scale-down delays** (`scaleDownDelaySeconds`, `abortScaleDownDelaySeconds`): the
  `scale-down-deadline` annotation the controller puts on an old ReplicaSet is moved to
  `now + scale x remaining`, the original in `mockyard.io/time-scale-original-deadline`.

Everything it changes is marked: the Rollout gets `mockyard.io/time-scale: "<scale>"` (once),
the AnalysisRun and ReplicaSet the annotations above, and every action is reported to
`on_action` (the `yard` journal: `rollouts.time_scale.*` events) and kept in `actions`.
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from mockyard.cluster.kubectl import Kubectl
from mockyard.cluster.rollout import SCALE_DOWN_ANNOTATIONS, canary_step_index
from mockyard.cluster.rollout_record import (
    ANALYSIS_RES,
    ROLLOUT_RES,
    RS_RES,
    TIME_SCALE_ANNOTATION,
)
from mockyard.cluster.rollout_watch import Feed, Opener, WatchEvent, WatchSpec
from mockyard.core.errors import CommandError

ORIGINAL_ANNOTATION = "mockyard.io/time-scale-original"
ORIGINAL_DEADLINE_ANNOTATION = "mockyard.io/time-scale-original-deadline"
MIN_INTERVAL = 1.0
PATCH_TIMEOUT = 30.0
RETRY_MIN, RETRY_MAX = 2.0, 30.0
FINISHED = {"Successful", "Failed", "Error", "Inconclusive"}

_UNIT = {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001, "us": 1e-6, "µs": 1e-6, "ns": 1e-9}
_DUR = re.compile(r"(\d+(?:\.\d+)?)(ms|us|µs|ns|h|m|s)")


def parse_duration(value: Any) -> float | None:
    """Seconds of a Rollouts duration: an int (seconds), a digit string (seconds) or a Go
    duration (`5m`, `1h30m`, `500ms`). None when unparseable or empty."""
    if value is None or value == "":
        return None
    if isinstance(value, int | float):
        return float(value)
    text = str(value).strip()
    if text.isdigit():
        return float(text)
    pos, total = 0, 0.0
    for m in _DUR.finditer(text):
        if m.start() != pos:
            return None
        total += float(m.group(1)) * _UNIT[m.group(2)]
        pos = m.end()
    return total if pos == len(text) and pos else None


def format_duration(seconds: float) -> str:
    """A Go duration string (`time.ParseDuration` reads it): whole seconds or milliseconds."""
    if seconds == int(seconds):
        return f"{int(seconds)}s"
    return f"{int(round(seconds * 1000))}ms"


def parse_time(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def format_time(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def pause_due(ro: Mapping[str, Any], scale: float) -> tuple[float, dict[str, Any]] | None:
    """When the Rollout's current timed pause ends under `scale` (epoch seconds) and what it
    is; None when it is not in a timed pause the accelerator may end."""
    spec, status = ro.get("spec") or {}, ro.get("status") or {}
    if spec.get("paused") or status.get("abort"):
        return None
    conditions = {c.get("reason"): c for c in status.get("pauseConditions") or []}
    strategy = spec.get("strategy") or {}
    duration: float | None = None
    reason = ""
    if "CanaryPauseStep" in conditions and strategy.get("canary"):
        index = canary_step_index(dict(ro))
        steps = strategy["canary"].get("steps") or []
        if index is None or index >= len(steps):
            return None
        pause = steps[index].get("pause")
        if not isinstance(pause, dict):
            return None
        duration = parse_duration(pause.get("duration"))
        reason, detail = "CanaryPauseStep", {"step": index}
    elif "BlueGreenPause" in conditions and strategy.get("blueGreen"):
        duration = parse_duration(strategy["blueGreen"].get("autoPromotionSeconds"))
        if not (strategy["blueGreen"].get("autoPromotionEnabled", True)):
            return None
        reason, detail = "BlueGreenPause", {}
    if not duration or len(conditions) != 1:
        return None
    start = conditions[reason].get("startTime")
    if not start:
        return None
    started = parse_time(start)
    return started + duration * scale, {"reason": reason, "duration": duration,
                                        "started": start, **detail}


def scaled_metrics(metrics: Iterable[Mapping[str, Any]], scale: float
                   ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """The AnalysisRun metrics with `interval`/`initialDelay` scaled, and the originals."""
    out: list[dict[str, Any]] = []
    original: dict[str, dict[str, Any]] = {}
    for m in metrics:
        m2 = dict(m)
        for key, floor in (("interval", MIN_INTERVAL), ("initialDelay", 0.0)):
            secs = parse_duration(m.get(key))
            if secs is None:
                continue
            new = max(floor, round(secs * scale, 3))
            if new < secs:
                m2[key] = format_duration(new)
                original.setdefault(str(m.get("name")), {})[key] = m.get(key)
        out.append(m2)
    return out, original


@dataclass(frozen=True)
class Cluster:
    key: str
    kubectl: Kubectl


class RolloutAccelerator:
    """See the module docstring. `start()`/`stop()` or a context manager; `scale` may be
    changed while it runs (pending pauses are re-timed)."""

    def __init__(self, clusters: Iterable[Cluster], scale: float, *,
                 on_action: Callable[[dict[str, Any]], None] | None = None,
                 opener: Opener | None = None, clock: Callable[[], float] = time.time) -> None:
        self.clusters = {c.key: c for c in clusters}
        self._scale = float(scale)
        self.on_action = on_action
        self.clock = clock
        self.actions: list[dict[str, Any]] = []
        self.errors: list[str] = []
        specs = [WatchSpec(c.key, c.kubectl, res)
                 for c in self.clusters.values() for res in (ROLLOUT_RES, ANALYSIS_RES, RS_RES)]
        self.feed = Feed(specs, opener=opener)
        self.rollouts: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._done_runs: set[str] = set()
        self._done_sets: set[str] = set()
        self._marked: set[str] = set()
        self._retry: dict[tuple[str, str, str], tuple[float, float]] = {}
        """Rollouts whose pause could not be ended (the API server did not answer): when to
        try again and the delay used (doubled per failure, at most `RETRY_MAX`)."""
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # -- configuration -----------------------------------------------------------------------
    @property
    def scale(self) -> float:
        return self._scale

    @scale.setter
    def scale(self, value: float) -> None:
        if not 0 < float(value) <= 1:
            raise ValueError("time_scale must be > 0 and <= 1 (1 = real time)")
        self._scale = float(value)

    def actions_for(self, cluster: str, namespace: str, name: str) -> list[dict[str, Any]]:
        with self._lock:
            return [a for a in self.actions if a.get("cluster") == cluster
                    and a.get("namespace") == namespace and a.get("rollout") == name]

    # -- loop --------------------------------------------------------------------------------
    def start(self) -> RolloutAccelerator:
        self.feed.start()
        self._thread = threading.Thread(target=self._run, daemon=True, name="rollouts time")
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        self.feed.stop()

    def __enter__(self) -> RolloutAccelerator:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()

    def _run(self) -> None:
        while not self._stop.is_set():
            # Everything is inside the try: one odd object must not end the loop (it did: a
            # watch's ERROR Status taken for a Rollout stopped the time scale for good).
            try:
                wait = 0.5
                if self._scale < 1:
                    due = [d for d, _ in (pause_due(ro, self._scale) or (None, None)
                                          for ro in list(self.rollouts.values()))
                           if d is not None]
                    if due:
                        wait = max(0.0, min(min(due) - self.clock(), 0.5))
                ev = self.feed.get(wait)
                if ev is not None:
                    self.handle(ev)
                self.tick()
            except Exception as exc:  # keep the loop alive; the error is reported
                self.errors.append(f"{type(exc).__name__}: {exc}")
                self._stop.wait(0.1)

    def handle(self, ev: WatchEvent) -> None:
        """One watch event (the loop calls it; tests call it directly)."""
        obj = ev.object
        meta = obj.get("metadata") or {}
        if not meta.get("name") or not isinstance(obj.get("status") or {}, dict):
            return  # not a watched object (a Status)
        key = (ev.spec.key, meta.get("namespace", ""), meta.get("name", ""))
        res = ev.spec.resource
        if res == ROLLOUT_RES:
            self._retry.pop(key, None)  # a new state decides again
            if ev.type == "DELETED":
                self.rollouts.pop(key, None)
            else:
                self.rollouts[key] = obj
        if self._scale >= 1 or ev.type == "DELETED":
            return
        if res == ANALYSIS_RES:
            self._analysis(ev.spec.key, obj)
        elif res == RS_RES:
            self._replicaset(ev.spec.key, obj)

    def tick(self) -> None:
        """End every timed pause that is due."""
        if self._scale >= 1:
            return
        now = self.clock()
        for key, ro in list(self.rollouts.items()):
            due = pause_due(ro, self._scale)
            if due is None or due[0] > now:
                continue
            if parse_time(due[1]["started"]) + due[1]["duration"] < now:
                continue  # expired (naturally, or backdated by us): the controller acts next
            if self._retry.get(key, (0.0, 0.0))[0] > now:
                continue  # the last try failed (API server not answering): wait a little
            self._skip_pause(key, ro, due[1])

    # -- actions -----------------------------------------------------------------------------
    def _record(self, action: str, cluster: str, namespace: str, rollout: str | None,
                **data: Any) -> None:
        entry = {"action": action, "cluster": cluster, "namespace": namespace,
                 "rollout": rollout, "scale": self._scale, "time": self.clock(), **data}
        with self._lock:
            self.actions.append(entry)
        if self.on_action is not None:
            try:
                self.on_action(entry)
            except Exception as exc:
                self.errors.append(f"on_action: {exc}")

    def _kubectl(self, cluster: str) -> Kubectl:
        return self.clusters[cluster].kubectl

    def _patch(self, cluster: str, resource: str, namespace: str, name: str,
               patch: dict[str, Any], *, subresource: str | None = None) -> bool:
        sub = ["--subresource", subresource] if subresource else []
        try:
            self._kubectl(cluster).run("patch", resource, name, "-n", namespace, "--type",
                                       "merge", *sub, "-p", json.dumps(patch),
                                       timeout=PATCH_TIMEOUT)
            return True
        except CommandError as e:
            text = str(e)
            if "Conflict" in text or "the object has been modified" in text or \
                    "NotFound" in text or "not found" in text:
                return False  # changed or gone since: the next event decides again
            raise

    def _mark_rollout(self, cluster: str, namespace: str, name: str, uid: Any = None) -> None:
        # by uid too: a Rollout deleted and created again under its name is marked again
        mark = f"{cluster}/{namespace}/{name}/{uid}={self._scale}"
        if mark in self._marked:
            return
        self._marked.add(mark)
        self._patch(cluster, ROLLOUT_RES, namespace, name,
                    {"metadata": {"annotations": {TIME_SCALE_ANNOTATION: f"{self._scale:g}"}}})

    def _skip_pause(self, key: tuple[str, str, str], ro: dict[str, Any],
                    what: dict[str, Any]) -> None:
        cluster, namespace, name = key
        rv = (ro.get("metadata") or {}).get("resourceVersion")
        # Backdate the (only) pause condition so the controller sees it expired; the merge
        # patch replaces the list, guarded by the resourceVersion we decided on.
        [cond] = (ro.get("status") or {}).get("pauseConditions") or [{}]
        moved = format_time(self.clock() - what["duration"] - 1)
        patch = {"metadata": {"resourceVersion": rv},
                 "status": {"pauseConditions": [{**cond, "startTime": moved}]}}
        what = {**what, "start_time_moved_to": moved}
        self.rollouts.pop(key, None)  # the next event brings the new state
        try:
            patched = self._patch(cluster, ROLLOUT_RES, namespace, name, patch,
                                  subresource="status")
        except CommandError as e:
            # The API server did not answer (a paused node, a restart): keep the state, the
            # pause is still due, and try again later; a timed pause sends no more events.
            delay = min(RETRY_MAX, 2 * self._retry.get(key, (0.0, RETRY_MIN / 2))[1])
            self.rollouts[key] = ro
            self._retry[key] = (self.clock() + delay, delay)
            self.errors.append(f"{cluster}/{namespace}/{name}: pause not ended, retry in "
                               f"{delay:g}s: {e}")
            return
        self._retry.pop(key, None)
        if not patched:
            try:  # re-read now so a conflict does not wait for the next event
                self.rollouts[key] = self._kubectl(cluster).get_json(
                    ROLLOUT_RES, name, namespace=namespace)
            except CommandError:
                pass
            return
        self._record("pause_skipped", cluster, namespace, name,
                     after=round(self.clock() - parse_time(what["started"]), 1), **what)
        self._mark_rollout(cluster, namespace, name, (ro.get("metadata") or {}).get("uid"))

    def _analysis(self, cluster: str, run: dict[str, Any]) -> None:
        meta = run.get("metadata") or {}
        uid = str(meta.get("uid") or meta.get("name"))
        if uid in self._done_runs:
            return
        if TIME_SCALE_ANNOTATION in (meta.get("annotations") or {}) or \
                (run.get("status") or {}).get("phase") in FINISHED:
            self._done_runs.add(uid)
            return
        metrics, original = scaled_metrics((run.get("spec") or {}).get("metrics") or [],
                                           self._scale)
        self._done_runs.add(uid)
        if not original:
            return
        patch = {"metadata": {"resourceVersion": meta.get("resourceVersion"), "annotations": {
            TIME_SCALE_ANNOTATION: f"{self._scale:g}",
            ORIGINAL_ANNOTATION: json.dumps(original, sort_keys=True)}},
            "spec": {"metrics": metrics}}
        ns, name = meta.get("namespace", ""), meta.get("name", "")
        patched = False
        try:
            patched = self._patch(cluster, ANALYSIS_RES, ns, name, patch)
        finally:
            if not patched:
                self._done_runs.discard(uid)  # changed, gone or no answer: its next event
        if not patched:
            return
        owner = next((o for o in meta.get("ownerReferences") or []
                      if o.get("kind") == "Rollout"), {})
        self._record("analysis_scaled", cluster, ns, owner.get("name"), analysis_run=name,
                     original=original)
        if owner.get("name"):
            self._mark_rollout(cluster, ns, owner["name"], owner.get("uid"))

    def _replicaset(self, cluster: str, rs: dict[str, Any]) -> None:
        meta = rs.get("metadata") or {}
        ann = meta.get("annotations") or {}
        key = next((a for a in SCALE_DOWN_ANNOTATIONS if a in ann), None)
        if key is None or ORIGINAL_DEADLINE_ANNOTATION in ann:
            return
        mark = f"{meta.get('uid')}/{ann[key]}"
        if mark in self._done_sets:
            return
        self._done_sets.add(mark)
        try:
            deadline = parse_time(ann[key])
        except ValueError:
            return
        now = self.clock()
        remaining = deadline - now
        if remaining <= 1:
            return
        new = format_time(now + remaining * self._scale)
        ns, name = meta.get("namespace", ""), meta.get("name", "")
        patch = {"metadata": {"resourceVersion": meta.get("resourceVersion"),
                              "annotations": {key: new, ORIGINAL_DEADLINE_ANNOTATION: ann[key],
                                              TIME_SCALE_ANNOTATION: f"{self._scale:g}"}}}
        patched = False
        try:
            patched = self._patch(cluster, RS_RES, ns, name, patch)
        finally:
            if not patched:
                self._done_sets.discard(mark)
        if not patched:
            return
        owner = next((o.get("name") for o in meta.get("ownerReferences") or []
                      if o.get("kind") == "Rollout"), None)
        self._record("scale_down_delay_scaled", cluster, ns, owner, replica_set=name,
                     original=ann[key], deadline=new)
