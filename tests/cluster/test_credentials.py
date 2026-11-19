"""Least-privilege `kubeconfigs` entries: service account, RBAC, files Secret, rotation, can-i,
and the fail-fast checks of hub_setup (namespace order, app.port)."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from fakes import FakeRunner

from mockyard.cli import main as cli_main
from mockyard.cluster.environment import Environment
from mockyard.cluster.kubeconfig import service_account_manifests
from mockyard.cluster.registry import EnvRecord, save_record
from mockyard.cluster.topology import RbacSpec, ServiceAccountRef, load_topology
from mockyard.core.errors import MockyardError, TopologyError

CA_PEM = b"-----BEGIN CERTIFICATE-----\nca\n-----END CERTIFICATE-----\n"
CA = base64.b64encode(CA_PEM).decode()

THREE = """schema: 1
name: creds
clusters:
  hub:      {profile: modern, roles: [hub], components: []}
  target-a: {profile: modern, roles: [target], components: []}
  target-b: {profile: legacy, roles: [target], components: []}
kubeconfigs:
  - namespace: app
    secret: admin-kubeconfig
    contexts: {a: target-a}
  - namespace: app
    secret: reader-kubeconfig
    files: reader-clusters
    contexts: {prod-a: target-a, prod-b: target-b}
    service_account: {namespace: reader, name: reader}
    rbac:
      rules: [{apiGroups: [""], resources: [configmaps], verbs: [get, list]}]
      namespaces: [demo]
