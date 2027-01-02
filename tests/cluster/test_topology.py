from __future__ import annotations

from ipaddress import IPv4Network
from pathlib import Path

import pytest
from fakes import EXAMPLES

from mockyard.cluster.network import allocate_subnets, default_subnets
from mockyard.cluster.profiles import load_profile, packaged_profiles, parse_profile
from mockyard.cluster.topology import load_topology, shape_hash
from mockyard.core.errors import TopologyError

BASE = """\
schema: 1
name: demo
clusters:
  hub: {roles: [hub]}
  target-a: {roles: [target]}
"""


def problems(write_topology, text: str) -> str:
    with pytest.raises(TopologyError) as ei:
        load_topology(write_topology(text))
    return "\n".join(ei.value.problems)


def test_three_cluster_example_loads() -> None:
    topo = load_topology(EXAMPLES / "three-cluster.yaml")
    assert topo.hub_key == "hub"
    assert list(topo.clusters) == ["hub", "target-a", "target-b"]
    assert topo.mounts.mocks == (EXAMPLES / "mocks").resolve()
    assert topo.kubeconfigs[0].contexts == {"target-a": "target-a", "target-b": "target-b"}
    assert topo.dns_clusters() == ["target-a", "target-b"]
    assert topo.expose[0].alias_name == "release-api-nodeport"


def test_single_cluster_example_loads() -> None:
    topo = load_topology(EXAMPLES / "single-cluster.yaml")
    assert topo.hub_key == "main"
    assert topo.dns_clusters() == ["main"]  # hub that is also a target resolves its hostnames
    assert topo.kubeconfigs[0].effective_current_context == "target-a"
    assert topo.kubeconfigs[0].key == "config"


def test_defaults(write_topology) -> None:
    topo = load_topology(write_topology(BASE))
    assert topo.runtime.provider == "podman"
    assert topo.clusters["hub"].profile == "modern"
    assert topo.kubeconfigs == [] and topo.expose == [] and topo.mounts.mocks is None


@pytest.mark.parametrize(
    "text, expected",
    [
        (BASE + "extra: 1\n", "extra: unknown key"),
        (BASE.replace("schema: 1\n", ""), "schema: required key is missing"),
        (BASE.replace("schema: 1", "schema: 2"), "unsupported schema 2"),
        (
            BASE.replace("[target]", "[hub]"),
            "exactly one cluster must have role 'hub' (found: hub, target-a)",
        ),
        (BASE.replace("[hub]", "[target]"), "found: none"),
        (
            BASE.replace("roles: [hub]", "roles: [hub], color: red"),
            "clusters.hub.color: unknown key",
        ),
        (BASE.replace("[target]", "[spoke]"), "clusters.target-a.roles.0"),
        (BASE.replace("[target]", "[]"), "clusters.target-a.roles"),
        (BASE.replace("name: demo", "name: Demo"), "environment name 'Demo'"),
        (BASE.replace("target-a:", "Target:"), "cluster key 'Target'"),
        (BASE.replace("name: demo", "name: " + "x" * 40), "at most 45"),
        ("- a\n- b\n", "expected a mapping"),
        ("schema: [1\n", "not valid YAML"),
    ],
)
def test_validation_messages(write_topology, text: str, expected: str) -> None:
    assert expected in problems(write_topology, text)


def test_kubeconfig_validation(write_topology) -> None:
    kc = BASE + "kubeconfigs:\n  - {namespace: app, secret: kc, contexts: {target-a: nope}}\n"
    assert "kubeconfigs[0].contexts.target-a: unknown cluster 'nope'" in problems(
        write_topology, kc
    )
    kc = BASE + (
        "kubeconfigs:\n  - {namespace: app, secret: kc, contexts: {a: target-a}, "
        "current_context: b}\n"
    )
    assert "current_context 'b' is not one of the contexts (a)" in problems(write_topology, kc)
    kc = BASE + "kubeconfigs:\n  - {namespace: app, secret: kc, contexts: {}}\n"
    assert "kubeconfigs.0.contexts" in problems(write_topology, kc)
    dup = "  - {namespace: app, secret: kc, contexts: {a: target-a}}\n"
    assert "Secret app/kc repeats" in problems(write_topology, BASE + "kubeconfigs:\n" + dup * 2)


