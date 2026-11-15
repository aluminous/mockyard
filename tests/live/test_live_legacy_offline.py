"""M10: the single-cluster legacy topology from a bundle, with no network access at all.

1. `lock update -f` and `bundle export -f` for `examples/reference/mockyard-legacy-single.yaml`
   (online, the workspace cache); the bundle is imported into a fresh, empty cache.
2. Environment `m10-off` comes up from that cache offline (proxy variables cleared, a curl
   that refuses every request), in a fresh workspace: the Kind 0.17 binary, the 1.21 node
   image, the Istio 1.10 release archive, the Rollouts 1.4.1 manifests and, on arm64, the
   published pilot image (pinned by digest) all come out of the bundle. The first release runs
   end to end. Asserted: zero requests, no undeclared image, istiod running the pinned pilot
   image, the emulator image digest equal to the lock's, and no egress attempt.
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
import test_live_reference as ref
import yaml
from live_support import REPO, leftovers, undeclared_by_cluster

from mockyard.cluster import Environment
from mockyard.cluster.bundles import export_topology_bundle, update_topology_lock
from mockyard.cluster.profiles import platform_key
from mockyard.fetch.bundle import import_bundle
from mockyard.fetch.cache import Cache
from mockyard.fetch.curl import NoNetworkCurl
from mockyard.fetch.fetcher import Fetcher
from mockyard.fetch.lock import Lock
from mockyard.testing import Yard, YardSession
from mockyard.testing.backend import ClusterBackend

pytestmark = [pytest.mark.live, pytest.mark.timeout(3600)]

TOPOLOGY = ref.REFERENCE / "mockyard-legacy-single.yaml"
PROFILE = os.environ.get("MOCKYARD_M10_LEGACY_PROFILE")
"""A profile file whose `istio.native_pilot.image` names another pilot image (a mirror, or one
built from cloud-backports); default: the topology's `legacy`."""
ENV = os.environ.get("MOCKYARD_M10_OFFLINE_ENV", "m10-off")
WORK = REPO / ".mockyard" / "m10-offline"
SOLO = (ref.Target("target-a", "main", "release-app-a", "release-app-a"),
        ref.Target("target-b", "main", "release-app-b", "release-app-b"))
PROXY_VARS = ("https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY", "ALL_PROXY",
              "all_proxy", "NO_PROXY", "no_proxy", "MOCKYARD_REGISTRY_MIRRORS")


def load_env(**kw: Any) -> Environment:
    """The topology, with every cluster on PROFILE when that is set."""
    from mockyard.cluster.topology import Topology, load_topology

    topo = load_topology(TOPOLOGY)
    if PROFILE:
        data = topo.model_dump(by_alias=True)
        for c in data["clusters"].values():
            c["profile"] = PROFILE
        copy = Topology.model_validate(data)
        copy._source = topo._source
        topo = copy
    return Environment(topo.renamed(ENV), **kw)


@pytest.fixture(scope="module")
def bundle() -> Iterator[dict[str, Any]]:
    shutil.rmtree(WORK, ignore_errors=True)
    WORK.mkdir(parents=True)
    numbers: dict[str, Any] = {}
    online = load_env(workspace=REPO, lock_path=WORK / "legacy-single.lock.yaml")
    platform = online.node_platform()
    t0 = time.monotonic()
    res = update_topology_lock(online, platforms=[platform])
    numbers["lock_update_seconds"] = round(time.monotonic() - t0, 1)
    numbers["lock"] = res.inventory.counts()
    numbers["labels"] = res.inventory.labels()
    t0 = time.monotonic()
    exported = export_topology_bundle(online, WORK / "legacy-single.bundle.tar",
                                      platforms=[platform], hosts=[platform_key()])
    numbers["export_seconds"] = round(time.monotonic() - t0, 1)
    numbers["bundle"] = {"blobs": exported.bundle.blobs, "bytes": exported.bundle.bytes}
    fresh = WORK / "cache"
    t0 = time.monotonic()
    imported = import_bundle(Path(exported.bundle.path), Cache(fresh))
    numbers["import_seconds"] = round(time.monotonic() - t0, 1)
    lock = Lock.model_validate(yaml.safe_load(imported.lock_text))
    shown = {k: v for k, v in numbers.items() if k != "labels"}
    print(f"\n[m10 offline] bundle: {json.dumps(shown)}")
    yield {"path": exported.bundle.path, "lock": lock, "cache": fresh, "platform": platform,
           "numbers": numbers}
    (WORK / "numbers.json").write_text(json.dumps(numbers, indent=2) + "\n")


