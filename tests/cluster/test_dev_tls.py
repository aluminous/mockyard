"""`mockyard dev` and HTTPS (docs/tls.md, "Under mockyard dev"): the laptop process gets the
trust variables of `serve exec` without its proxy, and a pod variable that names a file of the
`mockyard-ca` ConfigMap points at a local copy holding this machine's trust plus the CA."""

from __future__ import annotations

import argparse
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_dev_env import CTX, sources

from mockyard.cli import dev as dev_cli
from mockyard.cluster import devenv
from mockyard.core.ca import load_or_create
from mockyard.core.trust import pem_blocks
from mockyard.serve.localenv import BUNDLE_VARS, PROXY_VARS, ca_env

CLUSTER_BUNDLE = "-----BEGIN CERTIFICATE-----\nY2x1c3Rlcg==\n-----END CERTIFICATE-----\n"

CONTAINER: dict[str, Any] = {
    "name": "app",
    "env": [{"name": "SSL_CERT_FILE", "value": "/etc/mockyard-ca/ca-bundle.pem"},
            {"name": "NODE_EXTRA_CA_CERTS", "value": "/etc/mockyard-ca/ca.pem"}],
    "volumeMounts": [{"name": "mockyard-ca", "mountPath": "/etc/mockyard-ca",
                      "readOnly": True}],
}
SPEC: dict[str, Any] = {"volumes": [{"name": "mockyard-ca",
                                     "configMap": {"name": "mockyard-ca"}}]}


def _corp(tmp_path: Path) -> Path:
    """A caller trust file (as a corporate bundle named by SSL_CERT_FILE)."""
    corp = load_or_create(tmp_path / "corp")
    return corp.directory / "ca.pem"


def test_ca_env_is_the_trust_part_of_serve_exec(tmp_path: Path) -> None:
    ca = load_or_create(tmp_path / "ca")
    caller = {"SSL_CERT_FILE": str(_corp(tmp_path))}
    out = ca_env(ca.directory / "ca.pem", caller, tmp_path / "env")
    assert not set(out) & {*PROXY_VARS, "NO_PROXY", "no_proxy", "NODE_USE_ENV_PROXY"}
    bundles = {out[v] for v in BUNDLE_VARS}
    assert len(bundles) == 1
    text = Path(bundles.pop()).read_text()
    assert pem_blocks(text) == [*pem_blocks(Path(caller["SSL_CERT_FILE"]).read_text()),
                                ca.pem().strip()]  # the caller's trust first: additive
    assert out["NODE_EXTRA_CA_CERTS"] == str(ca.directory / "ca.pem")
    again = ca_env(ca.directory / "ca.pem", {**caller, **out}, tmp_path / "env")
    assert again == out  # stable inside its own output


def test_the_mockyard_ca_copy_holds_laptop_trust_and_paths_are_rewritten(
        tmp_path: Path) -> None:
    ca = load_or_create(tmp_path / "ca")
    src = sources(configmaps={**sources().configmaps, "mockyard-ca": {
        "data": {"ca.pem": ca.pem(), "ca-bundle.pem": CLUSTER_BUNDLE}}})
    laptop = "LAPTOP TRUST\n" + ca.pem()
    m = devenv.materialise(CONTAINER, SPEC, devenv.laptop_ca(src, ca.pem(), laptop), CTX,
                           tmp_path)
    devenv.mark_laptop_ca(m)
    assert m.env["SSL_CERT_FILE"] == str(tmp_path / "files/etc/mockyard-ca/ca-bundle.pem")
    assert m.env["NODE_EXTRA_CA_CERTS"] == str(tmp_path / "files/etc/mockyard-ca/ca.pem")
    assert m.files["etc/mockyard-ca/ca-bundle.pem"][0] == laptop.encode()
    assert m.files["etc/mockyard-ca/ca.pem"][0] == ca.pem().encode()
    mount = next(mt for mt in m.mounts if mt.path == "/etc/mockyard-ca")
    assert "this machine's trust plus the environment CA" in mount.note
    assert devenv.laptop_ca(sources(), ca.pem(), laptop) == sources()  # no ConfigMap: as is


