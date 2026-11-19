"""Replaying ``fixtures/spinnaker/1.25.4/features/`` (golden capture 3) through the emulator.

Every case folder has ``_exchanges.json``: the Gate requests the capture made, in order, with
the recorded answers. :func:`replay` sends the same requests (recorded execution and stage
ids mapped to the emulator's), waits before each request until the emulator is quiet (every
execution finished, queued by ``limitConcurrent`` or waiting for a judgment), and compares
each answer with the recording; afterwards the final executions with ``<label>-final.json``
(or ``run-final.json``).
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .conformance import compare_execution, explain
from .harness import FIX, Harness
from .normalize import compare

FEATURES = FIX / "features"
ID = re.compile(r"0[0-9A-HJKMNP-TV-Z]{25}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-"
                r"[0-9a-f]{12}")


def load(path: Path) -> Any:
    return json.loads(path.read_text())


@dataclass
class Replay:
    case: Path
    h: Harness
    ids: dict[str, str] = field(default_factory=dict)
    """recorded execution or stage id -> the emulator's"""
    answers: dict[str, Any] = field(default_factory=dict)
    """exchange file -> the emulator's httpx response"""
    labels: dict[str, str] = field(default_factory=dict)
    """label (a, b, c) -> the emulator's execution id"""
    problems: list[str] = field(default_factory=list)

    def actual(self, label: str) -> dict[str, Any]:
        return dict(self.h.gate.get(f"/pipelines/{self.labels[label]}").json())


def quiet(h: Harness, timeout: float = 60.0) -> None:
    """Every execution done, parked by limitConcurrent, or waiting at a judgment; no
    background work pending (webhook starts)."""
    executor = h.emu.executor

    def calm() -> bool:
        if any(not t.done() for t in list(h.emu.background)):
            return False
        for run in list(executor.runs.values()):
            if run.done.is_set() or run.waiting is not None:
                continue
            ex = run.execution
            if any(s.type == "manualJudgment" and s.status == "RUNNING" and
                   any(t.status == "RUNNING" for t in s.tasks) for s in ex.stages):
                continue
            return False
        return True

    h.wait(calm, "the emulator to be quiet", timeout)
    time.sleep(0.05)
    h.wait(calm, "the emulator to be quiet", timeout)


def _map_ids(r: Replay, text: str) -> str:
    return ID.sub(lambda m: r.ids.get(m.group(0), m.group(0)), text)


def _learn_stage_ids(r: Replay, recorded_eid: str) -> None:
    """Recorded stage ids of an execution -> the emulator's (by refId)."""
    finals = [p for p in r.case.glob("*-final.json")]
    actual = r.h.gate.get(f"/pipelines/{r.ids[recorded_eid]}").json()
    by_ref = {s["refId"]: s["id"] for s in actual.get("stages") or []}
    for p in finals:
        body = load(p)
        body = body.get("body", body)
        if body.get("id") != recorded_eid:
            continue
        if body.get("pipelineConfigId") and actual.get("pipelineConfigId"):
            r.ids[body["pipelineConfigId"]] = actual["pipelineConfigId"]
        for s in body.get("stages") or []:
            if s["refId"] in by_ref:
                r.ids[s["id"]] = by_ref[s["refId"]]