def test_bundle_carries_the_legacy_lane(bundle: dict[str, Any]) -> None:
    lock: Lock = bundle["lock"]
    names = {f.name: f for f in lock.files}
    assert any(f.purpose == "kind-binary" and f.version == "0.17.0" for f in lock.files)
    assert "istio:release" in names and "argo-rollouts:install" in names
    assert names["argo-rollouts:install"].version == "1.4.1"
    refs = {i.ref for i in lock.images}
    assert "docker.io/kindest/node:v1.21.14" in refs
    if bundle["platform"] == "linux/arm64":
        # the published pilot image is in the bundle, by digest
        pub = [i for i in lock.images if "istio-pilot" in i.ref]
        assert len(pub) == 1 and pub[0].digest and pub[0].platforms.get("linux/arm64"), pub
        assert "docker.io/istio/pilot:1.10.6" not in refs
    else:
        assert "docker.io/istio/pilot:1.10.6" in refs


def test_legacy_single_offline_from_the_bundle(bundle: dict[str, Any],
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    for var in PROXY_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("MOCKYARD_OFFLINE", "1")
    guard = NoNetworkCurl()
    fetcher = Fetcher(Cache(bundle["cache"]), curl=guard, offline=True)
    workspace = WORK / "ws"
    workspace.mkdir(parents=True, exist_ok=True)
    env = load_env(workspace=workspace, fetcher=fetcher, lock=bundle["lock"])
    env.down(purge=True)
    backend = ClusterBackend(TOPOLOGY, workspace=workspace, environment=env, timeout=180)
    numbers = bundle["numbers"]
    t0 = time.monotonic()
    try:
        ep = backend.start()
        numbers["bring_up_seconds"] = round(time.monotonic() - t0, 1)
        session = YardSession(ep)
        stack = ref.Stack(backend, ep, env, session, ref.Numbers(ENV), ref.VmSampler())
        stack.seed_sha = session.ghes.branch_sha(*ref.REPO_NAME.split("/"), "main") or ""
        y = Yard(session, "tests/live/test_live_legacy_offline.py::first-release")
        y.begin()
        ref.assert_baseline(y, stack, SOLO, 0)
        _, _, timing = ref.first_release(y, stack, SOLO, "offline")
        numbers["first_release"] = timing
        assert guard.attempts == [], guard.attempts
        assert fetcher.stats.requests == 0 and fetcher.stats.bytes == 0
        assert undeclared_by_cluster(env) == {k: [] for k in env.clusters}
        if bundle["platform"] == "linux/arm64":
            image = env.published_pilot_clusters()["main"]
            istiod = env.cluster("main").kubectl.get_json("deployment", "istiod",
                                                          namespace="istio-system")
            running = istiod["spec"]["template"]["spec"]["containers"][0]["image"]
            assert running == image.split("@")[0], running
            numbers["pilot"] = {"published": image}
        emu = env.emulator_build()
        assert emu.manifest_digest == bundle["lock"].derived_for(
            "emulators", bundle["platform"]).manifest_digest
        attempts = [str(a) for a in y.cluster("main").egress_attempts()]
        numbers["egress_attempts"] = attempts
        assert attempts == [], attempts
        session.close()
    finally:
        t1 = time.monotonic()
        backend.stop()
        numbers["down_seconds"] = round(time.monotonic() - t1, 1)
    containers, network = leftovers(f"my-{ENV}-", f"mockyard-{ENV}")
    assert containers == [] and not network
