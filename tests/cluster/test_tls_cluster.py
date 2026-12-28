"""HTTPS in a cluster (docs/tls.md, "In a cluster"): the environment CA on the host, Secret
`mockyard-ca` for the emulator Pod, ConfigMap `mockyard-ca` in every namespace, port 443 on the
emulator Services and the target aliases, the probe's `tls:` check, and `status`."""

from __future__ import annotations

import json
import shutil
import socket
import ssl
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import certifi
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fakes import EXAMPLES, REPO, FakeRunner

from mockyard.cluster import env_ca, probe
from mockyard.cluster.emulators import manifests, plan, target_alias
from mockyard.cluster.environment import Environment
from mockyard.core.ca import load_or_create, mint_leaf

STANDIN = REPO / "examples" / "standin"
MOCKS = EXAMPLES / "mocks"
IMAGE = "localhost/mockyard/emulators:0.0.1-abc"


def _by_name(objs: list[dict[str, Any]], kind: str, name: str) -> dict[str, Any]:
    return next(o for o in objs if o["kind"] == kind and o["metadata"]["name"] == name)


def test_manifests_with_the_ca_mount_the_secret_and_open_443(tmp_path: Path) -> None:
    ca = load_or_create(tmp_path / "ca")
    objs = manifests(plan(IMAGE, STANDIN / "config", MOCKS), ca)
    secret = _by_name(objs, "Secret", "mockyard-ca")
    assert secret["metadata"]["namespace"] == "mockyard-system"
    assert set(secret["data"]) == {"ca.pem", "ca-key.pem"}
    assert [o["kind"] for o in objs][:3] == ["Namespace", "Secret", "Deployment"]
    template = _by_name(objs, "Deployment", "emulators")["spec"]["template"]
    assert template["metadata"]["annotations"] == {env_ca.FINGERPRINT: ca.fingerprint}
    pod = template["spec"]
    assert {"name": "ca", "secret": {"secretName": "mockyard-ca", "defaultMode": 0o400}} \
        in pod["volumes"]
    by = {c["name"]: c for c in pod["containers"]}
    for name, port in (("ghes", 7301), ("mocks", 7302)):
        assert by[name]["args"][-2:] == ["--ca-dir", "/mockyard/ca"]
        assert {"name": "ca", "mountPath": "/mockyard/ca", "readOnly": True} \
            in by[name]["volumeMounts"]
        assert {"name": "https", "containerPort": port + 100} in by[name]["ports"]
        svc = _by_name(objs, "Service", name)
        assert {"name": "https", "port": 443, "targetPort": port + 100} in svc["spec"]["ports"]
    assert "--ca-dir" not in by["control"]["args"]  # control is HTTP only
    assert all(p["port"] != 443 for p in _by_name(objs, "Service", "control")["spec"]["ports"])


def test_manifests_without_a_ca_are_unchanged() -> None:
    objs = manifests(plan(IMAGE, STANDIN / "config", MOCKS))
    assert not any(o["kind"] == "Secret" for o in objs)
    assert all(p["port"] != 443 for o in objs if o["kind"] == "Service"
               for p in o["spec"]["ports"])


def test_tls_claims_open_on_the_mocks_service_and_target_alias(tmp_path: Path) -> None:
    mocks = tmp_path / "mocks"
    shutil.copytree(MOCKS / "inventory", mocks / "inventory")
    (mocks / "vendor").mkdir()
    (mocks / "vendor" / "mock.yaml").write_text(
        "name: vendor\nhostnames: [api.vendor.test, 'https://api.vendor.test:8443', "
        "api.vendor.test:9090]\n")
    (mocks / "vendor" / "mock.py").write_text(
        "from mockyard.mocks import Mock\nmock = Mock('vendor')\n")
    p = plan(IMAGE, STANDIN / "config", mocks)
    mc = p.component("mocks")
    assert mc and mc.ports == (9090,) and mc.tls_ports == (8443,)
    svc = _by_name(manifests(p, load_or_create(tmp_path / "ca")), "Service", "mocks")
    ports = {q["name"]: (q["port"], q["targetPort"]) for q in svc["spec"]["ports"]}
    assert ports["https"] == (443, 7402) and ports["t8443"] == (8443, 7402)
    assert ports["p9090"] == (9090, 7302) and ports["http"] == (80, 7302)
    svc, ep = target_alias("mocks", "10.89.0.5", 30302, mc.ports, mc.tls_ports)
    assert svc["spec"]["ports"] == [
        {"name": "http", "port": 80, "targetPort": 30302},
        {"name": "p9090", "port": 9090, "targetPort": 30302},
        {"name": "https", "port": 443, "targetPort": 30402},
        {"name": "t8443", "port": 8443, "targetPort": 30402},
    ]
    assert ep["subsets"][0]["ports"] == [{"name": "http", "port": 30302},
                                         {"name": "p9090", "port": 30302},
                                         {"name": "https", "port": 30402},
                                         {"name": "t8443", "port": 30402}]


