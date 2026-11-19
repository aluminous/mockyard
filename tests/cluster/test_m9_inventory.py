"""M9: the inventory (one list for `up`, `lock`, bundles), offline enforcement, drift."""

from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fakes import FakeRunner, fake_fetcher

from mockyard.cluster.bundles import update_topology_lock
from mockyard.cluster.environment import Environment
from mockyard.cluster.inventory import (
    blocking,
    build_inventory,
    drift,
    missing_from_cache,
    topology_lock_path,
)
from mockyard.cluster.kind import KindTool, kind_url
from mockyard.cluster.profiles import platform_key
from mockyard.core.errors import MockyardError
from mockyard.fetch.lock import Lock, LockedDerived, LockedImage, dump_lock, load_lock
from mockyard.fetch.recipes import PYTHON_BASE

HOST = platform_key()
# A second host platform, different from this machine's (CI runs on linux-amd64).
OTHER_HOST = "linux-amd64" if HOST != "linux-amd64" else "darwin-arm64"
NODE = "docker.io/kindest/node:v1.31.14@sha256:" + "aa" * 32
BLOBS = {
    "kind": b"kind-cli",
    "install": b"kind: List\nitems: []\n",
    "notifications": b"kind: List\nitems: []\n# n\n",
    "base": b"chart-base",
    "istiod": b"chart-istiod",
    "gateway": b"chart-gateway",
}
URLS = {
    "install": "https://example.test/rollouts/install.yaml",
    "notifications": "https://example.test/rollouts/notifications-install.yaml",
    "base": "https://example.test/charts/base-1.0.0.tgz",
    "istiod": "https://example.test/charts/istiod-1.0.0.tgz",
    "gateway": "https://example.test/charts/gateway-1.0.0.tgz",
}


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def write_profile(tmp_path: Path, **override: str) -> Path:
    shas = {k: sha(v) for k, v in BLOBS.items()}
    shas.update(override)
    prof = {
        "schema": 1,
        "name": "fake",
        "kind": {"version": "0.31.0", "sha256": {HOST: shas["kind"], OTHER_HOST: "b" * 64}},
        "node_image": NODE,
        "argo_rollouts": {
            "version": "1.8.3",
            "artifacts": {k: {"url": URLS[k], "sha256": shas[k]}
                          for k in ("install", "notifications")},
            "images": ["quay.io/argoproj/argo-rollouts:v1.8.3"],
        },
        "istio": {
            "version": "1.25.5",
            "artifacts": {k: {"url": URLS[k], "sha256": shas[k]}
                          for k in ("base", "istiod", "gateway")},
            "images": ["docker.io/istio/pilot:1.25.5", "docker.io/istio/proxyv2:1.25.5"],
        },
    }
    path = tmp_path / "fake-profile.yaml"
    path.write_text(yaml.safe_dump(prof))
    return path


TOPOLOGY = """schema: 1
name: inv
clusters:
  main: {profile: fake-profile.yaml, roles: [hub, target]}
images:
  source: runtime
  refs: [docker.io/library/busybox:1.36]
"""


def env_for(tmp_path: Path, *, offline: bool = False, files: dict[str, bytes] | None = None,
            text: str = TOPOLOGY) -> Environment:
    write_profile(tmp_path)
    topo = tmp_path / "mockyard.yaml"
    topo.write_text(text)
    fetcher = fake_fetcher(tmp_path / "cache", files, offline=offline)
    return Environment.load(topo, workspace=tmp_path, runner=FakeRunner(), fetcher=fetcher)


