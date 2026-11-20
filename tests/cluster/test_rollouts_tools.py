"""Rollouts in tests: watch decoding, plugin-equivalent patches, pod readiness lever, recorder,
time scale, analysis-verdict mock, CLI (docs/testing.md, "Rollouts in tests")."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fakes import FakeRunner

from mockyard.cluster.kubectl import Kubectl
from mockyard.cluster.rollout import (
    RolloutProbe,
    promote_patches,
    readiness_targets,
    ready_script,
    undo_template,
    unready_script,
)
from mockyard.cluster.rollout_record import (
    ANALYSIS_RES,
    FORMAT,
    ROLLOUT_RES,
    RS_RES,
    RolloutRecorder,
    Target,
    load_timeline,
    statuses,
)
from mockyard.cluster.rollout_time import (
    ORIGINAL_ANNOTATION,
    Cluster,
    RolloutAccelerator,
    format_duration,
    format_time,
    parse_duration,
    pause_due,
    scaled_metrics,
)
from mockyard.cluster.rollout_watch import Feed, WatchEvent, WatchSpec, iter_json_documents
from mockyard.core.errors import MockyardError, WaitTimeout


def kubectl(tmp_path: Path, runner: FakeRunner | None = None) -> Kubectl:
    return Kubectl(runner or FakeRunner(), tmp_path / "kubeconfig")


def blocking_opener(docs: dict[str, list[Any]], stop: threading.Event):
    """Each watch yields its documents once, then stays open until `stop` (like kubectl)."""
    def opener(spec: WatchSpec):
        yield from docs.get(spec.resource, [])
        stop.wait(5)
    return opener


def rollout(*, gen: int = 2, observed: str = "2", phase: str = "Paused", step: int = 1,
            pause: dict | None = None, rv: str = "10", **status: Any) -> dict[str, Any]:
    st = {"phase": phase, "currentStepIndex": step, "observedGeneration": observed,
          "currentPodHash": "bbb", "stableRS": "aaa", **status}
    return {"metadata": {"name": "demo", "namespace": "demo", "generation": gen,
                         "resourceVersion": rv, "uid": "u1"},
            "spec": {"replicas": 2, "template": {"spec": {"containers": [{"image": "app:2"}]}},
                     "strategy": {"canary": {"steps": [
                         {"setWeight": 50}, pause or {"pause": {"duration": "5m"}},
                         {"setWeight": 100}]}}},
            "status": st}


# -- watch decoding ----------------------------------------------------------------------------
def test_iter_json_documents_pretty_and_compact() -> None:
    a = json.dumps({"type": "ADDED", "object": {"a": {"b": [1, {"c": 2}]}}}, indent=4)
    b = json.dumps({"type": "MODIFIED", "object": {"x": "}"}})
    lines = [line + "\n" for line in a.splitlines()] + [b + b + "\n"]
    docs = list(iter_json_documents(lines))
    assert [d["type"] for d in docs] == ["ADDED", "MODIFIED", "MODIFIED"]
    assert docs[0]["object"]["a"]["b"][1] == {"c": 2}


def test_watch_argv_and_feed_restarts(tmp_path: Path) -> None:
    k = kubectl(tmp_path)
    spec = WatchSpec("main", k, ROLLOUT_RES, namespace="demo", field_selector="metadata.name=x")
    argv = spec.argv()
    assert argv[-9:] == ["get", ROLLOUT_RES, "-n", "demo", "--field-selector",
                         "metadata.name=x", "-w", "--output-watch-events", "-o", "json"][-9:]
    assert WatchSpec("main", k, RS_RES).argv()[4:6] == [RS_RES, "-A"]
    calls = []

    def opener(s: WatchSpec):
        calls.append(s)
        yield {"type": "ADDED", "object": {"n": len(calls)}}

    feed = Feed([spec], opener=opener, restart_delay=0.01).start()
    first, second = feed.get(2), feed.get(2)
    feed.stop()
    assert first and second and first.object == {"n": 1} and second.object == {"n": 2}
    assert feed.restarts >= 1


# -- plugin-equivalent patches -----------------------------------------------------------------
def test_promote_patches_match_the_plugin() -> None:
    paused = rollout(pauseConditions=[{"reason": "CanaryPauseStep"}], controllerPause=True)
    assert promote_patches(paused) == (
        None, {"status": {"pauseConditions": None}},
        {"spec": {"paused": False}, "status": {"pauseConditions": None}})
    user = rollout(pauseConditions=[{"reason": "PausedByUser"}])
    user["spec"]["paused"] = True
    assert promote_patches(user)[0] == {"spec": {"paused": False}}
    # in the middle of an analysis step: the next step
    assert promote_patches(rollout(step=1))[1] == {
        "status": {"pauseConditions": None, "currentStepIndex": 2}}
    inconclusive = rollout(pauseConditions=[{"reason": "InconclusiveAnalysisRun"}],
                           controllerPause=True,
                           canary={"currentStepAnalysisRunStatus": {"status": "Inconclusive"}})
    assert promote_patches(inconclusive)[1] == {"status": {
        "pauseConditions": None, "controllerPause": False, "currentStepIndex": 2}}
    # Rollouts 1.4.1's plugin has no inconclusive branch
    assert promote_patches(inconclusive, inconclusive_branch=False)[1] == {
        "status": {"pauseConditions": None}}
    assert promote_patches(paused, full=True)[1] == {"status": {"promoteFull": True}}
    done = rollout(currentPodHash="aaa")
    assert promote_patches(done, full=True) == (None, None, None)
    assert promote_patches(paused, skip_current_step=True)[1] == {
        "status": {"currentStepIndex": 2}}
    assert promote_patches(paused, skip_all_steps=True)[1] == {"status": {"currentStepIndex": 3}}
    assert promote_patches(rollout(step=3), skip_current_step=True)[1] == {
        "status": {"currentStepIndex": 3}}


def test_promote_status_first_then_unified_fallback(tmp_path: Path) -> None:
    runner = FakeRunner()
    ro = rollout(pauseConditions=[{"reason": "CanaryPauseStep"}])
    runner.on("get", ROLLOUT_RES, stdout=ro)
    runner.on("patch", "--subresource", "status", rc=1,
              stderr='Error from server (NotFound): the server could not find the requested '
                     'resource')
    RolloutProbe(kubectl(tmp_path, runner), "demo", "demo").promote()
    patches = [a[-1] for a in runner.commands("patch")]
    assert json.loads(patches[-1]) == {"spec": {"paused": False},
                                       "status": {"pauseConditions": None}}


def test_promote_refuses_skip_flags_like_the_plugin(tmp_path: Path) -> None:
    runner = FakeRunner()
    bg = {"spec": {"strategy": {"blueGreen": {}}}, "status": {}}
    runner.on("get", ROLLOUT_RES, stdout=bg)
    probe = RolloutProbe(kubectl(tmp_path, runner), "demo", "demo")
    with pytest.raises(MockyardError, match="bluegreen"):
        probe.promote(skip_current_step=True)
    with pytest.raises(MockyardError, match="same time"):
        probe.promote(skip_current_step=True, skip_all_steps=True)


def test_abort_retry_patches(tmp_path: Path) -> None:
    runner = FakeRunner()
    probe = RolloutProbe(kubectl(tmp_path, runner), "demo", "demo")
    probe.abort()
    probe.retry()
    sent = [(json.loads(a[-1]), "--subresource" in a) for a in runner.commands("patch")]
    assert sent == [({"status": {"abort": True}}, True), ({"status": {"abort": False}}, True)]


def _rs(name: str, rev: str, image: str, h: str) -> dict[str, Any]:
    return {"metadata": {"name": name, "annotations": {"rollout.argoproj.io/revision": rev},
                         "ownerReferences": [{"kind": "Rollout", "name": "demo", "uid": "u1"}]},
            "spec": {"template": {"metadata": {"labels": {"app": "d",
                                                          "rollouts-pod-template-hash": h}},
                                  "spec": {"containers": [{"image": image}]}}}}


def test_undo_picks_previous_revision(tmp_path: Path) -> None:
    ro = rollout()
    ro["spec"]["template"] = {"metadata": {"labels": {"app": "d"}},
                              "spec": {"containers": [{"image": "app:3"}]}}
    sets = [_rs("demo-a", "1", "app:1", "a"), _rs("demo-b", "2", "app:2", "b"),
            _rs("demo-c", "3", "app:3", "c"),
            {"metadata": {"name": "other", "ownerReferences": []}}]
    rev, tmpl = undo_template(ro, sets)
    assert rev == 2 and tmpl["spec"]["containers"][0]["image"] == "app:2"
    assert tmpl["metadata"]["labels"] == {"app": "d"}
    assert undo_template(ro, sets, 1)[0] == 1
    with pytest.raises(MockyardError, match="already matches"):
        undo_template(ro, sets, 3)
    with pytest.raises(MockyardError, match="unable to find"):
        undo_template(ro, sets, 9)
    runner = FakeRunner()
    runner.on("get", ROLLOUT_RES, stdout=ro)
    runner.on("get", "replicasets", stdout={"items": sets})
    assert RolloutProbe(kubectl(tmp_path, runner), "demo", "demo").undo() == 2
    (patch,) = runner.commands("patch", "--type", "json")
    assert json.loads(patch[-1])[0]["path"] == "/spec/template"


# -- pod readiness lever -----------------------------------------------------------------------
def _pod(name: str, probe: dict | None, ready: str = "True") -> dict[str, Any]:
    c: dict[str, Any] = {"name": "app", "ports": [{"name": "http", "containerPort": 8080}]}
    if probe is not None:
        c["readinessProbe"] = probe
    return {"metadata": {"name": name, "ownerReferences": [{"kind": "ReplicaSet",
                                                             "name": "demo-bbb"}]},
            "spec": {"containers": [c]},
            "status": {"podIP": "10.244.0.7", "conditions": [{"type": "Ready", "status": ready}]}}


def test_readiness_targets_and_scripts() -> None:
    [t] = readiness_targets(_pod("p1", {"httpGet": {"path": "/", "port": "http"}}))
    assert (t.ip, t.port) == ("10.244.0.7", 8080)
    assert readiness_targets(_pod("p1", {"tcpSocket": {"port": 9000}}))[0].port == 9000
    with pytest.raises(MockyardError, match="exec"):
        readiness_targets(_pod("p1", {"exec": {"command": ["true"]}}))
    with pytest.raises(MockyardError, match="no readiness probe"):
        readiness_targets(_pod("p1", None))
    script = unready_script([t], "demo")
    assert "iptables -I OUTPUT -d 10.244.0.7/32 -p tcp --dport 8080" in script
    assert "'mockyard-unready demo/p1'" in script and "REJECT" in script
    assert "iptables -C" in script  # idempotent
    assert "'mockyard-unready demo/p1\"'" in ready_script("demo", ["p1"])
    assert "'mockyard-unready demo/'" in ready_script("demo", None)


def test_set_pods_ready_runs_on_the_node_and_waits(tmp_path: Path) -> None:
    runner = FakeRunner()
    runner.on("get", ROLLOUT_RES, stdout=rollout())
    pods = {"ready": "False"}
    runner.on("get", "pods", fn=lambda _a, _i: (0, json.dumps({"items": [_pod(
        "p1", {"httpGet": {"port": 8080}}, pods["ready"])]}), ""))
    ran: list[list[str]] = []

    def node_exec(cmd: list[str]) -> Any:
        ran.append(cmd)
        return None

    probe = RolloutProbe(kubectl(tmp_path, runner), "demo", "demo", node_exec=node_exec)
    assert probe.set_pods_ready(False, timeout=2) == ["p1"]
    assert "iptables -I OUTPUT" in ran[-1][-1]
    selector = runner.commands("get", "pods", "-l")[0]
    assert "rollouts-pod-template-hash=bbb" in selector
    pods["ready"] = "True"
    probe.set_pods_ready(True, timeout=2)
    assert "-D" in ran[-1][-1] or "sed" in ran[-1][-1]
    with pytest.raises(MockyardError, match="cluster backend"):
        RolloutProbe(kubectl(tmp_path, runner), "demo", "demo").set_pods_ready(False)


def test_wait_for_watches_and_skips_stale_status(tmp_path: Path) -> None:
    stop = threading.Event()
    stale = rollout(gen=3, observed="2", phase="Healthy", step=3)
    paused = rollout(gen=3, observed="3", phase="Paused", step=1,
                     pauseConditions=[{"reason": "CanaryPauseStep"}])
    healthy = rollout(gen=3, observed="3", phase="Healthy", step=3)
    docs = {ROLLOUT_RES: [{"type": "ADDED", "object": stale},
                          {"type": "MODIFIED", "object": paused},
                          {"type": "MODIFIED", "object": healthy}]}
    probe = RolloutProbe(kubectl(tmp_path), "demo", "demo",
                         watch_opener=blocking_opener(docs, stop))
    try:
        s = probe.wait_for("Healthy", timeout=5)
        assert s.step == 3 and s.current and s.generation == 3
        s = probe.wait_for(step=1, paused=True, timeout=5)
        assert s.phase == "Paused"
        with pytest.raises(WaitTimeout, match="last seen: phase=Healthy"):
            probe.wait_for("Degraded", timeout=0.5)
    finally:
        stop.set()


# -- recorder ----------------------------------------------------------------------------------
def test_recorder_writes_distinct_normalised_entries(tmp_path: Path) -> None:
    stop = threading.Event()
    r0 = rollout(phase="Progressing", step=0, conditions=[
        {"type": "Progressing", "lastUpdateTime": "2026-01-01T00:00:00Z", "status": "True"},
        {"type": "Available", "lastTransitionTime": "2026-01-01T00:00:00Z", "status": "False"}])
    r1 = json.loads(json.dumps(r0))
    r1["metadata"]["resourceVersion"] = "11"
    r1["status"]["conditions"][0]["lastUpdateTime"] = "2026-01-01T00:00:05Z"  # volatile only
    r2 = rollout(pauseConditions=[{"reason": "CanaryPauseStep",
                                   "startTime": "2026-01-01T00:00:06Z"}])
    r2["metadata"]["annotations"] = {"mockyard.io/time-scale": "0.01"}
    owner = [{"kind": "Rollout", "name": "demo"}]
    rs = {"metadata": {"name": "demo-bbb", "namespace": "demo", "ownerReferences": owner,
                       "labels": {"rollouts-pod-template-hash": "bbb"}},
          "spec": {"replicas": 1}, "status": {"readyReplicas": 1, "availableReplicas": 1}}
    ar = {"metadata": {"name": "demo-bbb-2-1", "namespace": "demo", "ownerReferences": owner},
          "status": {"phase": "Running", "startedAt": "x", "metricResults": [
              {"name": "verdict", "phase": "Running", "count": 1, "successful": 1,
               "measurements": [{"startedAt": "x"}]}]}}
    other = rollout()
    other["metadata"]["name"] = "other"
    docs = {ROLLOUT_RES: [{"type": "ADDED", "object": r0}, {"type": "MODIFIED", "object": r1},
                          {"type": "ADDED", "object": other},
                          {"type": "MODIFIED", "object": r2}],
            RS_RES: [{"type": "ADDED", "object": rs}],
            ANALYSIS_RES: [{"type": "ADDED", "object": ar}]}
    k = kubectl(tmp_path)
    target = Target("main", k, "demo", "demo", "1.8.3")
    rec = RolloutRecorder([target], tmp_path / "out", opener=blocking_opener(docs, stop))
    with rec:
        rec.wait(lambda tls: any(e.get("status", {}).get("pauseConditions")
                                 for e in tls[target].entries)
                 and tls[target].sets and tls[target].runs, timeout=5)
    stop.set()
    doc = load_timeline(tmp_path / "out" / "main.demo.demo.json")
    assert doc["format"] == FORMAT and doc["controller"] == "1.8.3"
    assert doc["time_scale"] == 0.01
    entries = doc["entries"]
    assert [e["seq"] for e in entries] == list(range(len(entries)))
    # r1 differs from r0 only in a volatile field: no entry of its own
    assert sum(1 for e in entries if e["cause"].startswith("rollout MODIFIED")) == 1
    first = entries[0]
    assert [c["type"] for c in first["status"]["conditions"]] == ["Available", "Progressing"]
    assert all("lastUpdateTime" not in c and "lastTransitionTime" not in c
               for e in entries for c in e["status"].get("conditions", []))
    last = entries[-1]
    assert last["spec"]["images"] == ["app:2"] and last["spec"]["steps"] == 3
    assert last["status"]["pauseConditions"] == [{"reason": "CanaryPauseStep"}]
    assert last["replica_sets"] == [{"name": "demo-bbb", "hash": "bbb", "revision": None,
                                     "replicas": 1, "ready": 1, "available": 1,
                                     "scale_down_pending": False}]
    assert last["analysis_runs"][0]["metrics"][0] == {"name": "verdict", "phase": "Running",
                                                      "count": 1, "successful": 1}
    assert all(isinstance(e["t"], float) for e in entries)
    assert len(list(statuses(doc))) == len(entries)


def test_recorder_raw_and_without_times(tmp_path: Path) -> None:
    stop = threading.Event()
    r = rollout(conditions=[{"type": "Progressing", "lastUpdateTime": "T"}])
    docs = {ROLLOUT_RES: [{"type": "ADDED", "object": r}, {"type": "DELETED", "object": r}]}
    target = Target("main", kubectl(tmp_path), "demo", "demo")
    rec = RolloutRecorder([target], None, normalised=False, times=False,
                          opener=blocking_opener(docs, stop)).start()
    rec.wait(lambda tls: len(tls[target].entries) == 2, timeout=5)
    tls = rec.stop()
    stop.set()
    e0, e1 = tls[target].entries
    assert "t" not in e0 and "time" in e0
    assert e0["status"]["conditions"][0]["lastUpdateTime"] == "T"
    assert e1["deleted"] is True
    with pytest.raises(ValueError):
        load_timeline_text(tmp_path, {"format": "other"})


def load_timeline_text(tmp_path: Path, doc: dict) -> Any:
    p = tmp_path / "x.json"
    p.write_text(json.dumps(doc))
    return load_timeline(p)


# -- time scale --------------------------------------------------------------------------------
def test_durations() -> None:
    assert parse_duration("5m") == 300 and parse_duration(30) == 30
    assert parse_duration("1h30m") == 5400 and parse_duration("500ms") == 0.5
    assert parse_duration("30") == 30 and parse_duration("x") is None
    assert parse_duration("") is None and parse_duration("5m x") is None
    assert format_duration(3) == "3s" and format_duration(1.5) == "1500ms"
    assert format_time(0) == "1970-01-01T00:00:00Z"


def test_pause_due_only_for_timed_pauses() -> None:
    start = "2026-01-01T00:00:00Z"
    base = format_time(0)
    assert base
    p = rollout(pauseConditions=[{"reason": "CanaryPauseStep", "startTime": start}])
    due, what = pause_due(p, 0.01) or (None, None)
    assert what == {"reason": "CanaryPauseStep", "duration": 300.0, "started": start, "step": 1}
    assert due is not None and abs(due - (1767225600 + 3.0)) < 0.01
    indefinite = rollout(pause={"pause": {}},
                         pauseConditions=[{"reason": "CanaryPauseStep", "startTime": start}])
    assert pause_due(indefinite, 0.01) is None
    user = rollout(pauseConditions=[{"reason": "CanaryPauseStep", "startTime": start}])
    user["spec"]["paused"] = True
    assert pause_due(user, 0.01) is None
    aborted = rollout(abort=True,
                      pauseConditions=[{"reason": "CanaryPauseStep", "startTime": start}])
    assert pause_due(aborted, 0.01) is None
    two = rollout(pauseConditions=[{"reason": "CanaryPauseStep", "startTime": start},
                                   {"reason": "InconclusiveAnalysisRun", "startTime": start}])
    assert pause_due(two, 0.01) is None
    bg = {"spec": {"strategy": {"blueGreen": {"autoPromotionSeconds": 600}}},
          "status": {"pauseConditions": [{"reason": "BlueGreenPause", "startTime": start}]}}
    assert pause_due(bg, 0.1)[1]["reason"] == "BlueGreenPause"  # type: ignore[index]


def test_scaled_metrics_keep_originals() -> None:
    metrics, original = scaled_metrics([
        {"name": "a", "interval": "5m", "initialDelay": "1m", "count": 3},
        {"name": "b", "interval": "10s"}, {"name": "c"}], 0.01)
    assert metrics[0] == {"name": "a", "interval": "3s", "initialDelay": "600ms", "count": 3}
    assert metrics[1]["interval"] == "1s"  # at least 1 s
    assert metrics[2] == {"name": "c"}
    assert original == {"a": {"interval": "5m", "initialDelay": "1m"}, "b": {"interval": "10s"}}


def _event(k: Kubectl, res: str, obj: dict, typ: str = "MODIFIED") -> WatchEvent:
    return WatchEvent(WatchSpec("main", k, res), typ, obj, time.time())


def test_accelerator_skips_timed_pause_after_scaled_duration(tmp_path: Path) -> None:
    runner = FakeRunner()
    k = kubectl(tmp_path, runner)
    now = [1767225600.0 + 2.0]
    actions: list[dict] = []
    acc = RolloutAccelerator([Cluster("main", k)], 1.0, on_action=actions.append,
                             clock=lambda: now[0])
    acc.scale = 0.01
    p = rollout(rv="42", pauseConditions=[{"reason": "CanaryPauseStep",
                                           "startTime": "2026-01-01T00:00:00Z"}])
    acc.handle(_event(k, ROLLOUT_RES, p))
    acc.tick()
    assert not runner.commands("patch")  # 2 s < 3 s
    now[0] += 1.5
    acc.tick()
    status_patch, mark = runner.commands("patch")
    assert "--subresource" in status_patch
    # the pause condition is backdated so the controller sees a real expiry
    assert json.loads(status_patch[-1]) == {"metadata": {"resourceVersion": "42"}, "status": {
        "pauseConditions": [{"reason": "CanaryPauseStep", "startTime": format_time(
            1767225600.0 + 3.5 - 300 - 1)}]}}
    assert json.loads(mark[-1]) == {"metadata": {"annotations": {
        "mockyard.io/time-scale": "0.01"}}}
    assert actions[0]["action"] == "pause_skipped" and actions[0]["step"] == 1
    assert actions[0]["after"] == 3.5 and acc.actions_for("main", "demo", "demo")
    acc.tick()
    assert len(runner.commands("patch")) == 2  # not again
    # the backdated condition comes back before the controller acts: nothing more to do
    moved = json.loads(status_patch[-1])["status"]["pauseConditions"]
    acc.handle(_event(k, ROLLOUT_RES, rollout(rv="43", pauseConditions=moved)))
    acc.tick()
    assert len(runner.commands("patch")) == 2


def test_accelerator_at_scale_one_does_nothing(tmp_path: Path) -> None:
    runner = FakeRunner()
    k = kubectl(tmp_path, runner)
    acc = RolloutAccelerator([Cluster("main", k)], 1.0, clock=lambda: 1e10)
    p = rollout(pauseConditions=[{"reason": "CanaryPauseStep",
                                  "startTime": "2026-01-01T00:00:00Z"}])
    acc.handle(_event(k, ROLLOUT_RES, p))
    acc.handle(_event(k, ANALYSIS_RES, {"metadata": {"name": "r", "namespace": "demo"},
                                        "spec": {"metrics": [{"name": "a", "interval": "5m"}]}}))
    acc.tick()
    assert runner.commands("patch") == []
    with pytest.raises(ValueError):
        acc.scale = 2


def test_accelerator_conflict_is_retried_from_a_fresh_read(tmp_path: Path) -> None:
    runner = FakeRunner()
    k = kubectl(tmp_path, runner)
    runner.on("patch", "--subresource", "status", rc=1,
              stderr="Operation cannot be fulfilled: the object has been modified")
    fresh = rollout(rv="43", pauseConditions=[{"reason": "CanaryPauseStep",
                                               "startTime": "2026-01-01T00:00:00Z"}])
    runner.on("get", ROLLOUT_RES, stdout=fresh)
    acc = RolloutAccelerator([Cluster("main", k)], 0.01, clock=lambda: 1767225600.0 + 10)
    acc.handle(_event(k, ROLLOUT_RES, rollout(rv="42", pauseConditions=fresh["status"][
        "pauseConditions"])))
    acc.tick()
    assert acc.actions == [] and acc.rollouts[("main", "demo", "demo")] == fresh


LOST = {"type": "ERROR", "object": {
    "metadata": {}, "status": "Failure", "code": 500, "reason": "InternalError",
    "message": 'an error on the server ("unable to decode an event from the watch stream: '
               'http2: client connection lost") has prevented the request from succeeding'}}


def test_feed_keeps_watch_errors_out_of_the_queue(tmp_path: Path) -> None:
    """kubectl's last words when the API server stops answering (captured from a paused Kind
    node, kubectl 1.37): a Status in an ERROR event, then exit 0."""
    runs = []

    def opener(s: WatchSpec):
        runs.append(1)
        if len(runs) == 1:
            yield LOST
        else:
            yield {"type": "ADDED", "object": {"metadata": {"name": "after"}}}
            time.sleep(5)

    feed = Feed([WatchSpec("main", kubectl(tmp_path), ROLLOUT_RES)], opener=opener,
                restart_delay=0.01).start()
    ev = feed.get(2)
    feed.stop()
    assert ev is not None and ev.object["metadata"]["name"] == "after"
    assert feed.errors and "client connection lost" in feed.errors[0]


def test_accelerator_survives_an_unreachable_cluster(tmp_path: Path) -> None:
    """N4: after `unreachable()` the time scale stopped for the whole session. The watch's
    ERROR Status (status: "Failure", a string) was taken for a Rollout and `pause_due` raised
    outside the loop's try: the accelerator thread died. Now the loop goes on, and the relist
    after the outage brings the Rollout that changed meanwhile."""
    runner = FakeRunner()
    k = kubectl(tmp_path, runner)
    now = time.time()
    paused = rollout(rv="50", pauseConditions=[{"reason": "CanaryPauseStep",
                                                "startTime": format_time(now - 5)}])
    runs: dict[str, int] = {}

    def opener(s: WatchSpec):
        runs[s.resource] = runs.get(s.resource, 0) + 1
        if runs[s.resource] == 1:
            yield LOST  # the outage: kubectl prints it and exits
            return
        if s.resource == ROLLOUT_RES:
            yield {"type": "ADDED", "object": paused}  # the relist after it
        time.sleep(5)

    acc = RolloutAccelerator([Cluster("main", k)], 0.01, opener=opener)
    acc.feed.restart_delay = 0.05
    with acc:
        deadline = time.monotonic() + 5
        while not acc.actions and time.monotonic() < deadline:
            time.sleep(0.05)
    assert [a["action"] for a in acc.actions] == ["pause_skipped"], acc.errors
    assert runner.commands("patch", "--subresource", "status")


def test_accelerator_retries_a_pause_the_api_server_did_not_answer(tmp_path: Path) -> None:
    runner = FakeRunner()
    k = kubectl(tmp_path, runner)
    runner.on("patch", "--subresource", "status", rc=1,
              stderr="Unable to connect to the server: net/http: TLS handshake timeout")
    now = [1767225600.0 + 10]
    acc = RolloutAccelerator([Cluster("main", k)], 0.01, clock=lambda: now[0])
    p = rollout(rv="42", pauseConditions=[{"reason": "CanaryPauseStep",
                                           "startTime": "2026-01-01T00:00:00Z"}])
    acc.handle(_event(k, ROLLOUT_RES, p))
    acc.tick()
    assert acc.actions == [] and ("main", "demo", "demo") in acc.rollouts  # state kept
    assert "TLS handshake timeout" in acc.errors[-1]
    acc.tick()
    assert len(runner.commands("patch")) == 1  # not at once again
    runner.rules.clear()  # the API server is back
    now[0] += 2.5
    acc.tick()
    assert [a["action"] for a in acc.actions] == ["pause_skipped"]
    # a Rollout created again under the same name is marked again
    acc.handle(_event(k, ROLLOUT_RES, {**p, "metadata": {**p["metadata"], "uid": "u2"}}))
    acc.tick()
    marks = [c for c in runner.commands("patch") if "--subresource" not in c]
    assert len(marks) == 2


def test_accelerator_scales_analysis_and_scale_down_deadline(tmp_path: Path) -> None:
    runner = FakeRunner()
    k = kubectl(tmp_path, runner)
    now = 1767225600.0
    acc = RolloutAccelerator([Cluster("main", k)], 0.1, clock=lambda: now)
    owner = [{"kind": "Rollout", "name": "demo"}]
    run = {"metadata": {"name": "demo-bbb-2-1", "namespace": "demo", "uid": "r1",
                        "resourceVersion": "7", "ownerReferences": owner},
           "spec": {"metrics": [{"name": "a", "interval": "1m", "count": 3}]},
           "status": {"phase": "Running"}}
    acc.handle(_event(k, ANALYSIS_RES, run, "ADDED"))
    acc.handle(_event(k, ANALYSIS_RES, run))  # once per run
    patch = json.loads(runner.commands("patch", "analysisruns.argoproj.io")[0][-1])
    assert len(runner.commands("patch", "analysisruns.argoproj.io")) == 1
    assert patch["spec"]["metrics"] == [{"name": "a", "interval": "6s", "count": 3}]
    assert json.loads(patch["metadata"]["annotations"][ORIGINAL_ANNOTATION]) == {
        "a": {"interval": "1m"}}
    assert patch["metadata"]["resourceVersion"] == "7"
    finished = {**run, "metadata": {**run["metadata"], "uid": "r2"},
                "status": {"phase": "Successful"}}
    acc.handle(_event(k, ANALYSIS_RES, finished))
    assert len(runner.commands("patch", "analysisruns.argoproj.io")) == 1
    rs = {"metadata": {"name": "demo-aaa", "namespace": "demo", "uid": "s1",
                       "ownerReferences": owner, "annotations": {
                           "scale-down-deadline": format_time(now + 30)}}}
    acc.handle(_event(k, RS_RES, rs))
    rs_patch = json.loads(runner.commands("patch", "replicasets.apps")[0][-1])
    ann = rs_patch["metadata"]["annotations"]
    assert ann["scale-down-deadline"] == format_time(now + 3)
    assert ann["mockyard.io/time-scale-original-deadline"] == format_time(now + 30)
    assert [a["action"] for a in acc.actions] == ["analysis_scaled", "scale_down_delay_scaled"]


# -- analysis-verdict mock ---------------------------------------------------------------------
def test_verdict_mock_passes_mock_check(tmp_path: Path, capsys: pytest.CaptureFixture[str]
                                        ) -> None:
    from mockyard.cluster.rollout_verdict import write_verdict_mock
    from mockyard.mocks.cli import main as mock_main

    dest = write_verdict_mock(tmp_path / "mocks")
    assert sorted(p.name for p in dest.iterdir()) == [
        "analysistemplate.yaml", "mock.py", "mock.yaml", "test_mock.py"]
    with pytest.raises(MockyardError, match="not empty"):
        write_verdict_mock(tmp_path / "mocks")
    capsys.readouterr()
    code = mock_main(["check", "--dir", str(tmp_path / "mocks"), "--json"])
    result = json.loads(capsys.readouterr().out)
    assert code == 0 and result["ok"], result
    [m] = result["mocks"]
    assert m["tests"]["passed"] == 6 and not m["tests"]["failed"]
    # the test levers (`source: test`) count as used and have no call site to find
    assert not [i for i in m["issues"] if i["code"] in ("unused_route", "call_site_missing")]
    other = write_verdict_mock(tmp_path / "m2", "verdicts")
    assert "http://verdicts/verdict/" in (other / "analysistemplate.yaml").read_text()
    assert 'Mock("verdicts"' in (other / "mock.py").read_text()


def test_verdict_values_follow_the_users_conditions() -> None:
    """F7/N6: `pass` answered 1, which fails an error-rate template's `result[0] < 0.02`."""
    from mockyard.cluster.rollout_verdict import template_values, values_for

    assert values_for("result[0] < 0.02", None) == {"pass": 0.0, "fail": 1.0}
    assert values_for("result == 1", "result == 0") == {"pass": 1.0, "fail": 0.0,
                                                        "inconclusive": 0.5}
    v = values_for("asFloat(result) >= 0.95", "result[0] < 0.9")
    assert v["pass"] >= 0.95 and v["fail"] < 0.9 and 0.9 <= v["inconclusive"] < 0.95
    v = values_for("len(result) > 0 && result[0] <= 500", None)
    assert v["pass"] <= 500 < v["fail"] and "inconclusive" not in v
    assert values_for(None, "result[0] > 5") == {"pass": 0.0, "fail": 10.0}
    with pytest.raises(ValueError, match="give the values"):
        values_for("result[0] < 0.02 || isNaN(result[0])", None)
    tpl = """\
apiVersion: argoproj.io/v1alpha1
kind: AnalysisTemplate
metadata: {name: error-rate}
spec:
  metrics:
    - name: error-rate
      successCondition: result[0] < 0.02
      provider: {prometheus: {address: "http://prometheus-operated.monitoring.svc:9090"}}
"""
    assert template_values(tpl) == {"pass": 0.0, "fail": 1.0}
    with pytest.raises(ValueError, match="named 'latency'"):
        template_values(tpl, "latency")


