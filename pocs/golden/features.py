"""Session 3 helpers: several executions per case folder, a background execution watcher.

Writes under fixtures/spinnaker/1.25.4/features/ (not enumerated by the conformance tests).
Every case folder gets the numbered Gate exchanges (saves, triggers, cancels, judgments, the
execution lists and single-execution GETs taken at the interesting moments), and per execution
label (a, b, c, ...): <label>-polling.json (one entry per 1 s poll), <label>-snapshots/ (raw
GET /pipelines/{id} body whenever any status changed), <label>-final.json and
<label>-echo-events.json.
"""

from __future__ import annotations

import copy
import os
import threading
import time
from typing import Any

os.environ.setdefault("GOLDEN_POLL_IDS", "1")

import httpx  # noqa: E402

from lib import EXEC_TERMINAL, Capture, dump, now_iso  # noqa: E402

F = "features"
ABSENT = object()


def pipeline(app: str, name: str, stages: list[dict], **extra: Any) -> dict:
    """A plain pipeline config; pass limitConcurrent=ABSENT to leave a key out entirely."""
    body: dict[str, Any] = {
        "application": app, "name": name, "keepWaitingPipelines": False, "limitConcurrent": False,
        "parameterConfig": [], "triggers": [], "notifications": [], "stages": stages,
    }
    body.update(extra)
    return {k: v for k, v in body.items() if v is not ABSENT}


def ensure_app(cap: Capture, app: str) -> None:
    if cap.gate.get(f"/applications/{app}").status_code != 200:
        cap.ensure_application(app)


def config(cap: Capture, app: str, name: str) -> dict | None:
    resp = cap.gate.get(f"/applications/{app}/pipelineConfigs/{name}")
    return resp.json() if resp.status_code == 200 and resp.content else None


def save(cap: Capture, body: dict, record: str = "save-pipeline") -> dict:
    """Save through Gate and wait until Gate serves the new version; returns the stored config."""
    app, name = body["application"], body["name"]
    before = config(cap, app, name)
    body = copy.deepcopy(body)
    if before and "id" not in body:
        body["id"] = before["id"]
    resp = cap.save_pipeline(body, name=record)
    if resp.status_code >= 300:
        raise RuntimeError(f"save failed {resp.status_code}: {resp.text}")
    deadline = time.time() + 120
    while time.time() < deadline:
        cfg = config(cap, app, name)
        if cfg and cfg.get("updateTs") != (before or {}).get("updateTs"):
            return cfg
        time.sleep(0.5)
    raise RuntimeError(f"config {app}/{name} not visible")


def stage_view(body: dict) -> list[dict]:
    return [{"refId": s.get("refId"), "name": s.get("name"), "type": s.get("type"),
             "status": s.get("status"), "syntheticStageOwner": s.get("syntheticStageOwner"),
             "id": s.get("id"), "parentStageId": s.get("parentStageId"),
             "tasks": [[t.get("name"), t.get("status")] for t in s.get("tasks", [])]}
            for s in body.get("stages", [])]


class Watcher:
    """Polls GET /pipelines/{id} of every added execution once per second in a thread."""

    def __init__(self, cap: Capture, interval: float = 1.0) -> None:
        self.cap, self.interval = cap, interval
        self.client = httpx.Client(base_url=str(cap.gate.base_url), timeout=60)
        self.ids: dict[str, str] = {}
        self.polls: dict[str, list[dict]] = {}
        self.bodies: dict[str, dict] = {}
        self.keys: dict[str, str] = {}
        self.snaps: dict[str, int] = {}
        self.lock = threading.Lock()
        self.start = time.time()
        self.stopped = False
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def add(self, label: str, ex: str) -> None:
        with self.lock:
            self.ids[label] = ex
            self.polls[label] = []
            self.snaps[label] = 0

    def _poll_one(self, label: str, ex: str) -> None:
        resp = self.client.get(f"/pipelines/{ex}")
        t = round(time.time() - self.start, 3)
        entry: dict[str, Any] = {"t": t, "at": now_iso(), "http": resp.status_code}
        if resp.status_code == 200:
            body = resp.json()
            entry["status"] = body.get("status")
            entry["stages"] = stage_view(body)
            key = f"{entry['status']}{entry['stages']}"
            if key != self.keys.get(label):
                self.snaps[label] += 1
                n = self.snaps[label]
                dump(self.cap.dir / f"{label}-snapshots" / f"{n:03d}-t{t:07.2f}-{entry['status']}.json", body)
                entry["snapshot"] = n
                self.keys[label] = key
            self.bodies[label] = body
        else:
            entry["body"] = resp.text[:2000]
        self.polls[label].append(entry)

    def _run(self) -> None:
        while not self.stopped:
            t0 = time.time()
            with self.lock:
                items = list(self.ids.items())
            for label, ex in items:
                if self.status(label) in EXEC_TERMINAL:
                    continue
                try:
                    self._poll_one(label, ex)
                except httpx.HTTPError as exc:
                    self.polls[label].append({"t": round(time.time() - self.start, 3), "error": repr(exc)})
            time.sleep(max(0.0, self.interval - (time.time() - t0)))

    def status(self, label: str) -> str | None:
        return (self.bodies.get(label) or {}).get("status")

    def stage(self, label: str, name: str) -> dict | None:
        for st in (self.bodies.get(label) or {}).get("stages", []):
            if st.get("name") == name:
                return st
        return None

    def wait(self, pred, timeout: float = 300, what: str = "") -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if pred():
                return True
            time.sleep(0.5)
        print(f"!! timed out waiting for {what}", flush=True)
        return False

    def finish(self) -> dict[str, dict]:
        self.stopped = True
        self.thread.join(10)
        finals = {}
        for label, ex in self.ids.items():
            self.cap.save(f"{label}-polling.json", {
                "generated": "one entry per GET /pipelines/{id} poll (derived view; raw bodies in "
                             "-snapshots/ and -final.json); t is seconds since the case's watcher started",
                "executionId": ex, "intervalSeconds": self.interval, "polls": self.polls[label]})
            body = self.client.get(f"/pipelines/{ex}").json()
            self.cap.save(f"{label}-final.json", body)
            finals[label] = body
        return finals