def test_inventory_lists_exactly_what_up_needs(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    inv = build_inventory(env, platforms=["linux/arm64"], hosts=[HOST])
    assert inv.platforms == ["linux/arm64"] and inv.hosts == [HOST] and inv.recipes == []
    assert [(i.ref, i.digest) for i in inv.lock.images] == [
        ("docker.io/istio/pilot:1.25.5", None),
        ("docker.io/istio/proxyv2:1.25.5", None),
        ("docker.io/kindest/node:v1.31.14", "sha256:" + "aa" * 32),
        ("docker.io/library/busybox:1.36", None),
        ("docker.io/library/python:3.12-alpine", None),  # the probe pod
        ("docker.io/library/python:3.12-slim-bookworm", PYTHON_BASE.split("@")[1]),  # proxy
        ("quay.io/argoproj/argo-rollouts:v1.8.3", None),
    ]
    assert [(f.purpose, f.name, f.url, f.sha256) for f in inv.lock.files] == [
        ("helm-chart", "istio:base", URLS["base"], sha(BLOBS["base"])),
        ("helm-chart", "istio:gateway", URLS["gateway"], sha(BLOBS["gateway"])),
        ("helm-chart", "istio:istiod", URLS["istiod"], sha(BLOBS["istiod"])),
        ("kind-binary", "kind", kind_url("0.31.0", HOST), sha(BLOBS["kind"])),
        ("manifest", "argo-rollouts:install", URLS["install"], sha(BLOBS["install"])),
        ("manifest", "argo-rollouts:notifications", URLS["notifications"],
         sha(BLOBS["notifications"])),
    ]
    assert inv.used_by["image docker.io/library/python:3.12-alpine"] == ["cluster main: pods"]
    assert inv.used_by["image docker.io/library/python:3.12-slim-bookworm"] == [
        "registry proxy: its image"]
    # Kind for every pinned host platform when asked (what `lock update -f` writes)
    both = build_inventory(env, platforms=["linux/arm64"], hosts=[OTHER_HOST, HOST])
    assert {f.host_platform for f in both.lock.files if f.purpose == "kind-binary"} == {
        OTHER_HOST, HOST}
    with pytest.raises(MockyardError, match="pins no Kind 0.31.0 binary for host platform"):
        build_inventory(env, platforms=["linux/arm64"], hosts=["plan9-mips"])


def test_inventory_with_emulators_adds_the_recipe_inputs(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    env = env_for(tmp_path, text=TOPOLOGY + "emulators: {config: config}\n")
    inv = build_inventory(env, platforms=["linux/arm64"], hosts=[HOST])
    assert inv.recipes == ["emulators"]
    refs = [i.ref for i in inv.lock.images]
    assert "docker.io/library/python:3.12-slim-bookworm" in refs
    assert "docker.io/library/python:3.12-bookworm" not in refs
    purposes = {f.purpose for f in inv.lock.files}
    assert {"tool", "python-wheel", "os-package"} <= purposes
    assert {f.name for f in inv.lock.files if f.purpose == "tool"} == {"kubectl", "kustomize"}
    debs = [f for f in inv.lock.files if f.purpose == "os-package"]
    assert {"deb:git", "deb:curl", "deb:less", "deb:procps"} <= {f.name for f in debs}
    for f in debs:
        assert f.platform == "linux/arm64" and f.version and f.sha256 and f.size
        assert f.url.startswith("https://snapshot.debian.org/file/")
        assert inv.used_by[f.label] == ["recipe emulators"]
    assert all(f.platform in (None, "linux/arm64") for f in inv.lock.files)


def test_up_prefetches_exactly_the_inventory_then_later_steps_need_no_network(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = {kind_url("0.31.0", HOST): BLOBS["kind"],
             **{URLS[k]: BLOBS[k] for k in URLS}}
    env = env_for(tmp_path, files=files)
    env._node_platform = "linux/arm64"
    pulled: list[str] = []
    monkeypatch.setattr(env.client, "pull", lambda ref, platform: pulled.append(ref) or
                        SimpleNamespace(manifest_digest=""))
    env.prefetch()
    inv = env.inventory()
    # the topology picks the runtime source: the runtime pulls only the node image; every
    # image a pod runs (and the registry proxy's) goes into the cache, which the proxy serves
    assert sorted(env.fetcher.curl.requested) == sorted(f.url for f in inv.lock.files)
    assert sorted(pulled) == sorted(i.pinned_ref for i in env.needed().images
                                    if "kindest/node" not in i.ref)
    assert PYTHON_BASE in pulled and "docker.io/library/busybox:1.36" in pulled
    # what `up` fetches later finds everything in the cache, even through an offline fetcher
    offline = fake_fetcher(tmp_path / "cache", offline=True)
    KindTool(env.profiles["main"].kind, tmp_path / ".tools", FakeRunner(), fetcher=offline,
             platform=HOST).ensure()
    ctx = env.component_context()
    ctx.fetcher = offline
    for comp in env.components["main"]:
        for art in getattr(comp, "artifacts", lambda p: {})(env.profiles["main"]).values():
            assert ctx.artifact(art).read_bytes() in BLOBS.values()
    assert offline.curl.requested == []


def test_lock_update_and_up_share_the_inventory(tmp_path: Path, monkeypatch) -> None:
    import mockyard.cluster.offline as offline_mod

    calls: list[str] = []
    real = offline_mod.build_inventory

    def spy(env: Environment, **kw: object) -> object:
        calls.append("inventory")
        return real(env, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(offline_mod, "build_inventory", spy)
    env = env_for(tmp_path, offline=True)
    env._node_platform = "linux/arm64"
    with pytest.raises(MockyardError):
        env.prefetch()
    assert calls == ["inventory"]

    class Resolved:
        def __init__(self, digest: str) -> None:
            self.digest, self.platforms = digest, {"linux/arm64": digest}

    monkeypatch.setattr(env.client, "resolve", lambda ref: Resolved(
        ref.digest or "sha256:" + "cd" * 32))
    res = update_topology_lock(env, platforms=["linux/arm64"], hosts=[HOST])
    assert calls == ["inventory", "inventory"]
    assert res.path == topology_lock_path(tmp_path / "mockyard.yaml")
    lock = load_lock(res.path)
    assert {i.ref for i in lock.images} == {i.ref for i in res.inventory.lock.images}
    assert all(i.digest for i in lock.images)
    node = lock.image("docker.io/kindest/node:v1.31.14")
    assert node is not None and node.digest == "sha256:" + "aa" * 32  # the profile's pin wins
    assert {f.key() for f in lock.files} == {f.key() for f in res.inventory.lock.files}
    assert env.pinned_ref("docker.io/library/busybox:1.36").endswith("@sha256:" + "cd" * 32)


def test_offline_up_fails_before_creating_anything_naming_each_artifact(
        tmp_path: Path) -> None:
    env = env_for(tmp_path, offline=True)
    env._node_platform = "linux/arm64"
    runner = env.runner
    assert isinstance(runner, FakeRunner)
    runner.on("ps", stdout="[]")
    with pytest.raises(MockyardError) as ei:
        env.up()
    msg = ei.value.message
    assert msg.startswith("offline: 13 artifact(s) needed by environment 'inv' are not in "
                          "the cache")
    for label in ("image docker.io/kindest/node:v1.31.14", "argo-rollouts:install 1.8.3",
                  "istio:istiod 1.25.5", f"kind 0.31.0 ({HOST})",
                  "image docker.io/library/busybox:1.36: never resolved"):
        assert label in msg, label
    assert "mockyard lock update -f" in (ei.value.hint or "")
    assert "mockyard bundle export -f" in (ei.value.hint or "")
    assert not runner.commands("create", "cluster") and not runner.commands("network", "create")
    assert env.fetcher.curl.requested == []  # the curl was never asked
    assert env.image_source_name == "curl-oci"


def test_missing_from_cache_follows_the_image_index(tmp_path: Path) -> None:
    from mockyard.fetch.cache import Cache

    cache = Cache(tmp_path / "c")
    layer = cache.put_bytes(b"layer")
    config = cache.put_bytes(b'{"os": "linux", "architecture": "arm64"}')
    manifest = cache.put_bytes((
        '{"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json", '
        f'"config": {{"digest": "{config}", "size": 1}}, '
        f'"layers": [{{"digest": "{layer}", "size": 5}}]}}').encode())
    index = cache.put_bytes((
        '{"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json", '
        f'"manifests": [{{"digest": "{manifest}", "size": 1, "platform": '
        '{"os": "linux", "architecture": "arm64"}}]}').encode())
    cache.record_ref("docker.io/library/x:1", index)
    lock = Lock(images=[LockedImage(ref="docker.io/library/x:1")])
    assert missing_from_cache(lock, cache, platforms=["linux/arm64"], hosts=[]) == []
    cache.path(layer).unlink()
    [m] = missing_from_cache(lock, cache, platforms=["linux/arm64"], hosts=[])
    assert m.artifact == "image docker.io/library/x:1" and layer in m.detail
    [m] = missing_from_cache(lock, cache, platforms=["linux/amd64"], hosts=[])
    assert "no linux/amd64 image" in m.detail


def test_drift_names_missing_stale_and_changed_artifacts(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    inv = build_inventory(env, platforms=["linux/arm64"], hosts=[HOST])
    pinned = Lock(
        images=[i.model_copy(update={"digest": i.digest or "sha256:" + "11" * 32,
                                     "platforms": {"linux/arm64": "sha256:" + "22" * 32}})
                for i in inv.lock.images],
        files=inv.lock.files,
        derived=[LockedDerived(recipe="emulators", name="localhost/mockyard/emulators:0-x",
                               platform="linux/arm64", manifest_digest="sha256:" + "33" * 32)],
    )
    assert blocking(drift(inv, pinned, bundle_platforms=["linux/arm64"],
                          bundle_hosts=[HOST])) == []
    # the topology changed after export: a pin in the (copied) profile and a new image
    write_profile(tmp_path, install="e" * 64)
    (tmp_path / "mockyard.yaml").write_text(TOPOLOGY.replace("busybox:1.36", "busybox:1.37"))
    env2 = Environment.load(tmp_path / "mockyard.yaml", workspace=tmp_path, runner=FakeRunner())
    inv2 = build_inventory(env2, platforms=["linux/arm64", "linux/amd64"], hosts=[HOST])
    items = {(d.state, d.artifact): d.detail for d in drift(
        inv2, pinned, bundle_platforms=["linux/arm64"], bundle_hosts=[HOST])}
    assert ("stale", "argo-rollouts:install 1.8.3") in items
    assert "the topology pins eeeeeeeeeeee" in items[("stale", "argo-rollouts:install 1.8.3")]
    assert ("missing", "image docker.io/library/busybox:1.37") in items
    assert ("extra", "image docker.io/library/busybox:1.36") in items
    assert ("missing", "platform linux/amd64") in items
    assert items[("missing", "image docker.io/library/python:3.12-alpine")] == (
        "no linux/amd64 manifest pinned")


def test_lock_round_trip_keeps_hosts_and_derived(tmp_path: Path) -> None:
    env = env_for(tmp_path)
    inv = build_inventory(env, platforms=["linux/arm64"], hosts=[HOST, OTHER_HOST])
    lock = Lock(images=inv.lock.images, files=inv.lock.files, derived=[LockedDerived(
        recipe="jenkins", name="localhost/mockyard/jenkins:2.426.1-abc", platform="linux/arm64",
        manifest_digest="sha256:" + "44" * 32)])
    path = tmp_path / "x.lock.yaml"
    path.write_text(dump_lock(lock))
    back = load_lock(path)
    assert back == Lock.model_validate(yaml.safe_load(dump_lock(lock)))
    assert back.derived_for("jenkins", "linux/arm64") is not None
    assert {f.host_platform for f in back.files if f.purpose == "kind-binary"} == {
        HOST, OTHER_HOST}


def test_doctor_checks_helm_kubectl_and_lists_hosts_offline(tmp_path: Path,
                                                           monkeypatch) -> None:
    from mockyard.cluster import doctor

    runner = FakeRunner()
    monkeypatch.setattr(runner, "which", lambda name: f"/usr/bin/{name}")
    runner.on("helm", "version", stdout="v3.7.2+g663a896\n")
    assert doctor.check_helm(runner).level == "warn"
    runner.on("helm", "version", stdout="v4.3.1+gc0d08d0\n")
    assert doctor.check_helm(runner).detail == "v4.3.1+gc0d08d0"
    runner.on("helm", "version", stdout="v2.17.0\n")
    assert doctor.check_helm(runner).level == "fail"
    runner.on("kubectl", "version", stdout={"clientVersion": {"gitVersion": "v1.37.2"}})
    assert doctor.check_kubectl(runner).level == "ok"
    monkeypatch.setattr(runner, "which", lambda name: None)
    assert "host prerequisite" in doctor.check_helm(runner).detail
    env = env_for(tmp_path, offline=True)
    checks = {c.name: c for c in doctor.fetch_checks(env.topology, workspace=tmp_path,
                                                     runner=FakeRunner(), offline=True)}
    assert checks["tls"].detail == "skipped (offline)"
    assert checks["offline-cache"].level == "fail" and "missing from" in checks[
        "offline-cache"].detail
    hosts = checks["hosts"].detail
    for h in ("registry-1.docker.io", "auth.docker.io", "production.cloudfront.docker.com",
              "quay.io", "cdn01.quay.io", "example.test", "github.com"):
        assert h in hosts, h
