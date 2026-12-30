"""Node registry configuration, local images in the topology, the `images` status check,
`reload` planning: the host side of the registry proxy (cluster/mirror.py, mirror_env.py,
reload.py)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fakes import EXAMPLES, FakeRunner

from mockyard.cluster import dns, mirror, reload
from mockyard.cluster.environment import Environment
from mockyard.cluster.images import ImageArchive
from mockyard.cluster.kind import containerd_cgroupfs_patch
from mockyard.cluster.mirror_env import OLD_ENVIRONMENT
from mockyard.cluster.registry import ClusterRecord, EnvRecord, save_record
from mockyard.cluster.status import (
    IMAGES_HINT,
    NOT_WIRED_HINT,
    RECREATE_HINT,
    REGISTRY_HINT,
    WIRE_HINT,
    Check,
    ClusterStatus,
    EnvironmentStatus,
    mark_not_wired,
    status_hint,
)
from mockyard.cluster.topology import load_topology
from mockyard.core.errors import MockyardError, TopologyError

LOCAL = """\
schema: 1
name: loc
clusters:
  main: {profile: %s, roles: [hub, target]}
images:
  - docker.io/library/python:3.12-alpine
  - {ref: localhost/app:dev, local: true}
  - {ref: registry.corp.example/team/app:1.2.3, local: localhost/app:dev}
