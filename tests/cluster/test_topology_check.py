"""`mockyard topology check`: validation without a machine, one problem per line, a summary,
and `doctor` reusing it. Each case in `UP_ONLY` used to be found only by `mockyard up`."""

from __future__ import annotations

import json
from importlib import resources
from pathlib import Path

import pytest
import yaml
from fakes import EXAMPLES

from mockyard.cli import main
from mockyard.cluster.topology_check import check_topology, summary_lines

BASE = """\
schema: 1
name: demo
clusters:
  hub: {roles: [hub]}
  target-a: {roles: [target]}
mounts:
  mocks: mocks
emulators:
  config: config
  expose_to_targets: [ledger]
"""

MOCK_YAML = "name: {name}\nhostnames: [{name}.corp.test]\n"


def project(tmp_path: Path, topology: str = BASE, files: dict[str, str] | None = None) -> Path:
    (tmp_path / "config").mkdir()
    (tmp_path / "mocks" / "ledger").mkdir(parents=True)
    (tmp_path / "mocks" / "ledger" / "mock.yaml").write_text(MOCK_YAML.format(name="ledger"))
    for rel, text in (files or {}).items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    path = tmp_path / "mockyard.yaml"
    path.write_text(topology)
    return path


def lines(path: Path) -> list[str]:
    return [p.line() for p in check_topology(path).problems]


def test_a_claimed_port_passes(tmp_path: Path) -> None:
    files = {"setup/analysis.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: x}\n"
                                    "data: {address: 'http://ledger.corp.test:9090'}\n",
             "mocks/ledger/mock.yaml": "name: ledger\nhostnames: [ledger.corp.test:9090]\n"}
    path = project(tmp_path, BASE + "target_setup: [setup/analysis.yaml]\n", {})
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    assert lines(path) == []


def test_valid_topology_passes_and_touches_nothing(tmp_path: Path) -> None:
    report = check_topology(project(tmp_path))
    assert report.ok, report.problems
    assert report.resolved
    assert not (tmp_path / ".mockyard").exists() and not (tmp_path / ".tools").exists()
    s = report.summary
    assert s["clusters"]["target-a"] == {"profile": "modern", "roles": ["target"],
                                         "components": ["istio", "argo-rollouts"]}
    assert s["reachable_from_targets"]["entries"] == ["ledger"]
    assert "ledger.corp.test" in s["reachable_from_targets"]["hostnames"]["mocks"]


def test_summary_shows_the_cgroup_driver_when_set(tmp_path: Path) -> None:
    path = project(tmp_path)
    assert "cgroup driver" not in "\n".join(summary_lines(check_topology(path).summary))
    path.write_text(BASE + "runtime: {cgroup_driver: cgroupfs}\n")
    report = check_topology(path)
    assert report.ok
    assert "  cgroup driver cgroupfs in every cluster's node" in summary_lines(report.summary)


@pytest.mark.parametrize("path", sorted(
    p for p in [*EXAMPLES.glob("*.yaml"), *(EXAMPLES.parent / "reference").glob("mockyard*.yaml"),
                EXAMPLES.parent / "jenkins" / "mockyard.yaml"]
    if not p.name.endswith(".lock.yaml")), ids=lambda p: p.name)
def test_every_example_passes(path: Path) -> None:
    report = check_topology(path)
    assert report.ok, [p.line() for p in report.problems]


