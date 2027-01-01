"""What the parity suite (``docs/parity.md``) cannot see over HTTP: moments inside the
``limitConcurrent`` queue, the matching rules of webhook triggers, a deployment that never
becomes ready."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from .harness import FIX, Harness, running

FEATURES = FIX / "features"


def load(path: Path) -> Any:
    return json.loads(path.read_text())


@pytest.fixture
def h() -> Iterator[Harness]:
    with running(scale=0.01) as harness:
        yield harness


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


def echo_types(h: Harness, eid: str) -> list[str]:
    """Echo event types the emulator emitted for an execution (plain endpoint)."""
    events = h.gate.get("/__spinnaker/echo", params={"execution": eid}).json()
    return [d["type"] for d in events["deliveries"] if d["endpoint"].endswith("/echo/plain/")]


def setup_case(h: Harness, case: Path) -> None:
    pipeline = load(case / "pipeline.json") if (case / "pipeline.json").exists() else None
    if pipeline is not None:
        h.ensure_app(str(pipeline["application"]))
    if (case / "template.json").exists():
        h.save_template(load(case / "template.json"))


# ------------------------------------------------------------------ limitConcurrent

def test_waiting_execution_in_the_state_entity(h: Harness) -> None:
    folder = FEATURES / "limit-concurrent" / "second-trigger-waits"
    setup_case(h, folder)
    pipeline = load(folder / "pipeline.json")
    h.save_pipeline(pipeline)
    app, name = pipeline["application"], pipeline["name"]
    a = h.trigger(app, name, {"type": "manual", "user": "u"})
    quiet(h)
    h.clock.limit = h.clock.now()  # read before StartExecution is handled (shipit F3)
    try:
        b = h.trigger(app, name, {"type": "manual", "user": "u"})
        assert h.emu.store.executions[b].summary()["waiting"]["behind"] == [a]
    finally:
        h.clock.limit = None
    quiet(h)
    summary = h.emu.store.executions[b].summary()
    assert summary["status"] == "NOT_STARTED"
    assert summary["waiting"]["behind"] == [a]
    assert echo_types(h, b) == []
    h.gate.put(f"/pipelines/{a}/cancel")
    h.finish(a)
    quiet(h)
    assert "waiting" not in h.emu.store.executions[b].summary()
    assert h.emu.store.executions[b].status == "RUNNING"


def test_reset_clears_the_queue(h: Harness) -> None:
    folder = FEATURES / "limit-concurrent" / "second-trigger-waits"
    setup_case(h, folder)
    pipeline = load(folder / "pipeline.json")
    h.save_pipeline(pipeline)
    app, name = pipeline["application"], pipeline["name"]
    h.trigger(app, name, {"type": "manual", "user": "u"})
    quiet(h)
    h.trigger(app, name, {"type": "manual", "user": "u"})
    quiet(h)
    assert h.emu.executor.pending
    h.reset()
    assert not h.emu.executor.pending and not h.emu.store.executions
    # the queue starts empty again: a new trigger runs at once
    h.ensure_app(app)
    h.save_pipeline(pipeline)
    c = h.trigger(app, name, {"type": "manual", "user": "u"})
    quiet(h)
    assert h.emu.store.executions[c].status == "RUNNING"


def _start_window(h: Harness, keep: bool, *, cancel_b: bool = False) -> tuple[str, ...]:
    """A runs, B waits; A ends and, while B's start is pending (``timing.start_waiting``),
    C and D are triggered (and, with ``cancel_b``, B is canceled). Emulated time cannot pass
    the window while the test acts."""
    pipeline = {**load(FEATURES / "limit-concurrent/third-trigger-keep-waiting-false/"
                       "pipeline.json"), "keepWaitingPipelines": keep}
    h.ensure_app(pipeline["application"])
    h.save_pipeline(pipeline)
    app, name = pipeline["application"], pipeline["name"]
    a = h.trigger(app, name, {"type": "manual", "user": "u"})
    quiet(h)
    b = h.trigger(app, name, {"type": "manual", "user": "u"})
    quiet(h)
    store = h.emu.store.executions
    h.clock.limit = h.clock.now() + 0.01  # well inside start_waiting (0.2 s)
    try:
        assert h.gate.put(f"/pipelines/{a}/cancel").status_code == 200
        h.wait(lambda: store[a].status == "CANCELED", "A canceled")
        c = h.trigger(app, name, {"type": "manual", "user": "u"})
        d = h.trigger(app, name, {"type": "manual", "user": "u"})
        if cancel_b:
            assert h.gate.put(f"/pipelines/{b}/cancel").status_code == 200
        assert store[b].status in ("NOT_STARTED", "CANCELED")
    finally:
        h.clock.limit = None
    quiet(h)
    return a, b, c, d


@pytest.mark.parametrize("keep", [False, True])
def test_trigger_during_a_pending_start_queues_behind_it(h: Harness, keep: bool) -> None:
    """Orca handles StartExecution messages in the order they were pushed: B's (pushed by
    StartWaitingExecutions when A ended) before C's and D's (pushed at their triggers). So B
    starts and C, D queue behind it (``shouldQueue``: B RUNNING); when B ends, the supersede
    rule of B's ``keepWaitingPipelines`` decides between C and D."""
    a, b, c, d = _start_window(h, keep)
    store = h.emu.store.executions
    assert (store[b].status, store[c].status, store[d].status) == (
        "RUNNING", "NOT_STARTED", "NOT_STARTED")
    assert store[c].summary()["waiting"]["behind"] == [b]
    assert h.gate.put(f"/pipelines/{b}/cancel").status_code == 200
    h.finish(b)
    quiet(h)
    first, other = (c, d) if keep else (d, c)
    assert store[first].status == "RUNNING"
    assert store[other].status == ("NOT_STARTED" if keep else "CANCELED")
    if not keep:
        assert store[other].canceled_by == "spinnaker"