def _session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, ca: bool = True,
             src: devenv.Sources | None = None) -> dev_cli.Session:
    s = object.__new__(dev_cli.Session)
    share = tmp_path / "share"
    made = load_or_create(share / "ca") if ca else None
    s.env = SimpleNamespace(
        emulators_enabled=True, emulator_ca=lambda create=True: made,
        layout=SimpleNamespace(share=share, root=tmp_path),
        topology=SimpleNamespace(tls=SimpleNamespace(ca=None)), workspace=tmp_path)
    s.args = argparse.Namespace(no_env=False, hide="uvloop", direct="", env_file=None,
                                proxy_env=False, block_unknown_hosts=False)
    s.command = ["python", "-m", "app"]
    s.dir = tmp_path / "session"
    s.ns = "app"
    s.name = "release-api"
    s.agent = SimpleNamespace(agent=SimpleNamespace(socket_path=tmp_path / "ctl",
                                                    proxy_port=7071, upstreams=None))
    monkeypatch.setattr(dev_cli.Session, "_sources", lambda self, spec: src or sources())
    monkeypatch.setenv("SSL_CERT_FILE", str(_corp(tmp_path)))
    for var in (*PROXY_VARS, "NO_PROXY", "no_proxy", "NODE_EXTRA_CA_CERTS"):
        monkeypatch.delenv(var, raising=False)
    return s


def test_dev_gives_the_laptop_process_the_trust_variables_and_no_proxy(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    s = _session(tmp_path, monkeypatch)
    plan = SimpleNamespace(container="app")
    deploy = {"spec": {"template": {"spec": {"containers": [{"name": "app"}]}}}}
    env, _argv, lines = s._environment(deploy, plan, {}, {})  # type: ignore[arg-type]
    ca = tmp_path / "share" / "ca" / "ca.pem"
    bundle = Path(env["SSL_CERT_FILE"])
    assert {env[v] for v in BUNDLE_VARS} == {str(bundle)}
    assert bundle.read_text().endswith(ca.read_text())
    assert pem_blocks(bundle.read_text())[0] == pem_blocks(
        Path(str(tmp_path / "corp" / "ca.pem")).read_text())[0]  # the shell's trust kept
    assert env["NODE_EXTRA_CA_CERTS"] == str(ca)
    assert not set(env) & set(PROXY_VARS)
    assert any(line.startswith("trust: ") and str(bundle) in line for line in lines), lines


def test_a_pod_path_under_the_configmap_gets_the_laptop_bundle(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pre = load_or_create(tmp_path / "share" / "ca")  # the CA the session will load
    src = sources(configmaps={**sources().configmaps, "mockyard-ca": {
        "data": {"ca.pem": pre.pem(), "ca-bundle.pem": CLUSTER_BUNDLE}}})
    s = _session(tmp_path, monkeypatch, src=src)
    plan = SimpleNamespace(container="app")
    deploy = {"spec": {"template": {"spec": {**SPEC, "containers": [CONTAINER]}}}}
    env, _argv, lines = s._environment(deploy, plan, {}, {})  # type: ignore[arg-type]
    local = s.dir / "files" / "etc" / "mockyard-ca"
    assert env["SSL_CERT_FILE"] == str(local / "ca-bundle.pem")
    assert env["NODE_EXTRA_CA_CERTS"] == str(local / "ca.pem")
    text = (local / "ca-bundle.pem").read_text()
    assert "Y2x1c3Rlcg" not in text and text.endswith(pre.pem())  # not the cluster's bundle
    assert env["REQUESTS_CA_BUNDLE"] != env["SSL_CERT_FILE"]  # ours: same content, own file
    assert Path(env["REQUESTS_CA_BUNDLE"]).read_text() == text
    assert any("the pod's NODE_EXTRA_CA_CERTS, SSL_CERT_FILE kept" in line for line in lines)


def test_no_ca_no_trust_variables(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    s = _session(tmp_path, monkeypatch, ca=False)
    assert s._ca_env() == ({}, "")