class Case:
    """One case folder with a watcher; labels name the executions (a, b, c ...)."""

    def __init__(self, cap: Capture, app: str) -> None:
        self.cap, self.app = cap, app
        self.w = Watcher(cap)
        self.seq = cap.sink_seq()
        self.answered: set[tuple[str, str]] = set()

    @property
    def ids(self) -> dict[str, str]:
        return self.w.ids

    def trigger(self, label: str, name: str, trig: dict | None = None) -> str | None:
        trig = trig if trig is not None else {"type": "manual", "user": "golden-capture", "parameters": {}}
        resp = self.cap.call(f"trigger-{label}", "POST", f"/pipelines/{self.app}/{name}", json_body=trig,
                             note=f"trigger execution {label}")
        if resp.status_code >= 300:
            print(f"!! trigger {label} -> {resp.status_code} {resp.text[:300]}", flush=True)
            return None
        ex = resp.json()["ref"].rsplit("/", 1)[-1]
        self.w.add(label, ex)
        return ex

    def adopt(self, label: str, ex: str) -> None:
        self.w.add(label, ex)

    def stage_is(self, label: str, name: str, status: str = "RUNNING") -> bool:
        st = self.w.stage(label, name)
        return bool(st and st.get("status") == status)

    def wait_stage(self, label: str, name: str = "Hold", status: str = "RUNNING", timeout: float = 300) -> bool:
        return self.w.wait(lambda: self.stage_is(label, name, status), timeout, f"{label}/{name} {status}")

    def wait_status(self, label: str, statuses: set[str], timeout: float = 300) -> bool:
        return self.w.wait(lambda: self.w.status(label) in statuses, timeout, f"{label} in {statuses}")

    def answer(self, label: str, status: str = "continue", name: str = "Hold") -> None:
        st = self.w.stage(label, name)
        assert st, (label, name)
        self.answered.add((label, name))
        self.cap.call(f"judgment-{status}-{label}", "PATCH", f"/pipelines/{self.ids[label]}/stages/{st['id']}",
                      json_body={"judgmentStatus": status}, note=f"manual judgment {status} on execution {label}")

    def cancel(self, label: str, reason: str) -> None:
        self.cap.call(f"cancel-{label}", "PUT", f"/pipelines/{self.ids[label]}/cancel", params={"reason": reason},
                      note=f"cancel execution {label}")

    def look(self, tag: str, config_ids: list[str] | None = None) -> None:
        """Record the execution list views and every execution's GET at this moment."""
        self.cap.call(f"{tag}-app-executions", "GET", f"/applications/{self.app}/pipelines",
                      note="GET /applications/{app}/pipelines, default parameters")
        self.cap.call(f"{tag}-app-executions-active", "GET", f"/applications/{self.app}/pipelines",
                      params={"expand": "false", "statuses": "RUNNING,SUSPENDED,PAUSED,NOT_STARTED", "limit": "10"},
                      note="Deck-style filtered list")
        for cid in config_ids or []:
            self.cap.call(f"{tag}-executions-by-config", "GET", "/executions",
                          params={"pipelineConfigIds": cid, "limit": "10"}, note="GET /executions by config id")
        for label, ex in self.ids.items():
            self.cap.call(f"{tag}-{label}", "GET", f"/pipelines/{ex}", note=f"execution {label} at '{tag}'")

    def drain(self, timeout: float = 400) -> None:
        """Approve every Hold stage as it starts until all executions are final."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            pending = [lb for lb in self.ids if self.w.status(lb) not in EXEC_TERMINAL]
            if not pending:
                return
            for lb in pending:
                if self.stage_is(lb, "Hold") and (lb, "Hold") not in self.answered:
                    self.answer(lb)
            time.sleep(1)
        for lb in self.ids:
            if self.w.status(lb) not in EXEC_TERMINAL:
                self.cancel(lb, "golden capture: drain timeout")

    def done(self, extra: dict | None = None) -> dict[str, dict]:
        finals = self.w.finish()
        time.sleep(3)
        for label, ex in self.ids.items():
            self.cap.echo_events(ex, self.seq, label)
        self.cap.finish(extra={"executions": dict(self.ids),
                               "statuses": {k: v.get("status") for k, v in finals.items()}, **(extra or {})})
        return finals
