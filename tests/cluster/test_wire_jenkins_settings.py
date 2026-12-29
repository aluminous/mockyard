"""`mockyard wire` after a change to the topology's own Jenkins settings (`jenkins.security`,
also `executors`, `labels`, `env`, `hostnames`, `agents`).

These are not files of the Jenkins folder: they are rendered into the init script ConfigMap,
the auth Secret and the Deployment (`mockyard.jenkins.manifests`), and a changed one rolls the
pod when the manifests are applied. `up` on a running environment applies them every time.

`wire` compares a hash of the rendered manifests with the one recorded in `env.json`
(`jenkins_applied`) and applies the Jenkins component again when they differ; the image tag
(the plugin set) and the Jenkins folder keep their own paths.
"""

from __future__ import annotations

import shutil
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fakes import REPO, FakeRunner

from mockyard.cluster.environment import Environment
from mockyard.cluster.hub import HubMixin
from mockyard.cluster.registry import EnvRecord, save_record
from mockyard.cluster.wiring import WiringReport

IMAGES = {"emulators": "localhost/mockyard/emulators:0.0.1-a",
          "jenkins": "localhost/mockyard/jenkins:0.0.1-a"}


def load(project: Path, workspace: Path) -> Environment:
    return Environment.load(project / "mockyard.yaml", workspace=workspace, runner=FakeRunner())


def test_wire_applies_a_changed_jenkins_security(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shutil.copytree(REPO / "examples" / "jenkins", tmp_path / "jenkins")
    project = tmp_path / "jenkins" / "project"
    monkeypatch.setattr(HubMixin, "emulator_build",
                        lambda self: SimpleNamespace(name=IMAGES["emulators"]))
    monkeypatch.setattr(HubMixin, "jenkins_build",
                        lambda self: SimpleNamespace(name=IMAGES["jenkins"]))
    env = load(project, tmp_path / "ws")
    assert env.jenkins_enabled
    save_record(env.layout.env_json, EnvRecord(
        node_config=1, name=env.name, topology_path=None, topology_hash=env.topology_hash,
        provider="podman", network=env.network, created_at=datetime.now(UTC), clusters={},
        derived_images=dict(IMAGES)))

    seen: list[Any] = []
    monkeypatch.setattr(Environment, "wire_spinnaker_accounts", lambda self: [])
    monkeypatch.setattr(Environment, "install_components",
                        lambda self, only=None: seen.append(("install", only)))
    monkeypatch.setattr(Environment, "reapply_jenkins",
                        lambda self: seen.append("reapply") or {})
    monkeypatch.setattr(Environment, "ensure_registry", lambda self: None)
    monkeypatch.setattr(Environment, "canary", lambda self: None)
    monkeypatch.setattr(Environment, "check_local_images", lambda self: None)

    def wiring(self: Environment) -> WiringReport:
        # What `_wire` does about Jenkins (wiring.py): mirror the folder, re-apply if it
        # changed; the CA roll is its only other path to the Jenkins manifests.
        if self.sync_jenkins_config() or self._jenkins_config_changed:
            self.reapply_jenkins()
        return WiringReport()

    monkeypatch.setattr(Environment, "_wire", wiring)
    env.wire()  # mirrors the Jenkins folder for the first time; no manifests hash recorded yet
    assert seen == [("install", ["jenkins"]), "reapply"]
    assert env.record().jenkins_applied == env.jenkins_manifests_hash() != ""
    seen.clear()
    env.wire()
    assert seen == []  # the control: nothing changed, nothing to do

    topo = project / "mockyard.yaml"
    text = topo.read_text()
    assert "      - {name: alice, admin: true}" in text
    topo.write_text(text.replace("      - {name: alice, admin: true}",
                                 "      - {name: alice, admin: true}\n"
                                 "      - {name: carol, admin: true}"))
    env = load(project, tmp_path / "ws")
    assert [u.name for u in env.topology.jenkins.security.users][:2] == ["alice", "carol"]

    env.wire()
    assert seen == [("install", ["jenkins"])]
    assert env.record().jenkins_applied == env.jenkins_manifests_hash()
    seen.clear()
    env.wire()
    assert seen == []