def replay(h: Harness, case: Path, *, before_request: Callable[[Replay, dict[str, Any]],
                                                                None] | None = None,
           lists: bool = True, transform: Callable[[Any], Any] | None = None) -> Replay:
    """``lists``: compare execution listings (off where the capture's application held
    executions of other cases)."""
    meta = load(case / "_exchanges.json")
    new_labels = [lb for lb, eid in (meta.get("executions") or {}).items()
                  if eid in (meta.get("newExecutions") or [])]
    r = Replay(case, h)
    labels = dict(meta.get("executions") or {})
    if meta.get("execution"):
        labels.setdefault("run", meta["execution"])
    for entry in meta["exchanges"]:
        ex = load(case / entry["file"])
        req = ex["request"]
        method, path = req["method"], _map_ids(r, req["path"])
        body = req.get("body")
        if body is not None:
            body = json.loads(_map_ids(r, json.dumps(h.rewrite(body))))
            if transform is not None:
                body = transform(body)
        if before_request is not None:
            before_request(r, entry)
        if method == "PATCH":
            stage_id = path.rsplit("/", 1)[-1]

            def running(sid: str = stage_id, eid: str = path.split("/")[2]) -> bool:
                stage = next((s for s in h.gate.get(f"/pipelines/{eid}").json()["stages"]
                              if s["id"] == sid), None)
                return bool(stage and stage["status"] == "RUNNING" and stage["tasks"] and
                            stage["tasks"][0]["status"] == "RUNNING")

            h.wait(running, f"stage {stage_id} running")
        if method == "GET":
            quiet(h)
        if method == "POST" and path == "/pipelines":
            r.answers[entry["file"]] = h.save_pipeline(body)
            continue
        if method == "POST" and path.startswith("/v2/pipelineTemplates/"):
            r.answers[entry["file"]] = h.save_template(body)
            continue
        resp = h.gate.request(method, path, json=body) if body is not None else \
            h.gate.request(method, path)
        r.answers[entry["file"]] = resp
        rec = ex["response"]
        if resp.status_code != rec["status"]:
            r.problems.append(f"{entry['file']}: status {resp.status_code}, recorded "
                              f"{rec['status']}: {resp.text[:300]}")
            continue
        if method == "POST" and resp.status_code == 202 and "/pipelines/" in path:
            recorded = str(rec["body"]["ref"]).rsplit("/", 1)[-1]
            mine = str(resp.json()["ref"]).rsplit("/", 1)[-1]
            r.ids[recorded] = mine
            for label, eid in labels.items():
                if eid == recorded:
                    r.labels[label] = mine
            _learn_stage_ids(r, recorded)
        if method == "POST" and "/webhooks/" in path:
            known = set(h.emu.store.executions)
            time.sleep(0.05)
            quiet(h)
            fresh = sorted(e for e in h.emu.store.executions if e not in known)
            for label, eid in zip(new_labels, fresh, strict=False):
                r.labels[label] = eid
                r.ids[meta["executions"][label]] = eid
            r.answers["new"] = fresh
        if method == "PUT" and "/cancel" in path:
            time.sleep(0.05)
        if method == "GET" and rec.get("body") is not None and path.startswith("/pipelines/"):
            c = compare_execution(rec["body"], resp.json())
            if c.diffs:
                r.problems.append(f"{entry['file']}: {explain(c, 12)}")
        elif lists and method == "GET" and isinstance(rec.get("body"), list) and \
                "pipelineConfigs" not in path:
            got = resp.json()
            want = [(e["id"], e["status"]) for e in rec["body"]]
            have = [(e["id"], e["status"]) for e in got]
            want = [(r.ids.get(i, i), s) for i, s in want]
            if want != have:
                r.problems.append(f"{entry['file']}: listing {have}, recorded {want}")
        elif method in ("PUT", "PATCH", "POST") and rec.get("body") is not None and \
                not isinstance(rec["body"], list) and "/pipelines/" not in path:
            c = compare(rec["body"], resp.json())
            if c.diffs:
                r.problems.append(f"{entry['file']}: {explain(c, 12)}")
    quiet(h)
    for eid in r.labels.values():
        h.finish(eid)
    return r


def check_finals(r: Replay, waivers: Mapping[str, str] | None = None) -> list[str]:
    """Compare every ``<label>-final.json`` (or ``run-final.json``) with the emulator's."""
    out = list(r.problems)
    for label, eid in r.labels.items():
        path = r.case / (f"{label}-final.json" if label != "run" else "run-final.json")
        if not path.exists():
            continue
        rec = load(path)
        rec = rec.get("body", rec)
        actual = r.h.gate.get(f"/pipelines/{eid}").json()
        c = compare_execution(rec, actual, f"features/{r.case.name}")
        diffs = [d for d in c.diffs if not any(re.search(w, d.path)
                                               for w in (waivers or {}))]
        if diffs:
            out.append(f"{path.name}: " + "; ".join(str(d) for d in diffs[:15]))
    return out


def echo_types(h: Harness, eid: str) -> list[str]:
    """Echo event types the emulator emitted for an execution (plain endpoint)."""
    events = h.gate.get("/__spinnaker/echo", params={"execution": eid}).json()
    return [d["type"] for d in events["deliveries"] if d["endpoint"].endswith("/echo/plain/")]


def recorded_echo_types(case: Path, label: str) -> list[str]:
    path = case / (f"{label}-echo-events.json" if label != "run" else "run-echo-events.json")
    data = load(path)
    return [r["bodyJson"]["details"]["type"] for r in data["requests"]
            if r.get("path") == "/echo/plain/" and r.get("bodyJson")]
