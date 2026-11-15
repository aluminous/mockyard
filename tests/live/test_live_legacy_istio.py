"""M10: Istio 1.10.6 on the legacy profile, three clusters, environment `m10-istio`.

Hub plus two targets on Kubernetes 1.21.14 with Argo Rollouts 1.4.1 and Istio 1.10.6. On this
arm64 machine istiod runs the published arm64 pilot image the profile pins
(`istio.native_pilot.image`) and the ingress gateway is the selector-compatible placeholder;
on amd64 the official images run
(docs/legacy.md). A canary Rollout with Istio traffic routing shows VirtualService weights
50/50 at the pause and 100/0 when Healthy in both targets; istiod's validation webhook is
real; no node pulled an image; nothing tried to leave the environment.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from live_support import (
    EXAMPLES,
    PY_IMAGE,
    REPO,
    leftovers,
    parallel,
    undeclared_by_cluster,
    vm_memory_mib,
)

from mockyard.cluster import ClusterHandle, Environment
from mockyard.cluster.components.istio import LEGACY_1_10, plan
from mockyard.cluster.rollout import RolloutState
from mockyard.core.errors import CommandError

pytestmark = [pytest.mark.live, pytest.mark.timeout(2400)]

ENV = os.environ.get("MOCKYARD_M10_ISTIO_ENV", "m10-istio")
TOPOLOGY_DIR = REPO / ".mockyard" / "m10-topologies"
PROFILE = os.environ.get("MOCKYARD_M10_LEGACY_PROFILE", "legacy")
"""`legacy`, or a profile file whose `istio.native_pilot.image` names another pilot image (a
mirror, or one built from cloud-backports)."""


def legacy_topology(name: str = "legacy-istio") -> Path:
    """Three legacy clusters, Istio + Argo Rollouts on the targets (the role defaults)."""
    TOPOLOGY_DIR.mkdir(parents=True, exist_ok=True)
    (TOPOLOGY_DIR / "setup").mkdir(exist_ok=True)
    shutil.copy(EXAMPLES / "setup" / "rollouts-notifications.yaml", TOPOLOGY_DIR / "setup")
    topo = {
        "schema": 1,
        "name": "legacy-istio",
        "clusters": {
            "hub": {"profile": PROFILE, "roles": ["hub"]},
            "target-a": {"profile": PROFILE, "roles": ["target"]},
            "target-b": {"profile": PROFILE, "roles": ["target"]},
        },
        "kubeconfigs": [{"namespace": "app", "secret": "target-kubeconfig",
                         "contexts": {"target-a": "target-a", "target-b": "target-b"}}],
        "images": [PY_IMAGE],
        "egress": {"mode": "report"},
    }
    path = TOPOLOGY_DIR / f"{name}.yaml"
    path.write_text(yaml.safe_dump(topo, sort_keys=False))
    return path


def canary(rev: str, namespace: str = "demo") -> list[dict[str, Any]]:
    """A 2-replica canary Rollout with Istio traffic routing. The VirtualService uses
    networking.istio.io/v1beta1: served by Istio 1.10 (v1alpha3, v1beta1) and 1.25 alike."""
    labels = {"app": "demo"}

    def svc(n: str) -> dict[str, Any]:
        return {"apiVersion": "v1", "kind": "Service",
                "metadata": {"name": n, "namespace": namespace},
                "spec": {"selector": labels,
                         "ports": [{"name": "http", "port": 80, "targetPort": 8000}]}}

    return [
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace}},
        svc("demo-stable"),
        svc("demo-canary"),
        {"apiVersion": "networking.istio.io/v1beta1", "kind": "VirtualService",
         "metadata": {"name": "demo", "namespace": namespace},
         "spec": {"hosts": ["demo.corp.test"], "gateways": ["istio-ingress/mockyard-gateway"],
                  "http": [{"name": "primary", "route": [
                      {"destination": {"host": "demo-stable"}, "weight": 100},
                      {"destination": {"host": "demo-canary"}, "weight": 0}]}]}},
        {"apiVersion": "argoproj.io/v1alpha1", "kind": "Rollout",
         "metadata": {"name": "demo", "namespace": namespace},
         "spec": {
             "replicas": 2, "revisionHistoryLimit": 2,
             "selector": {"matchLabels": labels},
             "template": {"metadata": {"labels": labels}, "spec": {
                 "terminationGracePeriodSeconds": 1,
                 "containers": [{"name": "web", "image": PY_IMAGE,
                                 "imagePullPolicy": "IfNotPresent",
                                 "command": ["python3", "-m", "http.server", "8000"],
                                 "env": [{"name": "REV", "value": rev}],
                                 "ports": [{"containerPort": 8000}],
                                 "readinessProbe": {"tcpSocket": {"port": 8000},
                                                    "periodSeconds": 2}}]}},
             "strategy": {"canary": {
                 "stableService": "demo-stable", "canaryService": "demo-canary",
                 "trafficRouting": {"istio": {"virtualService": {"name": "demo",
                                                                 "routes": ["primary"]}}},
                 "steps": [{"setWeight": 50}, {"pause": {}}, {"setWeight": 100}]}}}},
    ]


def run_canary(h: ClusterHandle) -> tuple[RolloutState, RolloutState]:
    h.apply(canary("1"))
    ro = h.rollout("demo", namespace="demo")
    first = ro.wait_phase("Healthy", timeout=300)
    assert first.weights == {"demo/primary": {"stable": 100, "canary": 0}}, first
    h.apply(canary("2"))
    paused = ro.wait(lambda s: s.paused and s.phase == "Paused" and s.canary is not None
                     and s.weights.get("demo/primary", {}).get("canary") == 50,
                     what="paused at 50% with the VirtualService at 50/50", timeout=300)
    ro.promote()
    final = ro.wait(lambda s: s.phase == "Healthy" and s.stable is not None and s.canary is None
                    and s.weights.get("demo/primary") == {"stable": 100, "canary": 0},
                    what="Healthy at 100/0", timeout=300)
    return paused, final


@pytest.fixture(scope="module")
def env() -> Iterator[Environment]:
    e = Environment.load(legacy_topology(), workspace=REPO, name=ENV)
    e.down(purge=True)
    try:
        before = vm_memory_mib()
        t0 = time.monotonic()
        result = e.up()
        print(f"\n[m10 {ENV}] up {result.seconds:.1f}s (wall {time.monotonic() - t0:.1f}s); "
              f"VM memory before {before} MiB, after {vm_memory_mib()} MiB")
        assert result.created
        yield e
    finally:
        e.down(purge=True)


def test_istio_1_10_with_the_platform_decision(env: Environment) -> None:
    platform = env.node_platform()
    targets = [env.cluster("target-a"), env.cluster("target-b")]
    for h in targets:
        assert h.profile.name.startswith("legacy")
        assert set(h.components) == {"istio", "argo-rollouts"}
        version = h.kubectl.run("version", "-o", "json").json()["serverVersion"]["gitVersion"]
        assert version.startswith("v1.21."), version
        p = plan(h.profile, platform)
        assert p.family is LEGACY_1_10
        istiod = h.kubectl.get_json("deployment", "istiod", namespace="istio-system")
        image = istiod["spec"]["template"]["spec"]["containers"][0]["image"]
        out = h.kubectl.run("exec", "-n", "istio-system", "deploy/istiod", "--",
                            "pilot-discovery", "version", "-o", "json").stdout
        info = json.loads(out)["clientVersion"]
        assert info["version"] == "1.10.6", info
        assert info["revision"] == "fd053c6165d21105d66dac6e3d0649db2dde5b86", info
        assert info["status"] == "Clean", info
        gw = h.kubectl.get_json("deployment", "istio-ingressgateway", namespace="istio-ingress")
        gw_labels = gw["spec"]["template"]["metadata"]["labels"]
        assert gw_labels["istio"] == "ingressgateway"
        if platform == "linux/arm64":
            # the pinned published image runs (by tag; the proxy serves the locked digest)
            assert p.pilot == "published" and p.gateway == "placeholder"
            assert p.pilot_image is not None and image == p.pilot_image.split("@")[0], image
            assert info["golang_version"] == "go1.16.9", info
            assert env.published_pilot_clusters()[h.key] == p.pilot_image
            pub = next(i for i in env.inventory().lock.images if i.ref == image)
            assert pub.platforms.get(platform), pub
            assert gw["metadata"]["labels"].get("mockyard.io/placeholder") == \
                "istio-ingressgateway"
        else:
            assert p.pilot == "official" and p.gateway == "real"
            assert image == "docker.io/istio/pilot:1.10.6", image
        served = h.kubectl.run("api-versions").stdout.split()
        assert "networking.istio.io/v1beta1" in served
        assert "networking.istio.io/v1" not in served
        gateway = h.kubectl.get_json("gateways.networking.istio.io", "mockyard-gateway",
                                     namespace="istio-ingress")
        assert gateway["spec"]["selector"] == {"istio": "ingressgateway"}
    st = env.status()
    assert st.healthy, st.problems()
    notes = {c.key: [ch for ch in c.checks if ch.name == "istio"] for c in st.clusters}
    if platform == "linux/arm64":
        for key in ("target-a", "target-b"):
            assert notes[key] and notes[key][0].level == "warn", notes
            assert "NOT proxied" in notes[key][0].detail
    assert notes["hub"] == []


def test_istiod_validation_is_real(env: Environment) -> None:
    h = env.cluster("target-a")
    bad = {"apiVersion": "networking.istio.io/v1beta1", "kind": "VirtualService",
           "metadata": {"name": "bad", "namespace": "default"},
           "spec": {"hosts": ["bad.corp.test"],
                    "http": [{"route": [{"destination": {"host": "x"}, "weight": 30},
                                        {"destination": {"host": "y"}, "weight": 30}]}]}}
    with pytest.raises(CommandError) as ei:
        h.apply(bad)
    assert "validation.istio.io" in str(ei.value) or "denied" in str(ei.value), ei.value


def test_canary_weights_in_both_targets(env: Environment) -> None:
    targets = [env.cluster("target-a"), env.cluster("target-b")]
    t0 = time.monotonic()
    for paused, final in parallel(run_canary, targets):
        assert paused.weights == {"demo/primary": {"stable": 50, "canary": 50}}, paused
        assert paused.stable and paused.canary
        assert final.weights == {"demo/primary": {"stable": 100, "canary": 0}}, final
        assert final.stable_hash == paused.current_hash
    print(f"\n[m10 {ENV}] canary in both targets: {time.monotonic() - t0:.1f}s; VM memory "
          f"{vm_memory_mib()} MiB")


def test_no_undeclared_image_no_egress_and_teardown(env: Environment) -> None:
    assert undeclared_by_cluster(env) == {k: [] for k in env.clusters}
    attempts = {k: env.cluster(k).egress_attempts() for k in env.clusters}
    assert attempts == {k: [] for k in env.clusters}, attempts
    disk = env.engine.runner.run(["podman", "machine", "ssh", "df -m / | tail -1"],
                                 check=False).stdout.split()
    print(f"\n[m10 {ENV}] VM disk free: {disk[3] if len(disk) > 3 else '?'} MiB")
    result = env.down(purge=True)
    assert sorted(result.deleted) == [f"my-{ENV}-hub", f"my-{ENV}-target-a",
                                      f"my-{ENV}-target-b"]
    containers, network = leftovers(f"my-{ENV}-", f"mockyard-{ENV}")
    assert containers == [] and not network