"""


def env_for(write_topology, profile: str = "modern") -> Environment:
    env = Environment.load(write_topology(LOCAL % profile), runner=FakeRunner())
    env._node_platform = "linux/arm64"
    return env


# -- node configuration ---------------------------------------------------------------------------
def test_hosts_toml_points_server_and_mirror_at_the_proxy(tmp_path: Path) -> None:
    url = mirror.proxy_url("demo")
    assert url == "http://my-demo-registry:5000"
    assert mirror.hosts_toml(url) == (
        'server = "http://my-demo-registry:5000"\n'
        '[host."http://my-demo-registry:5000"]\n'
        '  capabilities = ["pull", "resolve"]\n')
    d = tmp_path / "certs.d"
    names = mirror.write_certs_dir(d, url, ["quay.io", "docker.io"])
    assert names == ["_default", "docker.io", "quay.io"]
    (d / "old.example").mkdir()
    (d / "old.example" / "hosts.toml").write_text("x")
    mirror.write_certs_dir(d, url, ["docker.io"])
    assert sorted(p.name for p in d.iterdir()) == ["_default", "docker.io"]
    assert (d / "docker.io" / "hosts.toml").read_text() == mirror.hosts_toml(url)


def test_containerd_patch_only_for_containerd_1_6_nodes() -> None:
    assert mirror.needs_config_patch("0.17.0")
    assert not mirror.needs_config_patch("0.20.0")
    assert not mirror.needs_config_patch("0.31.0")


def test_modern_kind_config(write_topology) -> None:
    env = env_for(write_topology)
    env._write_configs()
    cfg = yaml.safe_load(env.layout.kind_config("main").read_text())
    assert "containerdConfigPatches" not in cfg
    assert "containerdConfigPatchesJSON6902" not in cfg
    assert {"hostPath": str(env.layout.certs_dir.resolve()),
            "containerPath": "/etc/containerd/certs.d",
            "readOnly": True} in cfg["nodes"][0]["extraMounts"]
    hosts = sorted(p.name for p in env.layout.certs_dir.iterdir())
    # _default covers every host on containerd 2; the directories are the same everywhere
    assert {"_default", "docker.io", "quay.io", "localhost", "registry.corp.example"} <= set(hosts)


def test_legacy_kind_config(write_topology) -> None:
    env = env_for(write_topology, "legacy")
    env._write_configs()
    cfg = yaml.safe_load(env.layout.kind_config("main").read_text())
    assert cfg["containerdConfigPatches"] == [
        '[plugins."io.containerd.grpc.v1.cri".registry]\n'
        '  config_path = "/etc/containerd/certs.d"\n']
    assert cfg["containerdConfigPatchesJSON6902"] == [
        '[{"op": "remove", "path": "/plugins/io.containerd.grpc.v1.cri/registry/mirrors"}]']
    hosts = {p.name for p in env.layout.certs_dir.iterdir()}
    # containerd 1.6 ignores _default: one directory per registry host of the inventory, of the
    # declared images and of the common public registries
    assert set(mirror.COMMON_REGISTRIES) | {"registry.corp.example"} <= hosts
    for h in hosts:
        assert (env.layout.certs_dir / h / "hosts.toml").read_text() == mirror.hosts_toml(
            env.proxy_url)


@pytest.mark.parametrize("profile", ["modern", "legacy"])
def test_cgroupfs_adds_to_the_kind_config(write_topology, profile: str) -> None:
    def configured(text: str) -> dict:
        env = Environment.load(write_topology(text), runner=FakeRunner())
        env._node_platform = "linux/arm64"
        env._write_configs()
        return yaml.safe_load(env.layout.kind_config("main").read_text())

    default = configured(LOCAL % profile)
    assert set(default) - {"containerdConfigPatches", "containerdConfigPatchesJSON6902"} == {
        "kind", "apiVersion", "networking", "nodes"}
    assert configured(LOCAL % profile + "runtime: {cgroup_driver: systemd}\n") == default
    cfg = configured(LOCAL % profile + "runtime: {cgroup_driver: cgroupfs}\n")
    assert cfg.pop("kubeadmConfigPatches") == [
        "kind: KubeletConfiguration\ncgroupDriver: cgroupfs\n"]
    *registry, cgroups = cfg.pop("containerdConfigPatches")
    assert cgroups == containerd_cgroupfs_patch()
    assert registry == default.pop("containerdConfigPatches", [])  # the mirror's are kept
    assert cfg == default


def test_cgroupfs_patches_the_tables_kind_itself_sets() -> None:
    # Kind's node config sets SystemdCgroup in these two tables, in every Kind version
    assert containerd_cgroupfs_patch() == (
        '[plugins."io.containerd.grpc.v1.cri".containerd.runtimes.runc.options]\n'
        "  SystemdCgroup = false\n"
        '[plugins."io.containerd.grpc.v1.cri".containerd.runtimes.test-handler.options]\n'
        "  SystemdCgroup = false\n")


@pytest.mark.parametrize("held", [True, False])
@pytest.mark.parametrize("store", ["config", "manifest", "repo-digest", "other"])
def test_proxy_image_accepts_either_kind_of_image_id(write_topology, tmp_path: Path,
                                                     store: str, held: bool) -> None:
    """The proxy's image passes the node image's check (`holds_image`): the config digest
    (Podman) or the manifest digest (Docker's containerd store) as the image ID, or the
    manifest digest among the repo digests. Anything else after the load is an error."""
    env = env_for(write_topology)
    config, manifest = "sha256:" + "11" * 32, "sha256:" + "33" * 32
    archive = ImageArchive(tmp_path / "python.tar", ("docker.io/library/python:3",),
                           "linux/arm64", manifest_digest=manifest, config_digest=config)
    env.image_source = SimpleNamespace(fetch=lambda ref, *, platform: archive)
    env.runner.on("info", stdout={"host": {"arch": "arm64"}})
    iid = {"config": config, "manifest": manifest}.get(store, "sha256:" + "22" * 32)
    image = {"Id": iid, "RepoDigests": [f"x@{manifest}"] if store == "repo-digest" else []}
    loaded = [held]

    def load(_argv: tuple[str, ...], _i: str | None) -> tuple[int, str, str]:
        loaded.append(True)
        return 0, "Loaded image: docker.io/library/python:3\n", ""

    env.runner.on("image", "inspect", fn=lambda _a, _i: (
        (0, json.dumps([image]), "") if loaded[-1] else (1, "", "no such image")))
    env.runner.on("load", "-i", fn=load)
    if store == "other":
        with pytest.raises(MockyardError, match="is another image"):
            env.proxy_image()
    else:
        assert env.proxy_image().startswith("localhost/mockyard/library-python:")
        assert len(env.runner.commands("load")) == (0 if held else 1)


def test_proxy_config_and_served_images(write_topology) -> None:
    env = env_for(write_topology)
    cache = env.fetcher.cache
    digest = cache.put_bytes(b'{"manifests": []}')
    cache.record_ref("docker.io/library/python:3.12-alpine", digest)
    doc = env.write_proxy_config(nodes={"10.89.0.2": "my-loc-main-control-plane"})
    assert doc["cached"]["docker.io/library/python:3.12-alpine"] == digest
    assert "quay.io/argoproj/argo-rollouts:v1.8.3" in doc["declared"]  # not in this cache
    assert doc["local"] == {
        "localhost/app:dev": {"source": "localhost/app:dev",
                              "nodes": ["my-loc-main-control-plane"]},
        "registry.corp.example/team/app:1.2.3": {"source": "localhost/app:dev",
                                                 "nodes": ["my-loc-main-control-plane"]},
    }
    assert doc["runtime"] == {"api": "podman", "socket": "/run/mockyard/runtime.sock"}
    assert json.loads(env.layout.registry_config.read_text()) == doc


def test_derived_and_per_cluster_images_are_served_to_their_nodes_only(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The emulator image is built into the cache under its tag (`record_ref`, like the recipe
    build) and served from there, to the hub only; images only some clusters run are limited
    to their nodes; images every cluster runs are not limited."""
    from types import SimpleNamespace

    from fakes import EXAMPLES

    from mockyard.cluster.hub import HubMixin

    tag = "localhost/mockyard/emulators:0.0.1-new"
    monkeypatch.setattr(HubMixin, "emulator_build", lambda self: SimpleNamespace(name=tag))
    env = Environment.load(EXAMPLES / "hub-emulators.yaml", workspace=tmp_path,
                           runner=FakeRunner())
    env._node_platform = "linux/arm64"
    cache = env.fetcher.cache
    refs = [tag, "docker.io/library/python:3.12-alpine", "registry.k8s.io/kubectl:v1.31.14",
            "quay.io/argoproj/argo-rollouts:v1.8.3"]
    for i, ref in enumerate(refs):
        cache.record_ref(ref, cache.put_bytes(b'{"manifests": [%d]}' % i))
    doc = env.write_proxy_config(nodes={})
    hub = env.hub.node_name
    targets = sorted(env.clusters[k].node_name for k in ("target-a", "target-b"))
    assert doc["cached"][tag] == cache.lookup_ref(tag)
    assert doc["cached_nodes"] == {
        tag: [hub],
        "registry.k8s.io/kubectl:v1.31.14": [hub],  # `roles: [hub]`
        "quay.io/argoproj/argo-rollouts:v1.8.3": targets,  # the targets' component
    }
    assert "docker.io/library/python:3.12-alpine" in doc["cached"]  # every cluster: no limit
    assert "docker.io/istio/pilot:1.25.5" in doc["declared"]  # not in this cache


# -- topology -----------------------------------------------------------------------------------
def test_local_images_are_parsed_and_never_locked(write_topology) -> None:
    env = env_for(write_topology)
    topo = env.topology
    assert [i.source for i in topo.local_images] == ["localhost/app:dev", "localhost/app:dev"]
    assert [i.ref for i in topo.pinned_images] == ["docker.io/library/python:3.12-alpine"]
    req = env.required_images(env.hub, "linux/arm64")
    assert not any("app" in r for r in req)
    inv = env.inventory(platforms=["linux/arm64"], hosts=[])
    assert not any("app" in i.ref for i in inv.lock.images)


@pytest.mark.parametrize("entry,message", [
    ("{ref: localhost/app:dev, lokal: true}", "images.refs.0.lokal: unknown key"),
    ("{ref: localhost/app:dev, local: localhost/app}", "needs a tag"),
    ("{ref: localhost/app:dev, local: true, roles: [target]}",
     "local image localhost/app:dev is limited to roles ['target'], but no cluster matches"),
    ("{ref: 'localhost/app:dev@sha256:" + "a" * 64 + "', local: true}", "give `ref` by tag"),
])
def test_local_image_validation(write_topology, entry: str, message: str) -> None:
    text = f"schema: 1\nname: v\nclusters:\n  main: {{roles: [hub]}}\nimages:\n  - {entry}\n"
    with pytest.raises(TopologyError) as ei:
        load_topology(write_topology(text))
    assert message in "\n".join(ei.value.problems)


def test_pinned_and_local_of_the_same_ref_is_an_error(write_topology) -> None:
    text = ("schema: 1\nname: v\nclusters:\n  main: {roles: [hub]}\nimages:\n"
            "  - localhost/app:dev\n  - {ref: localhost/app:dev, local: true}\n")
    with pytest.raises(TopologyError, match="topology"):
        load_topology(write_topology(text))


def test_up_refuses_a_missing_local_image_with_the_build_hint(write_topology) -> None:
    env = env_for(write_topology)
    assert isinstance(env.runner, FakeRunner)
    env.runner.on("podman", "image", "inspect", "localhost/app:dev", rc=1)
    with pytest.raises(MockyardError) as ei:
        env.check_local_images()
    assert ei.value.message == ("images.refs[1]: local image localhost/app:dev is not in the "
                                "podman image store; images.refs[2]: local image "
                                "localhost/app:dev is not in the podman image store")
    assert ei.value.hint is not None
    assert "`podman build -t localhost/app:dev <context>`" in ei.value.hint


# -- records, violations ---------------------------------------------------------------------------
NODE = "my-loc-main-control-plane"


def rec(image: str, t: float, **kw: object) -> dict[str, object]:
    return {"event": "request", "kind": "manifests", "node": NODE, "image": image, "t": t,
            "status": 404, "undeclared": True, **kw}


def test_normalize_image() -> None:
    assert mirror.normalize_image("nginx:1.27") == "docker.io/library/nginx:1.27"
    assert mirror.normalize_image("istio/pilot") == "docker.io/istio/pilot:latest"
    assert mirror.normalize_image("localhost:5000/a/b:c") == "localhost:5000/a/b:c"
    d = "sha256:" + "b" * 64
    assert mirror.normalize_image(f"app:1@{d}") == f"docker.io/library/app@{d}"
    assert mirror.registry_host("python:3") == "docker.io"


def test_violation_joined_with_the_kubelet_event_and_cleared_when_the_pod_is_gone() -> None:
    records = [rec("docker.io/library/nginx:1.27", 100.0)]
    events = {"items": [{"involvedObject": {"kind": "Pod", "namespace": "default",
                                            "name": "web-1"},
                         "message": 'Failed to pull image "nginx:1.27": not found',
                         "lastTimestamp": "2026-11-14T10:00:00Z"}]}
    failed = mirror.failed_pulls(events)
    pods = {"default/web-1": ["nginx:1.27"]}
    (v,) = mirror.violations(records, NODE, pods=pods, failed=failed, now=10_000)
    assert v.message() == ("pod default/web-1 asked for image nginx:1.27, which is not "
                           "declared: add it under images: in mockyard.yaml")
    # the pod is deleted: no violation any more, although the event and the record remain
    assert mirror.violations(records, NODE, pods={}, failed=failed, now=10_000) == []


def test_violation_from_a_pod_spec_or_by_node() -> None:
    records = [rec("docker.io/library/nginx:1.27", 100.0)]
    pods = {"web/w-2": ["docker.io/library/nginx:1.27"]}
    (v,) = mirror.violations(records, NODE, pods=pods, failed=[], now=10_000)
    assert v.pod == "web/w-2"
    # no pod, no event: reported by node for a while (a crictl pull), then dropped
    (v,) = mirror.violations(records, NODE, pods={}, failed=[], now=150.0)
    assert v.message().startswith(f"node {NODE} asked for image docker.io/library/nginx:1.27")
    assert mirror.violations(records, NODE, pods={}, failed=[], now=10_000) == []
    # other nodes, canaries and served requests are not violations
    assert mirror.violations(records, "other", pods=pods, failed=[], now=150.0) == []
    ok = [{**records[0], "undeclared": None, "status": 200}, {"event": "canary", "node": NODE}]
    assert mirror.violations(ok, NODE, pods=pods, failed=[], now=150.0) == []


def test_pod_images_leaves_out_containers_that_pulled_their_image() -> None:
    """After the image is declared, the replacement pod pulls it: the refusal recorded for
    the first pod must not make `status` blame the new, running one (seen in the live eval
    `live/undeclared-image`: UNHEALTHY with the fix applied and the old pod gone)."""
    def pod(name: str, image_id: str) -> dict:
        return {"metadata": {"namespace": "billing", "name": name},
                "spec": {"containers": [{"name": "worker", "image": "python:3.12-slim"}]},
                "status": {"containerStatuses": [{"name": "worker", "imageID": image_id}]}}

    pods = mirror.pod_images({"items": [pod("w-old", ""), pod("w-new", "docker.io/x@sha256:1")]})
    assert pods == {"billing/w-old": ["python:3.12-slim"], "billing/w-new": []}
    records = [{"t": 100.0, "kind": "refused", "node": NODE, "registry": "docker.io",
                "repository": "library/python", "reference": "3.12-slim",
                "image": "docker.io/library/python:3.12-slim"}]
    assert mirror.violations(records, NODE, pods={"billing/w-new": []}, failed=[],
                             now=10_000) == []


def test_violation_for_an_image_declared_for_other_clusters_only() -> None:
    records = [rec("registry.k8s.io/kubectl:v1.31.14", 100.0,
                   reason="declared for my-x-hub-control-plane only")]
    pods = {"app/k": ["registry.k8s.io/kubectl:v1.31.14"]}
    (v,) = mirror.violations(records, NODE, pods=pods, failed=[], now=10_000)
    assert v.message() == (
        "pod app/k asked for image registry.k8s.io/kubectl:v1.31.14, which is not declared "
        "for this cluster (declared for my-x-hub-control-plane only): add it under images: in "
        "mockyard.yaml, for this cluster too (`clusters`/`roles`)")


def test_missing_local_image_says_build_it() -> None:
    records = [rec("localhost/app:dev", 100.0, undeclared=None, local_missing=True,
                   local="localhost/app:dev")]
    (v,) = mirror.violations(records, NODE, pods={"default/app-1": ["localhost/app:dev"]},
                             failed=[], now=200)
    assert v.message() == ("pod default/app-1 asked for image localhost/app:dev, declared as the "
                           "local image localhost/app:dev, which is not in the podman image "
                           "store: build it with `podman build -t localhost/app:dev <context>`")


def test_per_test_mode_keeps_gone_pods() -> None:
    records = [rec("docker.io/library/nginx:1.27", 100.0)]
    failed = [mirror.FailedPull("default/web-1", "nginx:1.27", 101.0)]
    (v,) = mirror.violations(records, NODE, pods={}, failed=failed, since=99.0, keep_gone=True,
                             now=10_000)
    assert v.pod == "default/web-1"
    assert mirror.violations(records, NODE, pods={}, failed=failed, since=200.0,
                             keep_gone=True) == []


def test_read_records_and_canaries(tmp_path: Path) -> None:
    log = tmp_path / "requests.jsonl"
    log.with_name("requests.jsonl.1").write_text(json.dumps({"event": "start"}) + "\n")
    log.write_text("\n".join(json.dumps(r) for r in [
        {"event": "canary", "node": "n1", "registry": "docker.io", "reference": "tok"},
        {"event": "canary", "node": "n1", "registry": "quay.io", "reference": "tok"},
        {"event": "canary", "node": "n2", "registry": "quay.io", "reference": "old"},
    ]) + "\nnot json\n")
    records = mirror.read_records(log)
    assert records[0] == {"event": "start"} and len(records) == 4
    assert mirror.canary_hosts(records, "tok") == {"n1": {"docker.io", "quay.io"}}


# -- status ---------------------------------------------------------------------------------------
def cs(*checks: Check) -> ClusterStatus:
    c = ClusterStatus("main", "my-x-main", "node", ["hub"], "running", True, True)
    c.checks = list(checks)
    return c


def st(*checks: Check, wiring: tuple[Check, ...] = ()) -> EnvironmentStatus:
    s = EnvironmentStatus("x", True, "net", True, [cs(*checks)])
    s.wiring = list(wiring)
    return s


def test_status_hint_matches_what_failed() -> None:
    images = Check("images", "fail", "pod a/b asked for image c:1, which is not declared")
    assert status_hint(st(images)) == IMAGES_HINT
    assert "node IPs changed" not in status_hint(st(images))
    assert status_hint(st(Check("node-ip", "fail", "changed"))) == RECREATE_HINT
    assert status_hint(st(Check("dns:release-api.corp.test", "fail", ""))) == RECREATE_HINT
    assert status_hint(st(Check("registry", "fail", "proxy missing"))) == REGISTRY_HINT
    old = Check("registry", "fail", OLD_ENVIRONMENT.format(name="x"))
    assert "mockyard down` then `mockyard up" in status_hint(st(old))
    assert status_hint(st(wiring=(Check("expose a/b", "fail", ""),))) == WIRE_HINT
    assert status_hint(st(images, wiring=(Check("emulators", "fail", ""),))) == (
        f"{IMAGES_HINT}; {WIRE_HINT}")


GAI = "gaierror: [Errno -2] Name does not resolve"
MOCKS = {"catalog": ["catalog", "catalog.platform.corp.test"], "inventory": ["inventory"]}
MANAGED = ["ghes", "inventory", "catalog", "catalog.platform.corp.test", "release-api.corp.test"]


def test_mark_not_wired_names_the_mock_and_keeps_infrastructure_failures() -> None:
    checks = [Check("tcp:catalog:80", "fail", GAI),
              Check("tcp:catalog.platform.corp.test:80", "fail", GAI),
              Check("tcp:inventory:80", "fail", GAI),             # wired, still fails
              Check("tcp:my-x-target-control-plane:6443", "fail", "timed out"),  # not managed
              Check("dns:release-api.corp.test", "fail", GAI),    # an expose rewrite
              Check("tcp:ghes:80", "ok", "connected")]
    out = mark_not_wired(checks, MANAGED, ["ghes", "inventory"], MOCKS)
    assert [c.not_wired for c in out] == [True, True, False, False, True, False]
    assert out[0].detail == ("mock `catalog` is on disk but not wired into the running "
                             "environment yet (CoreDNS has no entry for catalog): run "
                             "`mockyard wire`")
    assert "mock `catalog` is on disk" in out[1].detail
    assert out[4].detail.startswith("`release-api.corp.test` is configured but not wired")
    assert out[2] == checks[2] and out[3] == checks[3] and out[5] == checks[5]
    # the Corefile could not be read: nothing is known, the recreate reading stays
    assert mark_not_wired(checks, MANAGED, None, MOCKS) == checks


def test_status_hint_for_names_not_wired_yet() -> None:
    nw = mark_not_wired([Check("tcp:catalog:80", "fail", GAI),
                         Check("tcp:catalog.platform.corp.test:80", "fail", GAI)],
                        MANAGED, ["ghes"], MOCKS)
    assert status_hint(st(*nw)) == NOT_WIRED_HINT
    assert "recreate" not in NOT_WIRED_HINT and "mockyard down" not in NOT_WIRED_HINT
    problems = st(*nw).problems()
    assert problems[0] == ("main: tcp:catalog:80: mock `catalog` is on disk but not wired into "
                           "the running environment yet (CoreDNS has no entry for catalog): "
                           "run `mockyard wire`")
    # with an undeclared image, both steps
    images = Check("images", "fail", "pod a/b asked for image c:1, which is not declared")
    assert status_hint(st(images, *nw)) == f"{IMAGES_HINT}; {NOT_WIRED_HINT}"
    # a wired name that stopped resolving is infrastructure
    assert status_hint(st(Check("tcp:inventory:80", "fail", GAI))) == RECREATE_HINT
    # both at once: infrastructure wins
    assert status_hint(st(*nw, Check("tcp:inventory:80", "fail", GAI))) == RECREATE_HINT
    assert status_hint(st(*nw, Check("node-ip", "fail", "changed"))) == RECREATE_HINT
    down = st(*nw)
    down.clusters[0].api_ready = False
    assert status_hint(down) == RECREATE_HINT


def test_status_reads_the_live_corefile_to_tell_not_wired(tmp_path: Path, monkeypatch) -> None:
    runner = FakeRunner()
    env = Environment.load(EXAMPLES / "hub-emulators.yaml", workspace=tmp_path, runner=runner)
    fake = type("B", (), {"name": "localhost/mockyard/emulators:0.0.1-abc"})()
    monkeypatch.setattr(Environment, "emulator_build", lambda self: fake)
    env.sync_emulator_config()
    wired = [dns.AliasRule(h, "ghes.mockyard-system.svc.cluster.local")
             for h in ("ghes", "ghes.acme.test")]  # `inventory` appeared after the last wire
    corefile = dns.patch_corefile(".:53 {\n    errors\n}\n", [], aliases=wired)
    runner.on("get", "configmap", "coredns", stdout={"data": {"Corefile": corefile}})
    hub_api = f"tcp:{env.cluster('target-a').node_name}:6443"
    checks = [Check("tcp:inventory:80", "fail", GAI), Check("tcp:ghes:80", "fail", GAI),
              Check(hub_api, "fail", "timed out")]
    out = env._mark_not_wired(env.hub, checks)
    assert [c.not_wired for c in out] == [True, False, False]
    assert out[0].detail.startswith("mock `inventory` is on disk but not wired")
    # no Corefile answer: unchanged
    runner.on("get", "configmap", "coredns", rc=1, stderr="connection refused")
    assert env._mark_not_wired(env.hub, checks) == checks


def write_record(env: Environment, node_config: int = mirror.NODE_CONFIG_VERSION) -> None:
    save_record(env.layout.env_json, EnvRecord(
        name=env.name, topology_path=None, topology_hash=env.topology_hash, provider="podman",
        network=env.network, created_at=datetime.now(UTC), node_config=node_config,
        clusters={"main": ClusterRecord(kind_name="my-loc-main", node_name=NODE, roles=["hub"],
                                        profile="modern", kubeconfig="k", pod_subnet="a",
                                        service_subnet="b", kind_version="0.31.0",
                                        node_image="i")}))


def test_images_check_reads_the_proxy_records(write_topology) -> None:
    env = env_for(write_topology)
    runner = env.runner
    assert isinstance(runner, FakeRunner)
    env.layout.registry_dir.mkdir(parents=True)
    import time

    env.layout.registry_log.write_text(json.dumps(rec("docker.io/library/nginx:1.27",
                                                      time.time())) + "\n")
    runner.on("get", "pods", stdout={"items": [
        {"metadata": {"namespace": "default", "name": "web-1"},
         "spec": {"containers": [{"image": "nginx:1.27"}]}}]})
    runner.on("get", "events", stdout={"items": []})
    check = env.images_check(env.hub)
    assert check.level == "fail" and check.detail.startswith(
        "pod default/web-1 asked for image nginx:1.27, which is not declared")
    runner.on("get", "pods", stdout={"items": []})
    assert env.images_check(env.hub).level == "fail"  # recent: still named by node
    env.layout.registry_log.write_text(json.dumps(rec("docker.io/library/nginx:1.27", 1.0))
                                       + "\n")
    assert env.images_check(env.hub) == Check("images", "ok", "no undeclared image requests")


def test_an_environment_from_an_older_mockyard_must_be_recreated(write_topology) -> None:
    env = env_for(write_topology)
    write_record(env, node_config=0)
    env._prepare_status()
    check = env.registry_check(env.hub, env.record())
    assert check.level == "fail" and "created by an older Mockyard" in check.detail
    with pytest.raises(MockyardError, match="older Mockyard") as ei:
        env.wire()
    assert ei.value.hint == "environments are recreate-only: run `mockyard down` then `mockyard up`"
    with pytest.raises(MockyardError, match="older Mockyard"):
        env.reload("app")


def test_registry_check_names_a_missing_proxy(write_topology) -> None:
    env = env_for(write_topology)
    write_record(env)
    runner = env.runner
    assert isinstance(runner, FakeRunner)
    runner.on("podman", "inspect", "my-loc-registry", rc=125)
    env._prepare_status()
    check = env.registry_check(env.hub, env.record())
    assert check == Check("registry", "fail", "registry proxy my-loc-registry is missing: no pod "
                          "can pull an image; run `mockyard up` to restart it")


# -- reload -------------------------------------------------------------------------------------
def deployment(*images: str, init: str | None = None) -> dict[str, object]:
    spec: dict[str, object] = {"containers": [{"name": f"c{i}", "image": img}
                                              for i, img in enumerate(images)]}
    if init:
        spec["initContainers"] = [{"name": "init", "image": init}]
    return {"spec": {"template": {"spec": spec}}}


LOCALS = {"registry.corp.example/team/app:1.2.3": "localhost/app:dev",
          "localhost/side:dev": "localhost/side:dev"}
D1 = "sha256:" + "1" * 64
D2 = "sha256:" + "2" * 64


def test_parse_workload() -> None:
    assert reload.parse_workload("app") == ("deployment", "app")
    assert reload.parse_workload("sts/db") == ("statefulset", "db")
    assert reload.parse_workload("db", "daemonset") == ("daemonset", "db")
    with pytest.raises(MockyardError, match="give a Deployment"):
        reload.parse_workload("job/x")


def test_plan_reload_sets_new_digests_only() -> None:
    obj = deployment("registry.corp.example/team/app:1.2.3", "python:3.12-alpine",
                     init="localhost/side:dev")
    plan = reload.plan_reload(obj, LOCALS, kind="deployment", name="app", namespace="default")
    assert [(t.container, t.ref, t.source, t.init) for t in plan.targets] == [
        ("init", "localhost/side:dev", "localhost/side:dev", True),
        ("c0", "registry.corp.example/team/app:1.2.3", "localhost/app:dev", False),
    ]
    assert plan.others == ["python:3.12-alpine"]
    digests = {"registry.corp.example/team/app:1.2.3": D1, "localhost/side:dev": D2}
    assert reload.set_image_args(plan, digests) == [
        f"init=localhost/side@{D2}", f"c0=registry.corp.example/team/app@{D1}"]
    # after that reload the workload names the digests: unchanged -> nothing to set (restart)
    pinned = deployment(f"registry.corp.example/team/app@{D1}", init=f"localhost/side@{D2}")
    plan2 = reload.plan_reload(pinned, LOCALS, kind="deployment", name="app",
                               namespace="default")
    assert len(plan2.targets) == 2 and reload.set_image_args(plan2, digests) == []
    # a new build of one of them
    assert reload.set_image_args(plan2, {**digests, "localhost/side:dev": D1}) == [
        f"init=localhost/side@{D1}"]


def test_plan_reload_without_a_local_image_fails_usefully() -> None:
    with pytest.raises(MockyardError) as ei:
        reload.plan_reload(deployment("python:3.12-alpine"), LOCALS, kind="deployment",
                           name="web", namespace="shop")
    assert ei.value.message.startswith("deployment/web in namespace shop uses no declared local "
                                       "image (its images: python:3.12-alpine; local images: ")
    assert ei.value.hint is not None and "local: true" in ei.value.hint


def test_manifest_head_and_parse() -> None:
    cmd = reload.manifest_head_command("http://my-x-registry:5000",
                                       "registry.corp.example/team/app:1.2.3")
    assert cmd[-1] == ("http://my-x-registry:5000/v2/team/app/manifests/1.2.3"
                       "?ns=registry.corp.example")
    assert reload.parse_head(f"HTTP/1.1 200 OK\r\nDocker-Content-Digest: {D1}\r\n") == (200, D1)
    assert reload.parse_head("HTTP/1.1 404 Not Found\r\n") == (404, None)


def test_reload_sets_the_image_then_waits(write_topology) -> None:
    env = env_for(write_topology)
    write_record(env)
    runner = env.runner
    assert isinstance(runner, FakeRunner)
    runner.on("get", "deployment", "app", stdout=deployment("localhost/app:dev"))
    runner.on("podman", "exec", NODE, "curl",
              stdout=f"HTTP/1.1 200 OK\r\nDocker-Content-Digest: {D1}\r\n")
    res = env.reload("app")
    assert res["action"] == "set image" and res["changed"] == [f"c0=localhost/app@{D1}"]
    assert runner.commands("set", "image", "deployment/app", f"c0=localhost/app@{D1}")
    assert runner.commands("rollout", "status", "deployment/app")
    runner.on("get", "deployment", "app", stdout=deployment(f"localhost/app@{D1}"))
    res = env.reload("app")
    assert res["action"] == "restart" and runner.commands("rollout", "restart", "deployment/app")
    runner.on("podman", "exec", NODE, "curl", stdout="HTTP/1.1 404 Not Found\r\n")
    with pytest.raises(MockyardError, match="not in the podman image store") as ei:
        env.reload("app")
    assert ei.value.hint == "build it: `podman build -t localhost/app:dev <context>`"


def test_an_image_the_profile_pins_by_digest_is_served_without_a_lock(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The legacy profile pins its arm64 pilot as `name:tag@sha256:<index>`; pods ask for the
    tag. With no lock file the tag must still resolve to that digest (the cache's ref table
    only knows tags that were fetched by tag)."""
    topo = tmp_path / "mockyard.yaml"
    topo.write_text(
        "schema: 1\nname: legacy-nolock\nclusters:\n"
        "  hub: {profile: legacy, roles: [hub]}\n"
        "  target-a: {profile: legacy, roles: [target]}\n")
    env = Environment.load(topo, workspace=tmp_path, runner=FakeRunner())
    assert env.lock is None
    env._node_platform = "linux/arm64"
    pilot = env.clusters["target-a"].profile.istio.native_pilot.image
    tagged, digest = pilot.ref.split("@")
    monkeypatch.setattr(type(env.fetcher.cache), "has", lambda self, d: d == digest)
    cached, declared, only = env.served_images()
    assert cached[tagged] == digest and tagged not in declared
    assert only[tagged] == [env.clusters["target-a"].node_name]