"""


def _env(tmp_path: Path, runner: FakeRunner, text: str = THREE, **files: str) -> Environment:
    for name, body in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(body)
    (tmp_path / "mockyard.yaml").write_text(text)
    return Environment.load(tmp_path / "mockyard.yaml", workspace=tmp_path, runner=runner)


def _tokens(runner: FakeRunner, secret: str, value: str) -> None:
    runner.on("get", "secret", secret,
              stdout={"data": {"token": base64.b64encode(value.encode()).decode(), "ca.crt": CA}})


class FakeTokens:
    """Token Secrets of service accounts per cluster (by kubeconfig): created by apply (token
    `<sa>-<n>`, n counting per cluster), listed by label, read, deleted."""

    def __init__(self, runner: FakeRunner) -> None:
        self.secrets: dict[str, dict[str, str]] = {}  # kubeconfig -> {secret: token}
        self.made: dict[str, int] = {}
        runner.on("apply", fn=self.apply)
        runner.on("get", "secret", fn=lambda a, i: (self.list if "-l" in a else self.get)(a, i))
        runner.on("delete", "secret", fn=self.delete)

    @staticmethod
    def kc(argv: tuple[str, ...]) -> str:
        return argv[argv.index("--kubeconfig") + 1]

    def apply(self, argv: tuple[str, ...], i: str | None) -> tuple[int, str, str]:
        doc = json.loads(i or "{}")
        for o in doc.get("items") or [doc]:
            sa = ((o.get("metadata") or {}).get("labels") or {}).get("mockyard.io/token-for")
            if o.get("kind") == "Secret" and sa:
                k = self.kc(argv)
                self.made[k] = self.made.get(k, 0) + 1
                self.secrets.setdefault(k, {})[o["metadata"]["name"]] = f"{sa}-{self.made[k]}"
        return 0, "", ""

    def list(self, argv: tuple[str, ...], i: str | None) -> tuple[int, str, str]:
        names = list(self.secrets.get(self.kc(argv), {}))
        return 0, json.dumps({"items": [{"metadata": {"name": n, "creationTimestamp": f"{j}"}}
                                        for j, n in enumerate(names)]}), ""

    def get(self, argv: tuple[str, ...], i: str | None) -> tuple[int, str, str]:
        name = argv[argv.index("secret") + 1]
        token = self.secrets.get(self.kc(argv), {}).get(name)
        if token is None:
            return 0, "", ""
        return 0, json.dumps({"data": {"token": base64.b64encode(token.encode()).decode(),
                                       "ca.crt": CA}}), ""

    def delete(self, argv: tuple[str, ...], i: str | None) -> tuple[int, str, str]:
        self.secrets.get(self.kc(argv), {}).pop(argv[argv.index("secret") + 1], None)
        return 0, "", ""


def _applied(runner: FakeRunner) -> list[dict]:
    return [o for a, i in runner.calls if "apply" in a and i
            for o in (json.loads(i).get("items") or [json.loads(i)])]


# -- topology ----------------------------------------------------------------------------------
@pytest.mark.parametrize("extra, message", [
    ("    rbac: {rules: [{verbs: [get]}]}\n", "`rbac` needs `service_account`"),
    ("    service_account: {namespace: r, name: r}\n    rbac: {}\n", "either `rules`"),
    ("    service_account: {namespace: r, name: r}\n"
     "    rbac: {rules: [{verbs: [get]}], role: {name: x}}\n", "not both"),
    ("    service_account: {namespace: r, name: r}\n"
     "    rbac: {role: {kind: Role, name: x}}\n", "list the `namespaces`"),
    ("    service_account: {namespace: r, name: r}\n    rbac: {rules: [{resources: [x]}]}\n",
     "needs `verbs`"),
    ("    service_account: {namespace: kube-system, name: mockyard-hub}\n", "Mockyard's own"),
    ("    files: kc\n", "also the kubeconfig `secret`"),
])
def test_entry_validation(write_topology, extra: str, message: str) -> None:
    path = write_topology("schema: 1\nname: x\nclusters:\n  m: {roles: [hub, target]}\n"
                          "kubeconfigs:\n  - namespace: app\n    secret: kc\n"
                          "    contexts: {a: m}\n" + extra)
    with pytest.raises(TopologyError) as e:
        load_topology(path)
    assert message in str(e.value)


def test_files_secret_must_not_repeat_another_entrys_secret(write_topology) -> None:
    path = write_topology("schema: 1\nname: x\nclusters:\n  m: {roles: [hub, target]}\n"
                          "kubeconfigs:\n  - {namespace: app, secret: one, contexts: {a: m}}\n"
                          "  - {namespace: app, secret: two, files: one, contexts: {a: m}}\n")
    with pytest.raises(TopologyError, match="Secret app/one repeats"):
        load_topology(path)


# -- manifests ---------------------------------------------------------------------------------
def test_default_entry_stays_cluster_admin() -> None:
    kinds = [(o["kind"], o["metadata"]["name"]) for o in service_account_manifests()]
    assert kinds == [("ServiceAccount", "mockyard-hub"), ("ClusterRoleBinding", "mockyard-hub"),
                     ("Secret", "mockyard-hub-token")]


def test_inline_rules_in_namespaces() -> None:
    sa = ServiceAccountRef(namespace="reader", name="reader")
    rules = [{"apiGroups": [""], "resources": ["configmaps"], "verbs": ["get"]}]
    objs = service_account_manifests(sa, RbacSpec(rules=rules, namespaces=["demo"]))
    assert [(o["kind"], o["metadata"].get("namespace"), o["metadata"]["name"]) for o in objs] == [
        ("Namespace", None, "reader"), ("ServiceAccount", "reader", "reader"),
        ("ClusterRole", None, "mockyard:reader:reader"), ("Namespace", None, "demo"),
        ("RoleBinding", "demo", "mockyard:reader:reader")]
    assert objs[2]["rules"] == rules
    assert objs[4]["roleRef"] == {"apiGroup": "rbac.authorization.k8s.io",
                                  "kind": "ClusterRole", "name": "mockyard:reader:reader"}
    assert objs[4]["subjects"] == [{"kind": "ServiceAccount", "name": "reader",
                                    "namespace": "reader"}]


def test_user_role_is_bound_cluster_wide_without_namespaces() -> None:
    sa = ServiceAccountRef(namespace="p", name="promoter")
    objs = service_account_manifests(sa, RbacSpec(role={"name": "promoter-rollouts"}))
    crb = next(o for o in objs if o["kind"] == "ClusterRoleBinding")
    assert crb["roleRef"]["name"] == "promoter-rollouts"
    assert not any(o["kind"] == "ClusterRole" for o in objs)
    # No rbac: the service account only (your manifests bind it); its token Secret is made
    # by issue_credentials.
    assert [o["kind"] for o in service_account_manifests(sa)] == ["Namespace", "ServiceAccount"]


# -- wiring ------------------------------------------------------------------------------------
def test_wire_writes_kubeconfig_and_files_with_the_service_account_token(tmp_path: Path) -> None:
    runner = FakeRunner()
    tokens = FakeTokens(runner)
    _tokens(runner, "mockyard-hub-token", "admin-token")
    env = _env(tmp_path, runner)
    from mockyard.cluster.wiring import WiringReport

    report = WiringReport()
    assert env._wire_kubeconfigs(report) == ["app/admin-kubeconfig", "app/reader-kubeconfig"]
    assert report.credential_files == ["app/reader-clusters"]
    secrets = {o["metadata"]["name"]: o for o in _applied(runner) if o["kind"] == "Secret"
               and o["metadata"].get("namespace") == "app"}
    admin = yaml.safe_load(base64.b64decode(secrets["admin-kubeconfig"]["data"]["config"]))
    assert {u["user"]["token"] for u in admin["users"]} == {"admin-token"}
    reader = yaml.safe_load(base64.b64decode(secrets["reader-kubeconfig"]["data"]["config"]))
    assert {u["user"]["token"] for u in reader["users"]} == {"reader-1"}
    files = {k: base64.b64decode(v) for k, v in secrets["reader-clusters"]["data"].items()}
    assert files == {
        "prod-a.ca.crt": CA_PEM, "prod-a.server": b"https://my-creds-target-a-control-plane:6443",
        "prod-a.token": b"reader-1",
        "prod-b.ca.crt": CA_PEM, "prod-b.server": b"https://my-creds-target-b-control-plane:6443",
        "prod-b.token": b"reader-1"}
    # The service account, its namespace and binding exist in both of its clusters, before
    # any user manifest: nothing waits for target_setup.
    for key in ("target-a", "target-b"):
        kc = str(env.cluster(key).kubeconfig)
        objs = [o for a, i in runner.calls if kc in a and "apply" in a and i
                for o in json.loads(i).get("items", [])]
        assert ("ServiceAccount", "reader") in {(o["kind"], o["metadata"]["name"]) for o in objs}
    hub = str(env.hub.kubeconfig)
    assert not any(hub in a and "token-for=reader" in a for a, _ in runner.calls)
    # A second wire keeps the token (no new Secret).
    env._wire_kubeconfigs()
    assert all(len(v) == 1 for v in tokens.secrets.values()) and set(tokens.made.values()) == {1}


def test_missing_user_role_fails_naming_the_entry(tmp_path: Path) -> None:
    text = THREE.replace(
        "      rules: [{apiGroups: [\"\"], resources: [configmaps], verbs: [get, list]}]\n",
        "      role: {name: reader-role}\n")
    runner = FakeRunner()
    env = _env(tmp_path, runner, text)
    with pytest.raises(MockyardError) as e:
        env._check_roles(timeout=0.1)
    assert "kubeconfigs[1].rbac.role: ClusterRole reader-role not found in cluster target-a" \
        in e.value.message
    assert "target_setup" in (e.value.hint or "")
    runner.on("get", "clusterrole", "reader-role", stdout={"kind": "ClusterRole"})
    env._check_roles(timeout=0.1)


# -- host files, rotation, can-i ----------------------------------------------------------------
def _running(env: Environment, runner: FakeRunner) -> None:
    save_record(env.layout.env_json, EnvRecord(
        node_config=1, name=env.name, topology_path=None, topology_hash="x",
        provider="podman", network=env.network, created_at=datetime.now(UTC), clusters={}))
    for i, key in enumerate(env.clusters):
        h = env.cluster(key)
        h.kubeconfig.parent.mkdir(parents=True, exist_ok=True)
        h.kubeconfig.write_text(yaml.safe_dump({
            "current-context": "k", "contexts": [{"name": "k", "context": {"cluster": "k"}}],
            "clusters": [{"name": "k", "cluster": {"server": f"https://127.0.0.1:4100{i}"}}]}))


def test_host_files_and_rotation(tmp_path: Path) -> None:
    runner = FakeRunner()
    tokens = FakeTokens(runner)
    _tokens(runner, "mockyard-hub-token", "admin-token")
    env = _env(tmp_path, runner)
    _running(env, runner)
    env._wire_kubeconfigs()  # the first tokens
    folder = env.host_credential_files("app/reader-clusters")
    assert folder == env.layout.kubeconfig_dir / "app.reader-clusters"
    assert folder.stat().st_mode & 0o777 == 0o700
    assert (folder / "prod-a.token").read_text() == "reader-1"
    assert (folder / "prod-b.server").read_text() == "https://127.0.0.1:41002"
    assert (folder / "prod-a.token").stat().st_mode & 0o777 == 0o600
    host_kc = env.host_kubeconfig("app/reader-kubeconfig")

    res = env.rotate_credentials("app/reader-kubeconfig")
    assert res["rotated"] == ["target-a", "target-b"]
    assert sorted(res["host_files"]) == sorted([str(host_kc), str(folder)])
    assert (folder / "prod-a.token").read_text() == "reader-2"
    assert "token: reader-2" in host_kc.read_text()
    # A new Secret name per token (a re-created name would carry the same token), the old
    # one deleted in both clusters.
    assert [len(v) for v in tokens.secrets.values()] == [1, 1]
    assert len(runner.commands("delete", "secret", "-n", "reader")) == 2
    env.rotate_credentials("app/reader-kubeconfig", revoke=True)
    assert [len(v) for v in tokens.secrets.values()] == [0, 0]
    with pytest.raises(MockyardError, match="cluster-admin account"):
        env.rotate_credentials("app/admin-kubeconfig")


def test_can_i_impersonates_the_service_account(tmp_path: Path, capsys) -> None:
    runner = FakeRunner()
    runner.on("auth", "can-i", "--list", stdout="Resources   Verbs\nconfigmaps  [get list]\n")
    env = _env(tmp_path, runner)
    out = env.can_i("app/reader-kubeconfig", context="prod-b", namespace="demo")
    assert "configmaps" in out["prod-b"]
    [cmd] = runner.commands("auth", "can-i")
    assert "--as=system:serviceaccount:reader:reader" in cmd and cmd[-2:] == ("-n", "demo")
    assert str(env.cluster("target-b").kubeconfig) in cmd
    with pytest.raises(MockyardError, match="no context 'nope'"):
        env.can_i("app/reader-kubeconfig", context="nope")


def test_cli_kubeconfig_actions_need_an_entry(tmp_path: Path, capsys) -> None:
    (tmp_path / "mockyard.yaml").write_text(THREE)
    code = cli_main(["kubeconfig", "hub", "--files", "-f", str(tmp_path / "mockyard.yaml")])
    assert code != 0
    assert "act on a kubeconfigs entry" in capsys.readouterr().err


# -- hub_setup checks --------------------------------------------------------------------------
SOLO = """schema: 1
name: solo
clusters:
  main: {profile: modern, roles: [hub, target], components: []}