def test_expose_validation(write_topology) -> None:
    entry = (
        "  - {{name: {n}, namespace: app, service: s, port: 80, node_port: {p}, "
        "hostnames: [{h}]}}\n"
    )
    text = BASE + "expose:\n" + entry.format(n="a", p=30080, h="a.corp.test")
    assert load_topology(write_topology(text)).expose[0].node_port == 30080
    bad_port = BASE + "expose:\n" + entry.format(n="a", p=8080, h="a.corp.test")
    assert "expose.0.node_port: Input should be greater than or equal to 30000" in problems(
        write_topology, bad_port
    )
    dup = (
        BASE
        + "expose:\n"
        + entry.format(n="a", p=30080, h="a.t")
        + entry.format(n="b", p=30080, h="b.t")
    )
    assert "node_port 30080 is already used by a" in problems(write_topology, dup)
    duph = (
        BASE
        + "expose:\n"
        + entry.format(n="a", p=30080, h="x.t")
        + entry.format(n="b", p=30081, h="x.t")
    )
    assert "hostnames: x.t is already used by a" in problems(write_topology, duph)
    badh = BASE + "expose:\n" + entry.format(n="a", p=30080, h="Bad_Host")
    assert "not a valid lowercase DNS name" in problems(write_topology, badh)


def test_mocks_path_resolves_relative_to_file(write_topology, tmp_path: Path) -> None:
    (tmp_path / "my-mocks").mkdir()
    topo = load_topology(write_topology(BASE + "mounts: {mocks: my-mocks}\n"))
    assert topo.mounts.mocks == (tmp_path / "my-mocks").resolve()
    assert "directory not found" in problems(write_topology, BASE + "mounts: {mocks: absent}\n")


def test_missing_file_has_hint(tmp_path: Path) -> None:
    with pytest.raises(TopologyError) as ei:
        load_topology(tmp_path / "nope.yaml")
    assert ei.value.hint and "-f" in ei.value.hint


# -- subnets -----------------------------------------------------------------------------------
def test_subnet_scheme() -> None:
    assert default_subnets(0).pod == IPv4Network("10.100.0.0/16")
    assert default_subnets(0).service == IPv4Network("10.101.0.0/16")
    assert default_subnets(2).pod == IPv4Network("10.120.0.0/16")
    assert default_subnets(15).service == IPv4Network("10.251.0.0/16")
    with pytest.raises(ValueError):
        default_subnets(16)


def test_subnet_overrides_and_overlap(write_topology) -> None:
    text = BASE.replace("roles: [target]", "roles: [target], pod_subnet: 10.200.0.0/16")
    topo = load_topology(write_topology(text))
    s = topo.subnets()
    assert s["target-a"].pod == IPv4Network("10.200.0.0/16")
    assert s["target-a"].service == IPv4Network("10.111.0.0/16")  # default kept
    clash = BASE.replace("roles: [target]", "roles: [target], pod_subnet: 10.100.128.0/17")
    assert "clusters.target-a.pod_subnet 10.100.128.0/17 overlaps 10.100.0.0/16" in problems(
        write_topology, clash
    )


def test_too_many_clusters_without_overrides() -> None:
    clusters = [(f"c{i}", None, None) for i in range(17)]
    with pytest.raises(ValueError, match="clusters.c16"):
        allocate_subnets(clusters)