def test_configmap_bundle_is_certifi_roots_plus_the_ca(tmp_path: Path) -> None:
    ca = load_or_create(tmp_path / "ca")
    cms = env_ca.configmaps(ca, ["app", "default"])
    assert [c["metadata"]["namespace"] for c in cms] == ["app", "default"]
    data = cms[0]["data"]
    assert data["ca.pem"] == ca.pem()
    first = Path(certifi.where()).read_text().split("-----BEGIN CERTIFICATE-----")[1]
    assert data["ca-bundle.pem"].startswith("-----BEGIN CERTIFICATE-----" + first[:200])
    assert data["ca-bundle.pem"].endswith(ca.pem())
    ctx = ssl.create_default_context(cadata=data["ca-bundle.pem"])
    assert len(ctx.get_ca_certs()) > 100


def _env(tmp_path: Path, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch,
         topology: Path = EXAMPLES / "hub-emulators.yaml") -> Environment:
    env = Environment.load(topology, workspace=tmp_path, runner=runner)
    fake = type("B", (), {"name": IMAGE})()
    monkeypatch.setattr(Environment, "emulator_build", lambda self: fake)
    env.sync_emulator_config()
    return env


def test_environment_ca_is_created_once_in_share_and_reused(tmp_path: Path,
                                                            monkeypatch) -> None:
    env = _env(tmp_path, FakeRunner(), monkeypatch)
    assert env.emulator_ca(create=False) is None and env.probe_ca() == ""
    env._emulator_ca = None
    first = env.emulator_ca()
    assert first is not None and first.origin == "created"
    assert (env.layout.share / "ca" / "ca-key.pem").stat().st_mode & 0o777 == 0o600
    again = _env(tmp_path, FakeRunner(), monkeypatch).emulator_ca()  # the next `up`/`wire`
    assert again is not None and again.fingerprint == first.fingerprint
    assert again.origin == "loaded"
    env._node_platform = "linux/arm64"
    assert env.component_context(["emulators"]).options["tls_ca"] is first


def test_exposes_checks_and_publishing(tmp_path: Path, monkeypatch) -> None:
    runner = FakeRunner()
    runner.on("get", "namespaces", stdout={"items": [
        {"metadata": {"name": "default"}, "status": {"phase": "Active"}},
        {"metadata": {"name": "app"}, "status": {"phase": "Active"}},
        {"metadata": {"name": "gone"}, "status": {"phase": "Terminating"}}]})
    env = _env(tmp_path, runner, monkeypatch)
    exposes = {(e.name, e.service, e.port, e.node_port) for e in env.effective_exposes()}
    assert {("ghes", "ghes", 80, 30301), ("ghes-https", "ghes", 443, 30401),
            ("mocks-https", "mocks", 443, 30402)} <= exposes
    assert not any(s.startswith("tls:") for s in env.expected_checks(env.hub))  # no CA yet
    ca = env.emulator_ca()
    assert ca is not None
    hub_checks = env.expected_checks(env.hub)
    assert "tls:ghes.acme.test:443" in hub_checks and "tls:inventory.corp.test:443" in hub_checks
    assert "tls:inventory.corp.test:443" in env.expected_checks(env.cluster("target-b"))
    published = env.publish_ca()
    assert published == {k: ["app", "default"] for k in env.clusters}
    applied = [json.loads(i or "{}") for a, i in runner.calls if "apply" in a]
    cms = [o for doc in applied for o in doc.get("items", []) if o["kind"] == "ConfigMap"]
    assert {c["metadata"]["namespace"] for c in cms} == {"app", "default"}
    assert all("--server-side" in a for a, _ in runner.calls if "apply" in a)