def test_yard_verdict_values_puts_the_values(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from mockyard.testing.rollouts import Rollouts

    sent = []
    yard = SimpleNamespace(mocks=SimpleNamespace(url=lambda m, p: f"http://{m}{p}"))
    r = Rollouts(yard)  # type: ignore[arg-type]
    monkeypatch.setattr(Rollouts, "_call", staticmethod(lambda *a: sent.append(a) or {}))
    r.verdict_values({"successCondition": "result[0] < 0.02"})
    r.verdict_values(values={"pass": 3, "fail": 9}, key="eu")
    assert sent == [("PUT", "http://analysis-verdict/values/default", {"pass": 0.0, "fail": 1.0}),
                    ("PUT", "http://analysis-verdict/values/eu", {"pass": 3, "fail": 9})]
    with pytest.raises(ValueError):
        r.verdict_values()


# -- CLI ---------------------------------------------------------------------------------------
def test_cli_parses_rollouts_commands(tmp_path: Path) -> None:
    from mockyard.cli.app import EXTENSIONS, build_parser

    assert "rollouts" in EXTENSIONS
    args = build_parser(["rollouts"]).parse_args(
        ["rollouts", "promote", "main/demo/demo", "--full"])
    assert args.action == "promote" and args.full and args.rollout == "main/demo/demo"
    args = build_parser(["rollouts"]).parse_args(
        ["rollouts", "record", "a/b/c", "b/c", "--until", "Healthy", "--no-times"])
    assert args.rollouts == ["a/b/c", "b/c"] and args.until == "Healthy" and args.no_times
    args = build_parser(["rollouts"]).parse_args(["rollouts", "time-scale", "0.01"])
    assert args.scale == 0.01


def test_cli_resolve_refs() -> None:
    from mockyard.cluster.rollouts_cli import resolve

    class H:
        def __init__(self, key: str, comps: tuple[str, ...]) -> None:
            self.key, self.components = key, comps

    class Env:
        clusters = {"hub": H("hub", ()), "a": H("a", ("argo-rollouts",))}

        def cluster(self, key: str) -> H:
            return self.clusters[key]

    env = Env()
    assert resolve(env, "a/ns/n")[1:] == ("ns", "n")
    assert resolve(env, "ns/n")[0].key == "a"
    env.clusters["b"] = H("b", ("argo-rollouts",))
    with pytest.raises(MockyardError, match="say which cluster"):
        resolve(env, "ns/n")
    with pytest.raises(MockyardError):
        resolve(env, "n")


def test_cli_verdict_mock(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from mockyard.cli.app import main

    assert main(["rollouts", "verdict-mock", str(tmp_path / "mocks")]) == 0
    assert "expose_to_targets" in capsys.readouterr().out
    assert main(["rollouts", "verdict-mock", str(tmp_path / "mocks")]) == 1


def test_topology_rollouts_time_scale() -> None:
    from pydantic import ValidationError

    from mockyard.cluster.topology import Topology

    base = {"schema": 1, "name": "x", "clusters": {"m": {"profile": "modern",
                                                         "roles": ["hub", "target"]}}}
    assert Topology.model_validate(base).rollouts.time_scale == 1.0
    t = Topology.model_validate({**base, "rollouts": {"time_scale": 0.01}})
    assert t.rollouts.time_scale == 0.01
    for bad in (0, 2, -1):
        with pytest.raises(ValidationError):
            Topology.model_validate({**base, "rollouts": {"time_scale": bad}})