UP_ONLY = {
    "unknown mock in expose_to_targets": (
        BASE.replace("[ledger]", "[ledgr]"), {},
        "emulators.expose_to_targets: unknown component or mock 'ledgr'"),
    "ghes exposed without ghes.yaml": (
        BASE.replace("[ledger]", "[ledger, ghes]"), {},
        "emulators.expose_to_targets: unknown component or mock 'ghes'"),
    "unknown variable in target_setup": (
        BASE + "target_setup: [setup/notify.yaml]\n",
        {"setup/notify.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: x}\n"
                              "data: {url: '${expose.sink.url}'}\n"},
        "target_setup[0]: ", ),
    "unknown variable in hub_setup": (
        BASE + "hub_setup: [k8s/app.yaml]\n",
        {"k8s/app.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: x}\n"
                         "data: {ledger: '${mocks.ledgr.url}'}\n"},
        "unknown variable ${mocks.ledgr.url}"),
    "setup file that is not a Kubernetes object": (
        BASE + "hub_setup: [k8s/app.yaml]\n", {"k8s/app.yaml": "just: data\n"},
        "document 1 is not a Kubernetes object"),
    "expose hostname used by a mock": (
        BASE + "expose:\n  - {name: api, namespace: app, service: api, port: 80, "
               "node_port: 30080, hostnames: [ledger.corp.test]}\n", {},
        "expose hostnames also used by the emulators: ledger.corp.test"),
    "config folder holds what the topology generates": (
        BASE + "spinnaker: {accounts: {a: target-a}}\n",
        {"config/spinnaker/accounts.yaml": "accounts: []\n"},
        "spinnaker/accounts.yaml, which Mockyard generates from the topology"),
    "component the profile does not pin": (
        BASE.replace("target-a: {roles: [target]}",
                     "target-a: {roles: [target], profile: ./no-istio.yaml}"),
        {"no-istio.yaml": "NO_ISTIO"},
        "clusters.target-a.components: "),
    "unknown component name": (
        BASE.replace("target-a: {roles: [target]}",
                     "target-a: {roles: [target], components: [linkerd]}"), {},
        "clusters.target-a.components: unknown component 'linkerd'"),
    "mock hostname called on a port the mock does not claim": (
        BASE + "target_setup: [setup/analysis.yaml]\n",
        {"setup/analysis.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: x}\n"
                                "data: {address: 'http://ledger.corp.test:9090'}\n"},
        "calls ledger.corp.test:9090, but mock ledger answers ledger.corp.test on port 80 only"),
    "mock hostname called over HTTPS on a port the mock claims for plain HTTP only": (
        BASE + "target_setup: [setup/analysis.yaml]\n",
        {"setup/analysis.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: x}\n"
                                "data: {address: 'https://ledger.corp.test:9090'}\n",
         "mocks/ledger/mock.yaml": "name: ledger\nhostnames: [ledger.corp.test:9090]\n"},
        "calls https://ledger.corp.test:9090, but mock ledger answers https://ledger.corp.test "
        "on port 443 only"),
    "provided CA that is not a CA": (
        BASE + "tls: {ca: {cert: corp/ca.pem, key: corp/ca-key.pem}}\n",
        {"corp/ca.pem": "LEAF", "corp/ca-key.pem": "KEY"},
        "tls.ca: ca.pem is not a CA certificate"),
    "provided CA file missing": (
        BASE + "tls: {ca: {cert: corp/ca.pem, key: corp/nope.pem}}\n",
        {"corp/ca.pem": "x"}, "tls.ca.key: file not found: "),
    "broken mock.yaml in the mocks folder": (
        BASE, {"mocks/billing/mock.yaml": "name: billing\nproxy: not-a-url\n"},
        "mounts.mocks: mock billing: "),
}


def _leaf_files() -> dict[str, str]:
    """A certificate that is not a CA, with its key (for the `tls.ca` check)."""
    import datetime as dt

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "leaf")])
    now = dt.datetime.now(dt.UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(1).not_valid_before(now)
            .not_valid_after(now + dt.timedelta(days=1)).sign(key, hashes.SHA256()))
    return {"corp/ca.pem": cert.public_bytes(serialization.Encoding.PEM).decode(),
            "corp/ca-key.pem": key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption()).decode()}


def test_an_https_call_on_a_claimed_tls_port_and_a_provided_ca_pass(tmp_path: Path) -> None:
    from mockyard.core.ca import load_or_create

    ca = load_or_create(tmp_path / "corp")
    path = project(tmp_path, BASE + "target_setup: [setup/analysis.yaml]\n"
                   "tls: {ca: {cert: corp/ca.pem, key: corp/ca-key.pem}}\n", {
        "setup/analysis.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: x}\n"
                               "data: {a: 'https://ledger.corp.test:8443', "
                               "b: 'https://ledger.corp.test/x'}\n",
        "mocks/ledger/mock.yaml": "name: ledger\nhostnames: ['https://ledger.corp.test:8443']\n"})
    assert lines(path) == []
    report = check_topology(path)
    assert report.topology.tls.ca.cert == ca.directory / "ca.pem"
    assert report.summary["tls_ca"] == f"provided: {ca.directory / 'ca.pem'}"
    (tmp_path / ".tools").mkdir()
    (tmp_path / ".tools" / "corp-ca.pem").write_text(ca.pem())
    assert check_topology(path).summary["tls_ca"].endswith(
        f"; ca-bundle.pem also gets 1 CA(s) from {tmp_path / '.tools' / 'corp-ca.pem'}")