def test_a_changed_ca_rolls_the_emulators_and_status_says_so(tmp_path: Path,
                                                             monkeypatch) -> None:
    runner = FakeRunner()
    env = _env(tmp_path, runner, monkeypatch)
    ca = env.emulator_ca()
    assert ca is not None
    installed: list[Any] = []
    monkeypatch.setattr(Environment, "install_components",
                        lambda self, only=None: installed.append(only))
    secret = {"metadata": {"name": "mockyard-ca", "annotations": {env_ca.FINGERPRINT: "OLD"}}}
    runner.on("get", "secret", "mockyard-ca", stdout=secret)
    check = env.ca_check()
    assert check.level == "warn" and "the emulators serve OLD: run `mockyard wire`" in check.detail
    assert env.roll_on_ca_change() and installed == [["emulators"]]
    secret["metadata"]["annotations"][env_ca.FINGERPRINT] = ca.fingerprint
    runner.on("get", "secret", "mockyard-ca", stdout=secret)
    assert not env.roll_on_ca_change() and installed == [["emulators"]]
    installed.clear()  # Jenkins trusts the CA: it rolls too
    secret["metadata"]["annotations"][env_ca.FINGERPRINT] = "OLD"
    runner.on("get", "secret", "mockyard-ca", stdout=secret)
    with monkeypatch.context() as m:
        m.setattr(Environment, "jenkins_enabled", True)
        assert env.roll_on_ca_change() and installed == [["emulators", "jenkins"]]
    secret["metadata"]["annotations"][env_ca.FINGERPRINT] = ca.fingerprint
    runner.on("get", "secret", "mockyard-ca", stdout=secret)
    check = env.ca_check()
    assert check.level == "ok"
    assert check.detail.startswith(f"generated ({env.layout.share / 'ca' / 'ca.pem'}), "
                                   f"SHA-256 {ca.fingerprint}; ConfigMap mockyard-ca")


def test_a_provided_ca_is_used_as_is(tmp_path: Path, monkeypatch) -> None:
    from mockyard.cluster.topology import CASpec, TlsSpec

    corp = load_or_create(tmp_path / "corp")
    env = _env(tmp_path / "ws", FakeRunner(), monkeypatch)
    spec = CASpec(cert=corp.directory / "ca.pem", key=corp.directory / "ca-key.pem")
    env.topology = env.topology.model_copy(update={"tls": TlsSpec(ca=spec)})
    ca = env.emulator_ca()
    assert ca is not None and ca.origin == "provided" and ca.fingerprint == corp.fingerprint
    assert not (env.layout.share / "ca").exists()
    assert env_ca.ca_file(env.layout.share, env.topology.tls.ca) == corp.directory / "ca.pem"
    assert env.ca_check().detail.startswith(f"provided ({corp.directory / 'ca.pem'})")


def _tls_server(cert_pem: bytes, key_pem: bytes, tmp_path: Path) -> tuple[int, threading.Event]:
    (tmp_path / "leaf.pem").write_bytes(cert_pem)
    (tmp_path / "leaf-key.pem").write_bytes(key_pem)
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(tmp_path / "leaf.pem", tmp_path / "leaf-key.pem")
    srv = socket.create_server(("127.0.0.1", 0))
    srv.settimeout(0.2)
    stop = threading.Event()

    def serve() -> None:
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except TimeoutError:
                continue
            try:
                with ctx.wrap_socket(conn, server_side=True):
                    pass
            except (ssl.SSLError, OSError):
                pass
        srv.close()

    threading.Thread(target=serve, daemon=True).start()
    return srv.getsockname()[1], stop


def test_probe_tls_check_verifies_with_the_given_ca(tmp_path: Path) -> None:
    """The probe pod's script, run here: `tls:` passes with the CA that signed the leaf and
    fails with another one."""
    from cryptography.hazmat.primitives import serialization

    ca, other = load_or_create(tmp_path / "ca"), load_or_create(tmp_path / "other")
    key = ec.generate_private_key(ec.SECP256R1())
    leaf = mint_leaf(ca, key, ["localhost"])
    port, stop = _tls_server(
        leaf.public_bytes(serialization.Encoding.PEM),
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                          serialization.NoEncryption()), tmp_path)
    spec = probe.tls("localhost", port)
    try:
        def run(pem: str) -> list[Any]:
            out = subprocess.run([sys.executable, "-c", probe._SCRIPT, "1", pem, spec],
                                 capture_output=True, text=True, timeout=30)
            return json.loads(out.stdout)[spec]

        ok, detail = run(ca.pem())
        assert ok and detail.startswith("verified (TLSv1.")
        ok, detail = run(other.pem())
        assert not ok and "CERTIFICATE_VERIFY_FAILED" in detail
    finally:
        stop.set()


