"""The inner test module of tests/live/test_live_rollouts_fixes.py (copied into a temporary
project and run there on the cluster backend)."""

from __future__ import annotations

import json
import time
from typing import Any

import httpx

IMAGE = "docker.io/library/python:3.12-alpine"
QUERY = ("import json, urllib.request; print(urllib.request.urlopen("
         "'http://prometheus-operated.monitoring.svc:9090/api/v1/query?query=up', "
         "timeout=10).read().decode())")


def manifests(ns: str, rev: str) -> list[dict[str, Any]]:
    labels = {"app": "demo"}
    container = {"name": "web", "image": IMAGE, "command": ["python3", "-m", "http.server"],
                 "env": [{"name": "REV", "value": rev}],
                 "readinessProbe": {"tcpSocket": {"port": 8000}, "periodSeconds": 1}}
    steps = [{"setWeight": 50}, {"pause": {"duration": "5m"}}, {"setWeight": 100}]
    return [
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns}},
        {"apiVersion": "argoproj.io/v1alpha1", "kind": "Rollout",
         "metadata": {"name": "demo", "namespace": ns},
         "spec": {"replicas": 2, "selector": {"matchLabels": labels},
                  "template": {"metadata": {"labels": labels},
                               "spec": {"terminationGracePeriodSeconds": 0,
                                        "containers": [container]}},
                  "strategy": {"canary": {"steps": steps}}}},
    ]


def _query_from(cluster: Any, name: str) -> dict[str, Any]:
    out = cluster.kubectl("run", name, "-n", "default", "--rm", "-i", "--restart=Never",
                          "--quiet", f"--image={IMAGE}", "--", "python3", "-c", QUERY)
    return json.loads(out.strip().splitlines()[-1])


def test_mock_answers_on_its_claimed_port(yard: Any) -> None:
    yard.rollouts.verdict_values({"successCondition": "result[0] < 0.02"})
    for key in ("hub", "edge"):
        body = _query_from(yard.cluster(key), f"q-{key}")
        assert body["status"] == "success", body
        assert body["data"]["result"][0]["value"][1] == "0.0"  # pass under `< 0.02`
    calls = yard.mocks.service("analysis-verdict").requests(path="/api/v1/query")
    assert len(calls) == 2, calls


def test_time_scale_after_unreachable(yard: Any) -> None:
    edge = yard.cluster("edge")
    ns = "unreach"
    edge.apply(manifests(ns, "1"))
    ro = edge.rollout("demo", namespace=ns)
    ro.wait_for("Healthy", timeout=300)
    with edge.unreachable():
        time.sleep(70)  # longer than kubectl's watch health check (about 45 s)
    start = time.monotonic()
    edge.apply(manifests(ns, "2"))
    ro.wait_for("Healthy", timeout=150,
                predicate=lambda st: st.canary is None and len(st.replica_sets) >= 1)
    took = time.monotonic() - start
    actions = [a for a in yard.rollouts.actions if a["namespace"] == ns]
    print("after unreachable:", round(took, 1), "s;", actions)
    assert any(a["action"] == "pause_skipped" for a in actions), actions
    assert took < 120, took
    raw = ro.raw()
    assert raw["metadata"]["annotations"]["mockyard.io/time-scale"] == "0.01"
    edge.delete(manifests(ns, "1")[:1])


def test_app_after_scaling_to_zero_and_back(yard: Any) -> None:
    assert yard.app.get("/").status_code == 200
    hub = yard.cluster("hub")
    hub.kubectl("-n", "web", "scale", "deployment/web", "--replicas=0")
    hub.kubectl("-n", "web", "wait", "--for=delete", "pod", "-l", "app=web", "--timeout=60s")
    time.sleep(3)  # the old kubectl port-forward notices the pod is gone
    hub.kubectl("-n", "web", "scale", "deployment/web", "--replicas=1")
    hub.kubectl("-n", "web", "rollout", "status", "deployment/web", "--timeout=120s")
    try:
        status = yard.app.get("/").status_code
    except httpx.HTTPError as exc:  # before the fix: ConnectError (Connection refused)
        raise AssertionError(f"yard.app after scale 0 -> 1: {exc!r}") from exc
    assert status == 200
