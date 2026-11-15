"""M9: the single-cluster reference scenario from a bundle, with no network access at all.

1. `lock update -f` and `bundle export -f` for `examples/reference/mockyard-single.yaml` (online,
   the workspace cache); the bundle is imported into a fresh, empty cache directory.
2. Environment `m9-off` comes up from that cache with `offline=True`, the proxy variables
   cleared, and a fetcher whose curl refuses every request (and records any attempt); a fresh
   workspace, so even the Kind binary comes out of the bundle. The first release then runs end
   to end. Asserted: zero requests through the fetcher, no undeclared image, the emulator
   image digest equal to the one the bundle's lock recorded, and no egress attempt.
3. One artifact deleted from the cache: `mockyard up --offline` fails before creating anything,
   naming it.
4. `bundle verify` against a copy of the topology whose (copied) profile changed a pin reports
   the drift.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import time
from collections.abc import Iterator
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import test_live_reference as ref
import yaml
from live_support import REPO, leftovers, undeclared_by_cluster

from mockyard.cli.app import main as cli
from mockyard.cluster import Environment
from mockyard.cluster.bundles import (
    export_topology_bundle,
    update_topology_lock,
    verify_topology_bundle,
)
from mockyard.cluster.profiles import platform_key
from mockyard.fetch.bundle import import_bundle
from mockyard.fetch.cache import Cache
from mockyard.fetch.curl import NoNetworkCurl
from mockyard.fetch.fetcher import Fetcher
from mockyard.fetch.lock import Lock
from mockyard.testing import Yard, YardSession
from mockyard.testing.backend import ClusterBackend

pytestmark = [pytest.mark.live, pytest.mark.timeout(3600)]

TOPOLOGY = ref.REFERENCE / "mockyard-single.yaml"
ENV = os.environ.get("MOCKYARD_M9_OFFLINE_ENV", "m9-off")
WORK = REPO / ".mockyard" / "m9-offline"
SOLO = (ref.Target("target-a", "main", "release-app-a", "release-app-a"),
        ref.Target("target-b", "main", "release-app-b", "release-app-b"))
PROXY_VARS = ("https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY", "ALL_PROXY",
              "all_proxy", "NO_PROXY", "no_proxy", "MOCKYARD_REGISTRY_MIRRORS")


@dataclass
class Bundle:
    path: Path
    lock: Lock
    cache: Path
    platform: str
    numbers: dict[str, Any] = field(default_factory=dict)


def _vm_free_mib() -> int:
    s = ref.VmSampler().sample()
    return s[0] if s else -1


@pytest.fixture(scope="module")
def bundle() -> Iterator[Bundle]:
    shutil.rmtree(WORK, ignore_errors=True)
    WORK.mkdir(parents=True)
    numbers: dict[str, Any] = {"vm_free_mib_start": _vm_free_mib()}
    online = Environment.load(TOPOLOGY, workspace=REPO, name=ENV,
                              lock_path=WORK / "single.lock.yaml")
    platform = online.node_platform()
    t0 = time.monotonic()
    res = update_topology_lock(online, platforms=[platform])
    numbers["lock_update_seconds"] = round(time.monotonic() - t0, 1)
    numbers["lock"] = {"images": len(res.lock.images), "files": len(res.lock.files),
                       "counts": res.inventory.counts()}
    t0 = time.monotonic()
    exported = export_topology_bundle(online, WORK / "single.bundle.tar", platforms=[platform],
                                      hosts=[platform_key()])
    numbers["export_seconds"] = round(time.monotonic() - t0, 1)
    numbers["bundle"] = {"blobs": exported.bundle.blobs, "bytes": exported.bundle.bytes,
                         "downloaded_first": exported.fetch.bytes_downloaded}
    fresh = WORK / "cache"
    t0 = time.monotonic()
    imported = import_bundle(Path(exported.bundle.path), Cache(fresh))
    numbers["import_seconds"] = round(time.monotonic() - t0, 1)
    assert imported.imported == imported.blobs == exported.bundle.blobs
    lock = Lock.model_validate(yaml.safe_load(imported.lock_text))
    assert lock.derived_for("emulators", platform) is not None
    b = Bundle(Path(exported.bundle.path), lock, fresh, platform, numbers)
    print(f"\n[m9 offline] bundle: {json.dumps(numbers)}")
    yield b
    (WORK / "numbers.json").write_text(json.dumps(b.numbers, indent=2) + "\n")


def test_reference_first_release_offline_from_the_bundle(bundle: Bundle,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    for var in PROXY_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("MOCKYARD_OFFLINE", "1")
    guard = NoNetworkCurl()
    fetcher = Fetcher(Cache(bundle.cache), curl=guard, offline=True)
    workspace = WORK / "ws"  # fresh: no Kind binary, no image archives
    workspace.mkdir(parents=True, exist_ok=True)
    env = Environment.load(TOPOLOGY, workspace=workspace, name=ENV, fetcher=fetcher,
                           lock=bundle.lock)
    assert env.offline and env.image_source_name == "curl-oci"
    env.down(purge=True)
    backend = ClusterBackend(TOPOLOGY, workspace=workspace, environment=env, timeout=180)
    sampler = ref.VmSampler().start()
    t0 = time.monotonic()
    try:
        ep = backend.start()
        bundle.numbers["bring_up_seconds"] = round(time.monotonic() - t0, 1)
        session = YardSession(ep)
        stack = ref.Stack(backend, ep, env, session, ref.Numbers(ENV), sampler)
        stack.seed_sha = session.ghes.branch_sha(*ref.REPO_NAME.split("/"), "main") or ""
        y = Yard(session, "tests/live/test_live_offline.py::first-release")
        y.begin()
        ref.assert_baseline(y, stack, SOLO, 0)
        m, release, timing = ref.first_release(y, stack, SOLO, "offline")
        bundle.numbers["first_release"] = timing
        # nothing left the machine through the harness, and no node asked for an undeclared
        # image
        assert guard.attempts == [], guard.attempts
        assert fetcher.stats.requests == 0 and fetcher.stats.bytes == 0
        assert undeclared_by_cluster(env) == {k: [] for k in env.clusters}
        built = env.emulator_build()
        recorded = bundle.lock.derived_for("emulators", bundle.platform)
        assert recorded is not None and built.name == recorded.name
        assert built.manifest_digest == recorded.manifest_digest
        bundle.numbers["emulator_digest"] = built.manifest_digest
        attempts = [str(a) for a in y.cluster("main").egress_attempts()]
        bundle.numbers["egress_attempts"] = attempts
        assert attempts == [], attempts
        session.close()
    finally:
        sampler.stop()
        bundle.numbers["vm"] = sampler.summary()
        t1 = time.monotonic()
        backend.stop()
        bundle.numbers["down_seconds"] = round(time.monotonic() - t1, 1)
    containers, network = leftovers(f"my-{ENV}-", f"mockyard-{ENV}")
    assert containers == [] and not network


def _cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = cli(list(argv))
    return rc, out.getvalue(), err.getvalue()


def test_offline_up_with_a_missing_artifact_fails_before_creating_anything(
        bundle: Bundle) -> None:
    install = next(f for f in bundle.lock.files if f.name == "argo-rollouts:install")
    cache = Cache(bundle.cache)
    assert install.digest and cache.has(install.digest)
    cache.path(install.digest).unlink()
    rc, _, err = _cli("up", "-f", str(TOPOLOGY), "--offline", "--workspace",
                      str(WORK / "ws-missing"), "--cache", str(bundle.cache))
    bundle.numbers["missing_artifact_stderr"] = err.strip().splitlines()[-4:]
    assert rc == 1
    assert "error: offline: 1 artifact(s) needed by environment 'reference-solo' are not in " \
        "the cache" in err
    assert f"argo-rollouts:install 1.8.3: sha256:{install.sha256[:12]}... not in the cache" in err
    assert "mockyard bundle export -f" in err and "--bundle bundle.tar" in err
    containers, network = leftovers("my-reference-solo-", "mockyard-reference-solo")
    assert containers == [] and not network


def test_bundle_verify_reports_drift_after_a_profile_pin_changed(bundle: Bundle,
                                                                 tmp_path: Path) -> None:
    copy = tmp_path / "reference"
    shutil.copytree(ref.REFERENCE, copy, ignore=shutil.ignore_patterns(".tools", ".mockyard"))
    modern = yaml.safe_load((REPO / "src/mockyard/profiles/modern.yaml").read_text())
    modern["name"] = "modern-copy"
    modern["argo_rollouts"]["artifacts"]["install"]["sha256"] = "0" * 64
    (copy / "modern-copy.yaml").write_text(yaml.safe_dump(modern))
    topo = copy / "mockyard-single.yaml"
    topo.write_text(topo.read_text().replace("profile: modern", "profile: modern-copy.yaml"))
    env = Environment.load(topo, workspace=tmp_path)
    unchanged = verify_topology_bundle(
        Environment.load(TOPOLOGY, workspace=tmp_path), bundle.path,
        platforms=[bundle.platform], hosts=[platform_key()])
    assert unchanged.sufficient, [str(d) for d in unchanged.drift]
    res = verify_topology_bundle(env, bundle.path, platforms=[bundle.platform],
                                 hosts=[platform_key()])
    assert not res.sufficient
    stale = [str(d) for d in res.drift if d.state == "stale"]
    pinned = next(f for f in bundle.lock.files if f.name == "argo-rollouts:install").sha256
    assert stale == [f"stale    argo-rollouts:install 1.8.3: bundle has sha256 {pinned[:12]}..., "
                     "the topology pins 000000000000..."], stale
    rc, out, _ = _cli("bundle", "verify", str(bundle.path), "-f", str(topo), "--workspace",
                      str(tmp_path))
    bundle.numbers["drift_report"] = out.strip().splitlines()
    assert rc == 1 and "NOT sufficient" in out and "argo-rollouts:install" in out