target_setup: [setup/rbac.yaml]
hub_setup: [hub/app.yaml]
"""
RBAC = "apiVersion: v1\nkind: Namespace\nmetadata: {name: reader}\n"
APP = """apiVersion: v1
kind: Secret
metadata: {name: creds, namespace: reader}
---
apiVersion: v1
kind: Service
metadata: {name: promoter, namespace: promoter}
spec: {ports: [{port: 80}]}
"""


def test_hub_setup_in_a_namespace_only_target_setup_creates(tmp_path: Path) -> None:
    env = _env(tmp_path, FakeRunner(), SOLO, **{"setup/rbac.yaml": RBAC, "hub/app.yaml": APP})
    with pytest.raises(TopologyError) as e:
        env.check()
    [problem] = e.value.problems
    assert problem.startswith("hub_setup[0]: Secret reader/creds is in namespace 'reader', "
                              "which only target_setup creates (rbac.yaml): hub_setup is "
                              "applied before target_setup")
    # Fixed by declaring the namespace in hub_setup.
    (tmp_path / "hub/app.yaml").write_text(RBAC + "---\n" + APP)
    _env(tmp_path, FakeRunner(), SOLO).check()


def test_app_port_the_service_does_not_have(tmp_path: Path) -> None:
    text = SOLO.replace("target_setup: [setup/rbac.yaml]\n", "") + (
        "app: {name: promoter, namespace: promoter, service: promoter, port: 8080}\n")
    env = _env(tmp_path, FakeRunner(), text,
               **{"hub/app.yaml": RBAC + "---\n" + APP.split("---\n")[1]})
    with pytest.raises(TopologyError) as e:
        env.check()
    assert e.value.problems == ["app.port: Service promoter/promoter (hub_setup[0]) has no port "
                                "8080 (its ports: 80)"]


def test_topology_check_reports_both(tmp_path: Path) -> None:
    from mockyard.cluster.topology_check import check_topology

    text = SOLO + "app: {name: promoter, namespace: promoter, service: promoter, port: 8080}\n"
    _env(tmp_path, FakeRunner(), text, **{"setup/rbac.yaml": RBAC, "hub/app.yaml": APP})
    report = check_topology(tmp_path / "mockyard.yaml")
    assert sorted(p.key for p in report.problems) == ["app.port", "hub_setup[0]"]


def test_backend_fails_fast_on_a_missing_app_port() -> None:
    from types import SimpleNamespace

    from mockyard.testing.backend import BackendError, check_app_service

    runner = FakeRunner()
    runner.on("get", "service", "promoter", stdout={"spec": {"ports": [{"port": 80}]}})
    from mockyard.cluster.kubectl import Kubectl

    k = Kubectl(runner, Path("/nonexistent"))
    spec = SimpleNamespace(service="promoter", namespace="promoter", port=8080)
    with pytest.raises(BackendError, match="has no port 8080 \\(its ports: 80\\)"):
        check_app_service(k, spec)
    check_app_service(k, SimpleNamespace(service="promoter", namespace="promoter", port=80))


def test_yard_credentials_facade(tmp_path: Path) -> None:
    from mockyard.testing.credentials import YardCredentials

    runner = FakeRunner()
    runner.on("auth", "can-i", "--list", stdout="configmaps  [get]\n")
    creds = YardCredentials(_env(tmp_path, runner), "app/reader-clusters")  # by its files
    assert creds.ref == "app/reader-kubeconfig"
    assert creds.contexts == {"prod-a": "target-a", "prod-b": "target-b"}
    assert creds.can_i("prod-a", namespace="demo") == "configmaps  [get]\n"