def test_yard_on_the_cluster_backend_gives_the_ca_file_and_points_at_the_configmap(
        tmp_path: Path) -> None:
    from mockyard.testing.backend import BackendError, Endpoints
    from mockyard.testing.yard import Yard, YardSession

    ca = load_or_create(tmp_path / "ca")
    ep = Endpoints(control="http://127.0.0.1:9", components={"mocks": "http://127.0.0.1:9"},
                   info={"cluster_ca": str(ca.directory / "ca.pem")})
    session = YardSession(ep)
    try:
        yard = Yard(session, "test-cluster-ca")
        assert yard.mocks.ca_file == ca.directory / "ca.pem"
        for attempt in (lambda: yard.mocks.proxy_url, yard.env):
            with pytest.raises(BackendError, match="mounts ConfigMap mockyard-ca"):
                attempt()
    finally:
        session.close()


def test_hub_setup_namespaces_get_the_configmap_before_its_workloads_are_waited_for(
        tmp_path: Path, monkeypatch) -> None:
    """A workload that mounts ConfigMap `mockyard-ca` in a namespace hub_setup creates would
    hang in ContainerCreating if the ConfigMap came only after the wait."""
    import mockyard.cluster.hub as hub_mod

    runner = FakeRunner()
    runner.on("get", "namespaces", stdout={"items": [
        {"metadata": {"name": "app"}, "status": {"phase": "Active"}}]})
    env = _env(tmp_path, runner, monkeypatch)
    env.emulator_ca()
    waited: list[int] = []
    monkeypatch.setattr(hub_mod, "wait_workloads", lambda k, objs: waited.append(
        len(runner.commands("apply"))))
    assert env.apply_hub_setup() > 0
    applies = [json.loads(i or "{}") for a, i in runner.calls if "apply" in a]
    first_cm = next(n for n, doc in enumerate(applies) if any(
        o["kind"] == "ConfigMap" and o["metadata"]["name"] == "mockyard-ca"
        for o in doc.get("items", [])))
    assert waited and first_cm < waited[0]


def test_a_failing_tls_check_asks_for_wire_not_a_recreate() -> None:
    from mockyard.cluster.status import (
        WIRE_HINT,
        Check,
        ClusterStatus,
        EnvironmentStatus,
        probe_host,
        status_hint,
    )

    assert probe_host("tls:audit.vendor.test:443") == "audit.vendor.test"
    cs = ClusterStatus("main", "my-x-main", "node", ["hub"], "running", True, True,
                       checks=[Check("tcp:ghes:80", "ok"),
                               Check("tls:ghes:443", "fail", "CERTIFICATE_VERIFY_FAILED")])
    st = EnvironmentStatus("x", True, "net", True, [cs])
    assert status_hint(st) == WIRE_HINT


def test_the_exported_corporate_ca_joins_the_cluster_bundle(tmp_path: Path,
                                                            monkeypatch) -> None:
    """One CA override, not two: `.tools/corp-ca.pem` (doctor --export-ca), which the host's
    trust already includes (core/trust.py), is in the ConfigMap's ca-bundle.pem too, once."""
    ca, corp = load_or_create(tmp_path / "ca"), load_or_create(tmp_path / "corp")
    without = env_ca.bundle(ca, tmp_path)
    assert corp.pem() not in without
    (tmp_path / ".tools").mkdir()
    (tmp_path / ".tools" / "corp-ca.pem").write_text(corp.pem() + "\n" + corp.pem())
    text = env_ca.bundle(ca, tmp_path)
    assert text.count(corp.pem().strip()) == 1 and text.endswith(ca.pem())
    assert text.count("BEGIN CERTIFICATE") == without.count("BEGIN CERTIFICATE") + 1
    cm = env_ca.configmaps(ca, ["app"], tmp_path)[0]
    assert corp.pem().strip() in cm["data"]["ca-bundle.pem"]
    env = _env(tmp_path, FakeRunner(), monkeypatch)
    env.workspace = tmp_path
    env.emulator_ca()
    assert f"ca-bundle.pem includes 1 CA(s) from {tmp_path / '.tools' / 'corp-ca.pem'}" \
        in env.ca_check().detail