@pytest.mark.parametrize("keep", [False, True])
def test_cancel_of_a_pending_start_hands_the_turn_on(h: Harness, keep: bool) -> None:
    """B canceled while its start is pending: StartExecutionHandler.terminate sends
    StartWaitingExecutions for B, so C/D get the turn by B's ``keepWaitingPipelines``."""
    a, b, c, d = _start_window(h, keep, cancel_b=True)
    store = h.emu.store.executions
    assert store[b].status == "CANCELED" and store[b].start_time is None
    first, other = (c, d) if keep else (d, c)
    assert store[first].status == "RUNNING"
    assert store[other].status == ("NOT_STARTED" if keep else "CANCELED")


# ----------------------------------------------------------------------- triggers

TRIGGERS = FEATURES / "triggers"


def webhook_setup(h: Harness) -> None:
    setup = TRIGGERS / "_webhook-setup"
    h.ensure_app("trigapp")
    for name in ("pipeline-hook-target.json", "pipeline-hook-disabled.json",
                 "pipeline-hook-any.json"):
        h.save_pipeline(h.rewrite(load(setup / name)))
    source = load(setup / "artifact-source.json")
    h.serve_manifests(source["url"], source["content"])


def test_webhook_bad_types_and_payloads(h: Harness) -> None:
    webhook_setup(h)
    assert h.gate.post("/webhooks/git/github", json={}).status_code == 501  # not emulated
    resp = h.gate.post("/webhooks/webhook/golden-hook", content=b"",
                       headers={"content-type": "application/json"})
    assert resp.status_code == 200 and resp.json()["eventProcessed"] is True
    assert h.gate.post("/webhooks/webhook/golden-hook", content=b"[1]",
                       headers={"content-type": "application/json"}).status_code == 400


def test_trigger_matching_rules() -> None:
    from mockyard_emulators.spinnaker.triggers import constraints_match, webhook_matches

    assert constraints_match({"env": "prod"}, {"env": "preprod"})  # a regex search (Java)
    assert not constraints_match({"env": "^prod$"}, {"env": "preprod"})
    assert not constraints_match({"env": None}, {"env": None})
    assert constraints_match({"n": "1"}, {"n": 1}) and constraints_match({"b": "true"},
                                                                         {"b": True})
    pipe = {"triggers": [{"type": "webhook", "enabled": True, "source": "s",
                          "expectedArtifactIds": ["x"]}],
            "expectedArtifacts": [{"id": "x", "matchArtifact": {"type": "docker/image",
                                                                "name": "a/.*"}}]}
    assert not webhook_matches(pipe, "s", {"artifacts": [{"type": "docker/image",
                                                          "name": "b/c"}]})
    assert webhook_matches(pipe, "s", {"artifacts": [{"type": "docker/image",
                                                      "name": "a/c"}]})
    assert not webhook_matches({**pipe, "disabled": True}, "s", {
        "artifacts": [{"type": "docker/image", "name": "a/c"}]})


# ----------------------------------------------------------------------- timeouts

TIMEOUTS = FEATURES / "timeouts"
def test_deploy_stability_wait_takes_the_stage_timeout() -> None:
    """features/timeouts/deploy-manifest-never-ready (45 s timeout, polled every 5 s): the
    stability wait fails with the stage timeout after 49 s; later tasks never start."""
    from mockyard_emulators.spinnaker.deployer import KubectlDeployer, RecordingDeployer

    class NeverReady(KubectlDeployer):
        """A cluster whose Deployments never become available."""

        def __init__(self) -> None:
            super().__init__()
            self.inner = RecordingDeployer()

        async def apply(self, account: Any, manifest: dict[str, Any]) -> Any:
            return await self.inner.apply(account, manifest)

        async def list(self, *a: Any) -> Any:
            return await self.inner.list(*a)

        async def exists(self, *a: Any) -> Any:
            return await self.inner.exists(*a)

        async def delete(self, *a: Any, **kw: Any) -> Any:
            return await self.inner.delete(*a, **kw)

        async def get(self, *a: Any) -> Any:
            live = await self.inner.get(*a)
            if live is not None:
                live["status"] = {"observedGeneration": 1, "availableReplicas": 0}
            return live

    case = TIMEOUTS / "deploy-manifest-never-ready"
    rec = load(case / "run-final.json")
    with running(scale=0.01, deployer=NeverReady()) as h:
        h.ensure_app("refapp")
        pipeline = h.save_pipeline(h.rewrite(load(case / "pipeline.json")))
        trigger = load(case / "02-trigger.json")["request"]["body"]
        actual = h.finish(h.trigger("refapp", pipeline["name"], trigger))
    stage, want = actual["stages"][0], rec["stages"][0]
    assert [(t["name"], t["status"]) for t in stage["tasks"]] == \
        [(t["name"], t["status"]) for t in want["tasks"]]
    # recorded "... timed out after 49 seconds": the first 5 s poll past 45 s; the exact
    # second depends on the earlier tasks' durations (the emulator's are shorter)
    text = stage["context"]["exception"]["details"]["errors"][0]
    assert re.fullmatch(r"Stage Deploy never ready timed out after (4[6-9]|50) seconds", text)
    assert want["context"]["exception"]["details"]["errors"][0].startswith(text[:40])
    assert actual["status"] == "TERMINAL"
