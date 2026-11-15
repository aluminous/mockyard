"""Kind configs, kubeconfig construction, CoreDNS patching, NodePort aliases, registry, engine."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime
from ipaddress import IPv4Network
from pathlib import Path

import pytest
import yaml
from fakes import FakeRunner, fake_fetcher

from mockyard.cluster import dns, expose
from mockyard.cluster.engine import ContainerEngine, parse_ps_json
from mockyard.cluster.kind import ExtraMount, KindTool, kind_config
from mockyard.cluster.kubeconfig import (
    ClusterCredentials,
    build_kubeconfig,
    issue_credentials,
    kubeconfig_secret,
)
from mockyard.cluster.kubectl import Kubectl
from mockyard.cluster.network import Subnets
from mockyard.cluster.profiles import KindPin
from mockyard.cluster.registry import ClusterRecord, EnvRecord, load_record, save_record
from mockyard.cluster.topology import ExposeSpec, KubeconfigSpec
from mockyard.core.errors import MockyardError

SUBNETS = Subnets(IPv4Network("10.100.0.0/16"), IPv4Network("10.101.0.0/16"))


# -- kind --------------------------------------------------------------------------------------
def test_kind_config_structure(tmp_path: Path) -> None:
    mounts = [
        ExtraMount(tmp_path / "share", "/mockyard/share"),
        ExtraMount(tmp_path / "mocks", "/mockyard/mocks", read_only=True),
    ]
    cfg = kind_config(node_image="kindest/node:v1@sha256:abc", subnets=SUBNETS, mounts=mounts)
    assert cfg["kind"] == "Cluster" and cfg["apiVersion"] == "kind.x-k8s.io/v1alpha4"
    assert cfg["networking"] == {"podSubnet": "10.100.0.0/16", "serviceSubnet": "10.101.0.0/16"}
    (node,) = cfg["nodes"]
    assert node["role"] == "control-plane" and node["image"] == "kindest/node:v1@sha256:abc"
    assert node["extraMounts"] == [
        {"hostPath": str(tmp_path / "share"), "containerPath": "/mockyard/share"},
        {"hostPath": str(tmp_path / "mocks"), "containerPath": "/mockyard/mocks", "readOnly": True},
    ]
    assert "extraMounts" not in kind_config(node_image="x:y", subnets=SUBNETS)["nodes"][0]
    yaml.safe_load(yaml.safe_dump(cfg))  # serialisable


def _pin(content: bytes, platform: str = "darwin-arm64") -> KindPin:
    return KindPin(version="0.31.0", sha256={platform: hashlib.sha256(content).hexdigest()})


KIND_URL = "https://github.com/kubernetes-sigs/kind/releases/download/v0.31.0/kind-darwin-arm64"


def test_kind_tool_downloads_and_verifies(tmp_path: Path) -> None:
    fetcher = fake_fetcher(tmp_path / "cache", {KIND_URL: b"kind-binary"})
    tool = KindTool(
        _pin(b"kind-binary"), tmp_path, FakeRunner(), fetcher=fetcher, platform="darwin-arm64"
    )
    assert tool.verify() == "missing"
    path = tool.ensure()
    assert path == tmp_path / "bin" / "kind-v0.31.0"
    assert fetcher.curl.requested == [KIND_URL]
    assert path.stat().st_mode & 0o111
    tool.ensure()  # present and valid: no second download
    path.unlink()
    tool.ensure()  # from the cache, no request
    assert len(fetcher.curl.requested) == 1
    offline = fake_fetcher(tmp_path / "cache", offline=True)
    path.unlink()
    KindTool(_pin(b"kind-binary"), tmp_path, FakeRunner(), fetcher=offline,
             platform="darwin-arm64").ensure()
    assert path.is_file()


def test_kind_tool_rejects_bad_download(tmp_path: Path) -> None:
    tool = KindTool(
        _pin(b"good"),
        tmp_path,
        FakeRunner(),
        fetcher=fake_fetcher(tmp_path / "cache", {KIND_URL: b"evil"}),
        platform="darwin-arm64",
    )
    with pytest.raises(MockyardError, match="expected"):
        tool.ensure()
    assert not tool.path.exists()
    with pytest.raises(MockyardError, match="offline: kind 0.31.0 binary"):
        KindTool(_pin(b"good"), tmp_path, FakeRunner(), platform="darwin-arm64",
                 fetcher=fake_fetcher(tmp_path / "c2", offline=True)).ensure()


def test_kind_tool_mismatch_and_unknown_platform(tmp_path: Path) -> None:
    tool = KindTool(_pin(b"good"), tmp_path, FakeRunner(), platform="darwin-arm64")
    tool.path.parent.mkdir(parents=True)
    tool.path.write_bytes(b"tampered")
    assert tool.verify() == "mismatch"
    with pytest.raises(MockyardError, match="does not match"):
        tool.ensure()
    other = KindTool(_pin(b"good"), tmp_path, FakeRunner(), platform="plan9-mips")
    with pytest.raises(MockyardError, match="plan9-mips"):
        other.verify()


# -- kubeconfig --------------------------------------------------------------------------------
def test_build_kubeconfig_exact_context_names() -> None:
    spec = KubeconfigSpec(
        namespace="app",
        secret="kc",
        contexts={"prod-east": "ta", "prod-west": "tb"},
        current_context="prod-west",
    )
    creds = {
        "ta": ClusterCredentials("https://my-x-ta-control-plane:6443", "Q0FB", "tok-a"),
        "tb": ClusterCredentials("https://my-x-tb-control-plane:6443", "Q0FC", "tok-b"),
    }
    kc = build_kubeconfig(spec, creds)
    assert [c["name"] for c in kc["contexts"]] == ["prod-east", "prod-west"]
    assert [c["name"] for c in kc["clusters"]] == ["prod-east", "prod-west"]
    assert kc["current-context"] == "prod-west"
    east = kc["clusters"][0]["cluster"]
    assert east == {
        "server": "https://my-x-ta-control-plane:6443",
        "certificate-authority-data": "Q0FB",
    }
    assert kc["users"][1] == {"name": "prod-west", "user": {"token": "tok-b"}}
    assert kc["contexts"][0]["context"] == {"cluster": "prod-east", "user": "prod-east"}
    secret = kubeconfig_secret(spec, kc)
    assert secret["metadata"] == {
        "name": "kc",
        "namespace": "app",
        "labels": {"app.kubernetes.io/managed-by": "mockyard"},
    }
    assert yaml.safe_load(base64.b64decode(secret["data"]["config"])) == kc


def test_single_cluster_kubeconfig_maps_two_contexts_to_one_cluster() -> None:
    spec = KubeconfigSpec(namespace="app", secret="kc", contexts={"target-a": "m", "target-b": "m"})
    cred = ClusterCredentials("https://my-s-m-control-plane:6443", "Q0E=", "tok")
    kc = build_kubeconfig(spec, {"m": cred})
    assert [c["name"] for c in kc["contexts"]] == ["target-a", "target-b"]
    assert {c["cluster"]["server"] for c in kc["clusters"]} == {cred.server}
    assert kc["current-context"] == "target-a"


def test_issue_credentials_reads_token_and_registers_it_for_redaction(tmp_path: Path) -> None:
    runner = FakeRunner()
    token = "eyJhbGciOi.secret-token-value"
    secret = {"data": {"token": base64.b64encode(token.encode()).decode(), "ca.crt": "Q0E="}}
    runner.on("get", "secret", "mockyard-hub-token", stdout=secret)
    creds = issue_credentials(Kubectl(runner, tmp_path / "kc"), "my-x-ta-control-plane")
    assert creds == ClusterCredentials("https://my-x-ta-control-plane:6443", "Q0E=", token)
    applied = next(json.loads(i or "") for a, i in runner.calls if "apply" in a)
    kinds = [i["kind"] for i in applied["items"]]
    assert kinds == ["ServiceAccount", "ClusterRoleBinding", "Secret"]
    assert applied["items"][2]["type"] == "kubernetes.io/service-account-token"
    assert applied["items"][1]["roleRef"]["name"] == "cluster-admin"
    assert runner.redactor.redact(f"x {token}") == "x ***"


# -- CoreDNS -----------------------------------------------------------------------------------
KIND_COREFILE = """.:53 {
    errors
    health {
       lameduck 5s
    }
    ready
    kubernetes cluster.local in-addr.arpa ip6.arpa {
       pods insecure
       fallthrough in-addr.arpa ip6.arpa
       ttl 30
    }
    prometheus :9153
    forward . /etc/resolv.conf {
       max_concurrent 1000
    }
    cache 30
    loop
    reload
    loadbalance
}
"""
RULES = [
    dns.RewriteRule("release-api.corp.test", "my-demo-hub-control-plane"),
    dns.RewriteRule("auth.corp.test", "my-demo-hub-control-plane"),
]


def test_patch_corefile_adds_block_and_preserves_content() -> None:
    out = dns.patch_corefile(KIND_COREFILE, RULES)
    assert out.startswith(KIND_COREFILE)
    assert "release-api.corp.test:53 {" in out
    assert "rewrite name exact release-api.corp.test my-demo-hub-control-plane answer auto" in out
    assert out.index("auth.corp.test:53") < out.index("release-api.corp.test:53")  # sorted
    assert dns.managed_rules(out) == sorted(RULES)


def test_patch_corefile_is_idempotent_and_replaceable() -> None:
    once = dns.patch_corefile(KIND_COREFILE, RULES)
    assert dns.patch_corefile(once, RULES) == once
    assert dns.patch_corefile(once, list(reversed(RULES))) == once
    fewer = dns.patch_corefile(once, RULES[:1])
    assert "auth.corp.test" not in fewer and "release-api.corp.test" in fewer
    assert dns.patch_corefile(once, []) == KIND_COREFILE
    assert dns.patch_corefile(KIND_COREFILE, []) == KIND_COREFILE


def test_patch_corefile_keeps_user_blocks_after_ours() -> None:
    once = dns.patch_corefile(KIND_COREFILE, RULES)
    user = once + "example.org:53 {\n    forward . 8.8.8.8\n}\n"
    again = dns.patch_corefile(user, RULES[:1])
    assert "example.org:53" in again and again.count(dns.BEGIN) == 1
    assert again.startswith(KIND_COREFILE.rstrip("\n"))


def test_apply_rewrites_restarts_only_on_change(tmp_path: Path) -> None:
    runner = FakeRunner()
    state = {"Corefile": KIND_COREFILE}
    runner.on("get", "configmap", "coredns", fn=lambda a, i: (0, json.dumps({"data": state}), ""))

    def patch(argv: tuple[str, ...], _i: str | None) -> tuple[int, str, str]:
        state.update(json.loads(argv[argv.index("-p") + 1])["data"])
        return 0, "", ""

    runner.on("patch", "configmap", "coredns", fn=patch)
    old_pods = {"items": [{"metadata": {"name": "coredns-a"}}, {"metadata": {"name": "coredns-b"}}]}
    runner.on("get", "pods", "-l", "k8s-app=kube-dns", stdout=old_pods)
    image = {
        "spec": {
            "template": {
                "spec": {"containers": [{"image": "registry.k8s.io/coredns/coredns:v1.11.3"}]}
            }
        }
    }
    runner.on("get", "deployment", "coredns", stdout=image)
    k = Kubectl(runner, tmp_path / "kc")
    assert dns.apply_rewrites(k, RULES) is True
    order = [a for a, _ in runner.calls]
    restart = order.index(runner.commands("rollout", "restart", "deployment/coredns")[0])
    status = order.index(runner.commands("rollout", "status", "deployment/coredns")[0])
    (wait,) = runner.commands("wait", "pod/coredns-a", "pod/coredns-b", "--for=delete")
    assert restart < status < order.index(wait)  # old pods gone before anyone probes
    runner.calls.clear()
    assert dns.apply_rewrites(k, RULES) is False
    assert not runner.commands("rollout")


# -- expose ------------------------------------------------------------------------------------
SPEC = ExposeSpec(
    name="release-api",
    namespace="app",
    service="release-api",
    port=8080,
    node_port=30080,
    hostnames=["release-api.corp.test"],
)
SOURCE = {
    "metadata": {"name": "release-api", "namespace": "app"},
    "spec": {
        "type": "ClusterIP",
        "selector": {"app": "release-api"},
        "ports": [
            {"name": "m", "port": 9090, "targetPort": 9090},
            {"name": "http", "port": 8080, "targetPort": "http", "protocol": "TCP"},
        ],
    },
}


def test_build_alias_copies_selector_and_target_port() -> None:
    alias = expose.build_alias(SPEC, SOURCE)
    assert alias["metadata"]["name"] == "release-api-nodeport"
    assert alias["metadata"]["labels"]["mockyard.dev/expose"] == "release-api"
    assert alias["spec"]["type"] == "NodePort"
    assert alias["spec"]["selector"] == {"app": "release-api"}
    assert alias["spec"]["ports"] == [
        {
            "name": "exposed",
            "protocol": "TCP",
            "port": 8080,
            "targetPort": "http",
            "nodePort": 30080,
        }
    ]


def test_build_alias_problems() -> None:
    no_sel = {"spec": {"ports": [{"port": 8080}]}}
    with pytest.raises(expose.ExposeProblem, match="no selector"):
        expose.build_alias(SPEC, no_sel)
    with pytest.raises(expose.ExposeProblem, match=r"no port 8080 \(ports: 9090\)"):
        expose.build_alias(SPEC, {"spec": {"selector": {"a": "b"}, "ports": [{"port": 9090}]}})


def test_reconcile_pending_ready_and_prune(tmp_path: Path) -> None:
    runner = FakeRunner()
    k = Kubectl(runner, tmp_path / "kc")
    stale = {"items": [{"metadata": {"name": "old-nodeport", "namespace": "app"}}]}
    runner.on("get", "services", "--all-namespaces", stdout=stale)
    (pending,) = expose.reconcile(k, [SPEC])
    assert pending.state == "pending" and "not found" in pending.detail
    assert runner.commands("delete", "service", "old-nodeport")
    runner.on("get", "service", "release-api", stdout=SOURCE)
    (ready,) = expose.reconcile(k, [SPEC])
    assert ready.state == "ready"
    applied = [json.loads(i) for a, i in runner.calls if "apply" in a and i]
    assert any(it["kind"] == "Service" for doc in applied for it in doc["items"])


def test_expose_state_detects_stale_alias(tmp_path: Path) -> None:
    runner = FakeRunner()
    k = Kubectl(runner, tmp_path / "kc")
    runner.on("get", "service", "release-api", stdout=SOURCE)
    assert expose.expose_state(k, SPEC).state == "pending"
    alias = expose.build_alias(SPEC, SOURCE)
    runner.on("get", "service", "release-api-nodeport", stdout=alias)
    assert expose.expose_state(k, SPEC).state == "ready"
    changed = json.loads(json.dumps(SOURCE))
    changed["spec"]["selector"] = {"app": "other"}
    runner.on("get", "service", "release-api", stdout=changed)
    assert expose.expose_state(k, SPEC).state == "stale"


# -- registry ----------------------------------------------------------------------------------
def test_env_record_round_trip(tmp_path: Path) -> None:
    rec = EnvRecord(node_config=1, 
        name="demo",
        topology_path="/x/mockyard.yaml",
        topology_hash="abc",
        provider="podman",
        network="mockyard-demo",
        created_at=datetime(2026, 11, 12, tzinfo=UTC),
        tool_versions={"kind-0.31.0": "kind v0.31.0"},
        clusters={
            "hub": ClusterRecord(
                kind_name="my-demo-hub",
                node_name="my-demo-hub-control-plane",
                roles=["hub"],
                profile="modern",
                kubeconfig="/x/.mockyard/demo/kubeconfig/hub.yaml",
                pod_subnet="10.100.0.0/16",
                service_subnet="10.101.0.0/16",
                node_ip="10.89.0.2",
                kind_version="0.31.0",
                node_image="kindest/node:v1.31.14",
            )
        },
    )
    path = tmp_path / "env.json"
    save_record(path, rec)
    assert json.loads(path.read_text())["schema"] == 1
    assert load_record(path) == rec
    assert load_record(tmp_path / "missing.json") is None
    path.write_text("{not json")
    with pytest.raises(MockyardError) as ei:
        load_record(path)
    assert ei.value.hint and "--purge" in ei.value.hint


# -- engine ------------------------------------------------------------------------------------
def test_parse_ps_json_podman_and_docker() -> None:
    podman = json.dumps(
        [
            {
                "Names": ["my-demo-hub-control-plane"],
                "State": "running",
                "Networks": ["mockyard-demo"],
                "Labels": {"io.x-k8s.kind.cluster": "my-demo-hub"},
            }
        ]
    )
    docker = "\n".join(
        json.dumps(e)
        for e in [
            {
                "Names": "my-demo-ta-control-plane",
                "State": "exited",
                "Networks": "mockyard-demo",
                "Labels": "io.x-k8s.kind.cluster=my-demo-ta,io.x-k8s.kind.role=control-plane",
            },
        ]
    )
    runner = FakeRunner()
    runner.on("ps", stdout=podman)
    (hub,) = ContainerEngine("podman", runner).kind_nodes()
    assert (hub.name, hub.cluster, hub.running, hub.networks) == (
        "my-demo-hub-control-plane",
        "my-demo-hub",
        True,
        ("mockyard-demo",),
    )
    runner.on("ps", stdout=docker)
    (ta,) = ContainerEngine("docker", runner).kind_nodes()
    assert (ta.cluster, ta.running, ta.networks) == ("my-demo-ta", False, ("mockyard-demo",))
    assert parse_ps_json("") == []


def test_engine_kind_env_and_network(tmp_path: Path) -> None:
    runner = FakeRunner()
    eng = ContainerEngine("podman", runner)
    assert eng.kind_env("mockyard-x") == {
        "KIND_EXPERIMENTAL_PROVIDER": "podman",
        "KIND_EXPERIMENTAL_PODMAN_NETWORK": "mockyard-x",
    }
    assert (
        ContainerEngine("docker", runner).kind_env("n")["KIND_EXPERIMENTAL_DOCKER_NETWORK"] == "n"
    )
    runner.on("network", "inspect", rc=125, stderr="network not found")
    assert eng.ensure_network("mockyard-x") is True
    assert runner.commands("network", "create", "mockyard-x")
    assert eng.remove_network("mockyard-x") is False
