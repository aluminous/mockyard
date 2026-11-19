"""The inner test module of tests/live/test_live_rollouts_tools.py (copied into a temporary
project and run there on the cluster backend): `yard.rollouts` against the real controller."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from mockyard.cluster.rollout_record import load_timeline

OUT = Path(os.environ.get("ROLLOUT_TIMELINES", "timelines"))
IMAGE = "docker.io/library/python:3.12-alpine"
TEMPLATES = Path(__file__).parent / "mocks" / "analysis-verdict" / "analysistemplate.yaml"


def manifests(ns: str, rev: str, steps: list[dict[str, Any]], *,
              probe: dict[str, Any] | None = None, extra: dict[str, Any] | None = None
              ) -> list[dict[str, Any]]:
    labels = {"app": "demo"}
    container = {"name": "web", "image": IMAGE,
                 "command": ["python3", "-m", "http.server", "8000"],
                 "env": [{"name": "REV", "value": rev}], "ports": [{"containerPort": 8000}],
                 "readinessProbe": probe or {"tcpSocket": {"port": 8000}, "periodSeconds": 1}}
    return [
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns}},
        {"apiVersion": "argoproj.io/v1alpha1", "kind": "Rollout",
         "metadata": {"name": "demo", "namespace": ns},
         "spec": {"replicas": 2, "revisionHistoryLimit": 3,
                  "selector": {"matchLabels": labels},
                  "template": {"metadata": {"labels": labels},
                               "spec": {"terminationGracePeriodSeconds": 0,
                                        "containers": [container]}},
                  "strategy": {"canary": {"steps": steps, **(extra or {})}}}},
    ]


def templates(ns: str) -> list[dict[str, Any]]:
    docs = [d for d in yaml.safe_load_all(TEMPLATES.read_text()) if d]
    for d in docs:
        d["metadata"]["namespace"] = ns
    return docs


def deploy_v1(c: Any, ns: str, steps: list[dict[str, Any]], **kw: Any) -> Any:
    c.apply(manifests(ns, "1", steps, **kw))
    ro = c.rollout("demo", namespace=ns)
    ro.wait_for("Healthy", timeout=300)
    return ro


@pytest.fixture
def main(yard: Any) -> Any:
    return yard.cluster("main")


def test_drive_and_record(yard: Any, main: Any) -> None:
    ns = "drive"
    steps = [{"setWeight": 50}, {"pause": {}}, {"setWeight": 100}]
    ro = deploy_v1(main, ns, steps)
    with yard.rollouts.record(f"main/{ns}/demo", out=OUT) as rec:
        main.apply(manifests(ns, "2", steps))
        s = ro.wait_for("Paused", step=1, timeout=180)
        assert s.paused and s.current
        sent = ro.promote()
        assert sent["status"] == {"status": {"pauseConditions": None}}
        ro.wait_for("Healthy", step=3, timeout=180)
        main.apply(manifests(ns, "3", steps))
        ro.wait_for("Paused", step=1, timeout=180)
        ro.abort()
        s = ro.wait_for("Degraded", aborted=True, timeout=180)
        assert "RolloutAborted" in s.message
        ro.retry()
        ro.wait_for("Paused", step=1, aborted=False, timeout=180)
        ro.promote(full=True)
        ro.wait_for("Healthy", timeout=180,
                    predicate=lambda st: st.canary is None and st.stable is not None)
        rev = ro.undo()
        assert rev == 2
        ro.wait_for("Paused", step=1, timeout=180)
        ro.promote(full=True)
        final = ro.wait_for("Healthy", timeout=180)
        assert final.step == 3
    doc = load_timeline(OUT / f"main.{ns}.demo.json")
    phases = [e["status"].get("phase") for e in doc["entries"] if "status" in e]
    for want in ("Progressing", "Paused", "Degraded", "Healthy"):
        assert want in phases, phases
    assert doc["time_scale"] == 1
    assert doc["controller"] == os.environ.get("ROLLOUTS_CONTROLLER", "1.8.3")
    assert any(e["status"].get("abort") for e in doc["entries"])
    assert not any("lastUpdateTime" in json.dumps(e) for e in doc["entries"])
    images = {e["spec"]["images"][0] for e in doc["entries"]}
    assert images == {IMAGE}
    assert len(rec.timelines) == 1
    main.delete(manifests(ns, "1", steps)[:1])


def test_forced_analysis_verdicts(yard: Any, main: Any) -> None:
    ns = "analysis"
    main.apply([{"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns}}])
    main.apply(templates(ns))
    steps = [{"setWeight": 50},
             {"analysis": {"templates": [{"templateName": "mockyard-verdict"}],
                           "args": [{"name": "key", "value": "demo"}]}},
             {"setWeight": 100}]
    ro = deploy_v1(main, ns, steps)
    with yard.rollouts.record(f"main/{ns}/demo", out=OUT):
        yard.rollouts.verdict("demo", "fail")
        main.apply(manifests(ns, "2", steps))
        s = ro.wait_for("Degraded", aborted=True, timeout=180)
        assert "Failed" in s.message or "failed" in s.message.lower(), s.message
        yard.rollouts.verdict("demo", "inconclusive")
        ro.retry()
        s = ro.wait_for(paused=True, aborted=False, timeout=180,
                        predicate=lambda st: st.phase == "Paused")
        raw = ro.raw()
        reasons = [c["reason"] for c in raw["status"].get("pauseConditions") or []]
        assert reasons == ["InconclusiveAnalysisRun"], raw["status"]
        yard.rollouts.verdict("demo", "pass")
        ro.promote()
        ro.wait_for("Healthy", timeout=180)
    doc = load_timeline(OUT / f"main.{ns}.demo.json")
    run_phases = {r["phase"] for e in doc["entries"] for r in e["analysis_runs"]}
    assert {"Failed", "Inconclusive"} <= run_phases, run_phases
    # the Prometheus-shaped template: Argo POSTs the query; a raw value decides
    steps_p = [{"setWeight": 50},
               {"analysis": {"templates": [{"templateName": "mockyard-verdict-prometheus"}],
                             "args": [{"name": "key", "value": "prom"}]}},
               {"setWeight": 100}]
    yard.rollouts.verdict("prom", value=0)
    main.apply(manifests(ns, "3", steps_p))
    ro.wait_for("Degraded", aborted=True, timeout=180)
    calls = yard.mocks.service("analysis-verdict").requests(path="/api/v1/query")
    assert calls and {c.method for c in calls} == {"POST"}, [c.method for c in calls]
    main.delete(manifests(ns, "1", steps)[:1])


def test_unready_canary_pods(yard: Any, main: Any) -> None:
    ns = "pods"
    steps = [{"setWeight": 50}, {"pause": {}}, {"setWeight": 100}]
    probe = {"httpGet": {"path": "/", "port": 8000}, "periodSeconds": 1, "failureThreshold": 1}
    ro = deploy_v1(main, ns, steps, probe=probe)
    main.apply(manifests(ns, "2", steps, probe=probe))
    ro.wait_for("Paused", step=1, timeout=180)
    pods = ro.set_pods_ready(False, timeout=60)
    assert len(pods) == 1
    s = ro.wait_for(predicate=lambda st: st.canary is not None and st.canary.ready == 0,
                    timeout=60)
    assert s.stable is not None and s.stable.ready >= 1  # only the canary is affected
    ro.set_pods_ready(True, timeout=60)
    ro.wait_for(predicate=lambda st: st.canary is not None and st.canary.ready == 1,
                timeout=60)
    out = main.kubectl("get", "pods", "-n", ns, "-o", "json")
    assert all(p["status"]["containerStatuses"][0]["restartCount"] == 0
               for p in json.loads(out)["items"])
    main.delete(manifests(ns, "1", steps)[:1])


def _timed(ns: str, pause: str) -> list[dict[str, Any]]:
    return [{"setWeight": 50}, {"pause": {"duration": pause}}, {"setWeight": 100}]


def test_time_scale_runs_a_5_minute_pause_in_seconds(yard: Any, main: Any) -> None:
    ns = "timed"
    main.apply([{"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns}}])
    slow = templates(ns)
    for t in slow:  # an analysis every minute: scaled to 0.6 s, so at least 1 s
        t["spec"]["metrics"][0]["interval"] = "1m"
    main.apply(slow)
    steps = _timed(ns, "5m") + [
        {"analysis": {"templates": [{"templateName": "mockyard-verdict"}],
                      "args": [{"name": "key", "value": "timed"}]}}]
    ro = deploy_v1(main, ns, steps)
    with yard.rollouts.scaled(0.01):
        with yard.rollouts.record(f"main/{ns}/demo", out=OUT):
            start = time.monotonic()
            main.apply(manifests(ns, "2", steps))
            ro.wait_for("Healthy", timeout=120,
                        predicate=lambda st: st.canary is None and len(st.replica_sets) >= 1)
            took = time.monotonic() - start
    assert took < 90, took
    actions = [a["action"] for a in yard.rollouts.actions if a["namespace"] == ns]
    assert "pause_skipped" in actions, yard.rollouts.actions
    assert "analysis_scaled" in actions, yard.rollouts.actions
    ev = yard.events.wait_for(kind="rollouts.time_scale.pause_skipped",
                              where={"namespace": ns}, timeout=10)
    assert ev.data["duration"] == 300 and ev.data["after"] < 30
    doc = load_timeline(OUT / f"main.{ns}.demo.json")
    assert doc["time_scale"] == 0.01 and doc["time_scale_actions"]
    raw = ro.raw()
    assert raw["metadata"]["annotations"]["mockyard.io/time-scale"] == "0.01"
    # the spec the tool under test applied is untouched
    assert raw["spec"]["strategy"]["canary"]["steps"][1] == {"pause": {"duration": "5m"}}
    assert yard.rollouts.time_scale == 1.0  # back after the block
    main.delete([{"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns}}])


def test_skipped_pause_has_the_same_status_sequence_as_an_expired_one(yard: Any,
                                                                       main: Any) -> None:
    seqs = {}
    for ns, scale in (("expire", 1.0), ("skip", 0.1)):
        steps = _timed(ns, "20s")
        ro = deploy_v1(main, ns, steps)
        with yard.rollouts.scaled(scale), \
                yard.rollouts.record(f"main/{ns}/demo", out=OUT, times=False) as rec:
            main.apply(manifests(ns, "2", steps))
            ro.wait_for("Healthy", step=3, timeout=120,
                        predicate=lambda st: st.canary is None)
            time.sleep(2)
        tl = rec.timelines[next(iter(rec.timelines))]
        seqs[ns] = [(e["status"].get("phase"), e["status"].get("currentStepIndex"),
                     bool(e["status"].get("pauseConditions")),
                     bool(e["status"].get("controllerPause")))
                    for e in tl.entries if "status" in e]
        main.delete(manifests(ns, "1", steps)[:1])

    def collapse(seq: list[Any]) -> list[Any]:
        return [x for i, x in enumerate(seq) if i == 0 or seq[i - 1] != x]

    print(json.dumps(seqs, indent=1))
    assert collapse(seqs["expire"]) == collapse(seqs["skip"])
