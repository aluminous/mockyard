"""`mockyard kubeconfig --secret`: a host kubeconfig with a `kubeconfigs` entry's names."""

from __future__ import annotations

import base64
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from fakes import EXAMPLES, FakeRunner

from mockyard.cli import main as cli_main
from mockyard.cluster.environment import Environment
from mockyard.cluster.registry import EnvRecord, save_record
from mockyard.core.errors import MockyardError

CA = base64.b64encode(b"-----BEGIN CERTIFICATE-----\nca\n").decode()


def _env(tmp_path: Path, runner: FakeRunner, example: str) -> Environment:
    return Environment.load(EXAMPLES / example, workspace=tmp_path, runner=runner)


def _running(env: Environment, runner: FakeRunner, ports: dict[str, int]) -> None:
    """env.json, Kind's host kubeconfigs (127.0.0.1:<port>) and each cluster's token Secret."""
    save_record(env.layout.env_json, EnvRecord(
        node_config=1, name=env.name, topology_path=None, topology_hash="x",
        provider="podman", network=env.network, created_at=datetime.now(UTC), clusters={}))
    for key, port in ports.items():
        h = env.cluster(key)
        name = f"kind-{h.name}"
        h.kubeconfig.parent.mkdir(parents=True, exist_ok=True)
        h.kubeconfig.write_text(yaml.safe_dump({
            "apiVersion": "v1", "kind": "Config", "current-context": name,
            "clusters": [{"name": name, "cluster": {"server": f"https://127.0.0.1:{port}",
                                                     "certificate-authority-data": CA}}],
            "contexts": [{"name": name, "context": {"cluster": name, "user": name}}],
            "users": [{"name": name, "user": {"client-certificate-data": "x"}}],
        }))
        token = base64.b64encode(f"token-{key}".encode()).decode()
        runner.on("--kubeconfig", str(h.kubeconfig), "get", "secret", "mockyard-hub-token",
                  stdout={"data": {"token": token, "ca.crt": CA}})


def test_three_clusters_names_servers_ca_and_mode(tmp_path: Path) -> None:
    runner = FakeRunner()
    env = _env(tmp_path, runner, "three-cluster.yaml")
    _running(env, runner, {"target-a": 41001, "target-b": 41002})
    path = env.host_kubeconfig()
    assert path == env.layout.kubeconfig_dir / "app.target-kubeconfig.yaml"
    assert path.stat().st_mode & 0o777 == 0o600
    doc = yaml.safe_load(path.read_text())
    assert doc["current-context"] == "target-a"
    assert [c["name"] for c in doc["contexts"]] == ["target-a", "target-b"]
    assert [c["context"] for c in doc["contexts"]] == [
        {"cluster": "target-a", "user": "target-a"}, {"cluster": "target-b", "user": "target-b"}]
    assert {c["name"]: c["cluster"] for c in doc["clusters"]} == {
        "target-a": {"server": "https://127.0.0.1:41001", "certificate-authority-data": CA},
        "target-b": {"server": "https://127.0.0.1:41002", "certificate-authority-data": CA},
    }
    assert not any("insecure-skip-tls-verify" in c["cluster"] for c in doc["clusters"])
    assert {u["name"]: u["user"] for u in doc["users"]} == {
        "target-a": {"token": "token-target-a"}, "target-b": {"token": "token-target-b"}}
    assert "token-target-a" not in runner.redactor.redact("x token-target-a")
    # Read only: nothing is applied to the clusters; rewritten from the topology each call.
    assert not runner.commands("apply")
    path.chmod(0o644)
    assert env.host_kubeconfig("app/target-kubeconfig") == path
    assert path.stat().st_mode & 0o777 == 0o600


def test_single_cluster_maps_every_context_to_one_cluster(tmp_path: Path) -> None:
    runner = FakeRunner()
    env = _env(tmp_path, runner, "single-cluster.yaml")
    _running(env, runner, {"main": 42000})
    doc = yaml.safe_load(env.host_kubeconfig().read_text())
    assert [c["name"] for c in doc["contexts"]] == ["target-a", "target-b"]
    assert {c["cluster"]["server"] for c in doc["clusters"]} == {"https://127.0.0.1:42000"}
    assert {u["user"]["token"] for u in doc["users"]} == {"token-main"}
    assert doc["current-context"] == "target-a"
    assert len(runner.commands("get", "secret", "mockyard-hub-token")) == 1


def test_errors(tmp_path: Path) -> None:
    runner = FakeRunner()
    env = _env(tmp_path, runner, "single-cluster.yaml")
    with pytest.raises(MockyardError, match="no kubeconfigs entry 'app/nope'") as ei:
        env.host_kubeconfig("app/nope")
    assert ei.value.hint == "entries: app/target-kubeconfig"
    with pytest.raises(MockyardError, match="is not running") as ei:
        env.host_kubeconfig()
    assert ei.value.hint == "run `mockyard up`"
    _running(env, runner, {"main": 42000})
    runner.on("get", "secret", "mockyard-hub-token", stdout="")  # not wired yet
    with pytest.raises(MockyardError, match="no service-account token in cluster main") as ei:
        env.host_kubeconfig()
    assert ei.value.hint == "run `mockyard wire`"
    env.topology.kubeconfigs.append(
        env.topology.kubeconfigs[0].model_copy(update={"secret": "other"}))
    with pytest.raises(MockyardError, match="2 kubeconfigs entries") as ei:
        env.host_kubeconfig()
    assert "app/target-kubeconfig, app/other" in (ei.value.hint or "")
    env.topology.kubeconfigs.clear()
    with pytest.raises(MockyardError, match="no kubeconfigs entries"):
        env.host_kubeconfig()


def test_cli(tmp_path: Path, capsys, monkeypatch) -> None:
    runner = FakeRunner()
    env = _env(tmp_path, runner, "single-cluster.yaml")
    monkeypatch.setattr("mockyard.cli.app._environment", lambda args: env)
    assert cli_main(["kubeconfig", "main", "--secret"]) == 1
    assert "not both" in capsys.readouterr().err
    assert cli_main(["kubeconfig"]) == 1
    err = capsys.readouterr().err
    assert "give a cluster or --secret" in err and "app/target-kubeconfig" in err
    assert cli_main(["kubeconfig", "--secret", "app/nope"]) == 1
    assert "entries: app/target-kubeconfig" in capsys.readouterr().err
    _running(env, runner, {"main": 42000})
    expected = str(env.layout.kubeconfig_dir / "app.target-kubeconfig.yaml")
    for argv in (["--secret"], ["--secret", "app/target-kubeconfig"]):
        assert cli_main(["kubeconfig", *argv]) == 0
        assert capsys.readouterr().out.strip() == expected
    assert cli_main(["kubeconfig", "main"]) == 0  # unchanged: the cluster's admin kubeconfig
    assert capsys.readouterr().out.strip() == str(env.hub.kubeconfig)