@pytest.mark.parametrize("case", list(UP_ONLY))
def test_mistakes_found_before_up(tmp_path: Path, case: str) -> None:
    topology, files, expected = UP_ONLY[case]
    if files.get("no-istio.yaml") == "NO_ISTIO":
        data = yaml.safe_load((resources.files("mockyard.profiles") / "modern.yaml").read_text())
        data.pop("istio")
        files = {"no-istio.yaml": yaml.safe_dump(data)}
    if files.get("corp/ca.pem") == "LEAF":
        files = _leaf_files()
    found = lines(project(tmp_path, topology, files))
    assert any(expected in line for line in found), found
    assert all("; fix: " in line for line in found)
    assert not any("internal error" in line for line in found), found  # no command ran


@pytest.mark.parametrize("text, expected", [
    (BASE + "kubeconfigs:\n  - {namespace: app, secret: kc, contexts: {prod: target-b}}\n",
     "kubeconfigs[0].contexts.prod: unknown cluster 'target-b'"),
    (BASE + "images:\n  - {ref: 'app:dev', local: true, clusters: [target-a], roles: [hub]}\n",
     "local image app:dev is limited to"),
    (BASE.replace("expose_to_targets", "expose_to_target"),
     "emulators.expose_to_target: unknown key"),
    (BASE.replace("roles: [hub]", "roles: [hub], profile: modrn"),
     "clusters.hub.profile: profile 'modrn'"),
])
def test_schema_and_profile_problems(tmp_path: Path, text: str, expected: str) -> None:
    found = lines(project(tmp_path, text))
    assert any(expected in line for line in found), found


def test_every_missing_folder_and_file_at_once(tmp_path: Path) -> None:
    path = tmp_path / "mockyard.yaml"
    path.write_text(BASE + "hub_setup: [k8s/app.yaml]\ntarget_setup: [setup/x.yaml]\n")
    found = lines(path)
    for key in ("mounts.mocks: directory not found", "emulators.config: directory not found",
                "hub_setup[0].path: file not found", "target_setup[0]: file not found"):
        assert any(line.startswith(key) for line in found), (key, found)


def test_cli_exit_codes_text_and_json(tmp_path: Path, capsys) -> None:
    good = project(tmp_path)
    assert main(["topology", "check", "-f", str(good)]) == 0
    out = capsys.readouterr().out
    assert "environment demo" in out and "reachable from targets: ledger" in out
    assert "ok: the topology is valid" in out and "time scale" not in out
    good.write_text(BASE + "rollouts: {time_scale: 0.01}\n")
    assert main(["topology", "check", "-f", str(good)]) == 0
    assert "rollouts time scale 0.01: timed pauses" in capsys.readouterr().out
    good.write_text(BASE.replace("[ledger]", "[ledgr]"))
    assert main(["topology", "check", "-f", str(good)]) == 1
    out = capsys.readouterr().out
    assert "error: emulators.expose_to_targets: unknown component or mock 'ledgr'" in out
    assert main(["topology", "check", "-f", str(good), "--json"]) == 1
    doc = json.loads(capsys.readouterr().out)
    assert doc["ok"] is False and doc["problems"][0]["key"] == "emulators.expose_to_targets"
    assert doc["problems"][0]["fix"]
    assert main(["topology", "check", "-f", str(tmp_path / "nope.yaml")]) == 1
    assert "error: file: " in capsys.readouterr().out


def test_doctor_reports_topology_problems_and_still_checks_the_machine(
        tmp_path: Path, capsys, monkeypatch) -> None:
    seen = {}

    def fake_doctor(topology, **kwargs):
        seen["topology"] = topology
        return []

    monkeypatch.setattr("mockyard.cli.app.run_doctor", fake_doctor)
    path = project(tmp_path, BASE.replace("[ledger]", "[ledgr]"))
    assert main(["doctor", "-f", str(path), "--no-network"]) == 1
    out = capsys.readouterr().out
    assert "FAIL" in out and "emulators.expose_to_targets: unknown component or mock" in out
    assert seen["topology"] is not None  # resolved: machine checks sized from it
    path.write_text(BASE)
    assert main(["doctor", "-f", str(path), "--no-network", "--json"]) == 0
    checks = json.loads(capsys.readouterr().out)
    assert checks[0]["name"] == "topology" and checks[0]["level"] == "ok"
