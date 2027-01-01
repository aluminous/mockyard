"""Gate x509 client certificates as hub Secrets (topology `spinnaker.client_certs`) and the
emulator Pod's x509 port."""

from __future__ import annotations

import base64
import shutil
import ssl
from pathlib import Path

import pytest

from mockyard.cluster import spinnaker_accounts  # noqa: F401 - registers the EXTRAS hook
from mockyard.cluster.emulators import EmulatorComponent, EmulatorPlan, manifests
from mockyard.cluster.spinnaker_x509 import client_cert_secrets
from mockyard.cluster.topology import SpinnakerSpec
from mockyard.core.errors import MockyardError
from mockyard_emulators.spinnaker import x509


def test_spinnaker_container_and_service_carry_the_x509_port() -> None:
    plan = EmulatorPlan("img", (EmulatorComponent("spinnaker", 7303, ("gate",)),), False,
                        options={spinnaker_accounts.SECRET_OPTION: "spinnaker-kubeconfig"})
    objs = manifests(plan)
    pod = objs[1]["spec"]["template"]["spec"]
    spin = next(c for c in pod["containers"] if c["name"] == "spinnaker")
    assert {"name": "x509", "containerPort": 8085} in spin["ports"]
    assert {"name": "MOCKYARD_SPINNAKER_X509_HOST", "value": "0.0.0.0"} in spin["env"]
    assert spinnaker_accounts.X509_HOST_ENV == x509.HOST_ENV
    svc = next(o for o in objs if o["kind"] == "Service" and o["metadata"]["name"] ==
               "spinnaker")
    assert {"name": "x509", "port": 8085, "targetPort": 8085} in svc["spec"]["ports"]
    control = next(o for o in objs if o["kind"] == "Service" and o["metadata"]["name"] ==
                   "control")
    assert len(control["spec"]["ports"]) == 2


def test_the_test_backend_does_not_forward_the_x509_port() -> None:
    """The live failure: the backend forwarded every container port, 8085 included, and one
    connection to 127.0.0.1:8085 (nothing listens there without x509 in auth.yaml) made kubectl
    port-forward exit, refusing control and Gate until the watchdog restarted it."""
    from mockyard.testing.backend import forwarded_ports

    plan = EmulatorPlan("img", (EmulatorComponent("ghes", 7301, ("ghes",)),
                                EmulatorComponent("spinnaker", 7303, ("gate",))), False)
    pod = manifests(plan)[1]["spec"]["template"]["spec"]
    assert forwarded_ports(pod["containers"]) == [7300, 7301, 7303]


@pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")
def test_client_cert_secrets(tmp_path: Path) -> None:
    config = tmp_path / "config"
    spec = SpinnakerSpec(accounts={"target-a": "hub"}, client_certs=[
        {"user": "promoter@acme.test", "namespace": "promoter", "secret": "gate-x509",
         "roles": ["deployers"]}])
    with pytest.raises(MockyardError, match="no test CA"):
        client_cert_secrets(spec, config, tmp_path / "cache")
    x509.init_ca(config / "spinnaker" / "x509")
    [secret] = client_cert_secrets(spec, config, tmp_path / "cache")
    assert secret["type"] == "kubernetes.io/tls"
    assert secret["metadata"]["name"] == "gate-x509"
    assert secret["metadata"]["namespace"] == "promoter"
    crt = base64.b64decode(secret["data"]["tls.crt"]).decode()
    assert x509.extension_roles(ssl.PEM_cert_to_DER_cert(crt), x509.DEFAULT_ROLE_OID) == \
        ["deployers"]
    assert base64.b64decode(secret["data"]["ca.crt"]) == \
        (config / "spinnaker" / "x509" / "ca.pem").read_bytes()
    # the host copy is reused while nothing changed, re-issued when the entry changes
    again = client_cert_secrets(spec, config, tmp_path / "cache")[0]
    assert again["data"] == secret["data"]
    spec = SpinnakerSpec(accounts={"target-a": "hub"}, client_certs=[
        {"user": "promoter@acme.test", "namespace": "promoter", "secret": "gate-x509",
         "roles": ["ops"]}])
    changed = client_cert_secrets(spec, config, tmp_path / "cache")[0]
    assert changed["data"]["tls.crt"] != secret["data"]["tls.crt"]
    assert (tmp_path / "cache" / "promoter.gate-x509" / "client.pem").is_file()


def test_topology_check_reports_gate_auth(tmp_path: Path) -> None:
    """promoter N8: `topology check` said nothing about auth.yaml or client certificates."""
    from types import SimpleNamespace

    from mockyard.cluster.topology_check import _spinnaker_auth

    spec = SpinnakerSpec(accounts={"target-a": "hub"}, client_certs=[
        {"user": "p@acme.test", "namespace": "p", "secret": "gate-x509", "roles": ["ops"]}])
    topo = SimpleNamespace(emulators=SimpleNamespace(config=tmp_path), spinnaker=spec)
    assert "nothing accepts them" in _spinnaker_auth(topo)
    (tmp_path / "spinnaker").mkdir()
    (tmp_path / "spinnaker" / "auth.yaml").write_text("x509: {}\n")
    line = _spinnaker_auth(topo)
    assert line.startswith("x509 port 8085, role_oid unset; client certs p/gate-x509")
    assert "roles are ignored" in line