# -- profiles and hash -------------------------------------------------------------------------
def test_modern_profile() -> None:
    p = load_profile("modern", Path("."))
    assert "modern" in packaged_profiles()
    assert p.kind.version == "0.31.0"
    assert p.kind.sha256["darwin-arm64"].startswith("88bf554f")
    assert p.node_image.startswith("kindest/node:v1.31.14@sha256:6f86cf50")
    assert p.argo_rollouts and p.argo_rollouts.version == "1.8.3"
    assert p.argo_rollouts.images == ["quay.io/argoproj/argo-rollouts:v1.8.3"]
    assert p.istio and sorted(p.istio.artifacts) == ["base", "gateway", "istiod"]
    legacy = load_profile("legacy", Path("."))
    assert legacy.kind.version == "0.17.0" and legacy.node_image.startswith("kindest/node:v1.21.14")
    assert legacy.istio and legacy.istio.version == "1.10.6"
    assert sorted(legacy.istio.artifacts) == ["release"] and legacy.istio.native_pilot
    assert legacy.istio.native_pilot.image.tagged == (
        "ghcr.io/aluminous/cloud-backports/istio-pilot:1.10.6")


def test_profile_from_file_and_errors(tmp_path: Path, write_topology) -> None:
    good = load_profile("modern", Path("."))
    data = good.model_dump(by_alias=True)
    data["name"] = "custom"
    data["argo_rollouts"] = {"version": "1.8.3"}
    data["istio"] = None
    import yaml

    (tmp_path / "profiles").mkdir()
    (tmp_path / "profiles" / "custom.yaml").write_text(yaml.safe_dump(data))
    p = load_profile("profiles/custom.yaml", tmp_path)
    assert p.name == "custom" and p.argo_rollouts and p.argo_rollouts.version == "1.8.3"
    with pytest.raises(TopologyError, match="available: legacy, modern"):
        load_profile("ancient", tmp_path)
    data["kind"]["sha256"]["darwin-arm64"] = "xyz"
    (tmp_path / "bad.yaml").write_text(yaml.safe_dump(data))
    with pytest.raises(TopologyError, match="kind.sha256"):
        load_profile("bad.yaml", tmp_path)


def test_cgroup_driver(write_topology) -> None:
    default = load_topology(write_topology(BASE))
    explicit = load_topology(write_topology(BASE + "runtime: {cgroup_driver: systemd}\n"))
    changed = load_topology(write_topology(BASE + "runtime: {cgroup_driver: cgroupfs}\n"))
    assert default.runtime.cgroup_driver == "systemd"
    assert changed.runtime.cgroup_driver == "cgroupfs"
    assert "runtime.cgroup_driver: Input should be 'systemd' or 'cgroupfs'" in problems(
        write_topology, BASE + "runtime: {cgroup_driver: systemdd}\n")
    profile = parse_profile(
        "schema: 1\nname: fixed\nnode_image: kindest/node:v1\n"
        f"kind: {{version: 0.31.0, sha256: {{linux-arm64: {'a' * 64}}}}}\n", "test")
    d, e, c = (shape_hash(t, dict.fromkeys(t.clusters, profile))
               for t in (default, explicit, changed))
    assert d == e != c  # recreate-only
    # recorded before the setting existed: such an environment must not need recreating
    assert d == "7a0d7229181cfce855ea2eeae5e52e91c48c7ddc349a5f49b5cb3eb5c6508dd7"


def test_shape_hash_ignores_wiring(write_topology) -> None:
    profiles_for = lambda t: {k: load_profile(c.profile, t.base_dir) for k, c in t.clusters.items()}  # noqa: E731
    t1 = load_topology(write_topology(BASE))
    wired = (
        BASE + "expose:\n  - {name: a, namespace: app, service: s, port: 80, node_port: 30080}\n"
    )
    t2 = load_topology(write_topology(wired, "b.yaml"))
    t3 = load_topology(
        write_topology(
            BASE.replace("[target]", "[target, hub]").replace("roles: [hub]", "roles: [target]"),
            "c.yaml",
        )
    )
    h1, h2, h3 = (shape_hash(t, profiles_for(t)) for t in (t1, t2, t3))
    assert h1 == h2
    assert h1 != h3
    assert shape_hash(t1.renamed("other"), profiles_for(t1)) != h1
