"""Cluster-level faults: pause/resume a cluster's node container (FakeRunner, no engine)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fakes import EXAMPLES, FakeRunner

from mockyard.cli import main as cli_main
from mockyard.cli.output import print_status
from mockyard.cluster import pause
from mockyard.cluster.environment import Environment
from mockyard.core.errors import MockyardError
from mockyard.testing import cluster as yard_cluster


class Nodes:
    """Node container states as the fake engine reports them; pause/unpause change them."""

    def __init__(self, runner: FakeRunner, env: Environment) -> None:
        self.state = {h.node_name: "running" for h in env.clusters.values()}
        self.network = env.network
        runner.on("ps", fn=lambda a, i: (0, self.ps(), ""))
        runner.on("podman", "inspect", fn=self.inspect)
        runner.on("podman", "pause", fn=lambda a, i: self.set(a[-1], "paused"))
        runner.on("podman", "unpause", fn=lambda a, i: self.set(a[-1], "running"))
        runner.on("kubectl", "--raw", "/readyz", stdout="ok")

    def set(self, node: str, state: str) -> tuple[int, str, str]:
        self.state[node] = state
        return 0, "", ""

    def ps(self) -> str:
        return json.dumps([{"Names": [n], "State": s, "Networks": [self.network],
                            "Labels": {"io.x-k8s.kind.cluster": n.removesuffix(
                                "-control-plane")}} for n, s in self.state.items()])

    def inspect(self, argv: tuple[str, ...], _input: str | None) -> tuple[int, str, str]:
        node = argv[-1]
        if node not in self.state:
            return (0, "[{}]", "") if "network" in argv else (1, "", "no such container")
        return 0, json.dumps([{"State": {"Status": self.state[node]}, "Config": {}}]), ""


@pytest.fixture
def env(tmp_path: Path) -> tuple[Environment, FakeRunner, Nodes]:
    runner = FakeRunner()
    e = Environment.load(EXAMPLES / "three-cluster.yaml", workspace=tmp_path, runner=runner)
    return e, runner, Nodes(runner, e)


def test_pause_and_resume_a_target(env) -> None:
    e, runner, nodes = env
    target = e.cluster("target-a")
    assert pause.pause(e.engine, target) is True
    assert runner.commands("podman", "pause", target.node_name)
    assert pause.state(e.engine, target) == "paused"
    assert pause.pause(e.engine, target) is False  # already paused
    assert pause.resume(e.engine, target) is True
    assert runner.commands("podman", "unpause", target.node_name)
    assert runner.commands("kubectl", "--raw", "/readyz")  # waited for the API server
    assert pause.resume(e.engine, target) is False
    with pytest.raises(MockyardError, match="is the hub"):
        pause.pause(e.engine, e.cluster("hub"))
    assert pause.pause(e.engine, e.cluster("hub"), allow_hub=True)


def test_status_shows_a_paused_cluster_as_paused_not_broken(env, capsys) -> None:
    e, _, nodes = env
    nodes.state[e.cluster("target-b").node_name] = "paused"
    st = e.status(probes=False)
    by_key = {c.key: c for c in st.clusters}
    assert by_key["target-b"].container == "paused" and by_key["target-b"].paused
    assert not any("target-b" in p for p in st.problems())
    print_status(st)
    out = capsys.readouterr().out
    assert "paused  target-b: unreachable on purpose; `mockyard cluster target-b resume`" in out
    nodes.state[e.cluster("target-b").node_name] = "exited"
    st = e.status(probes=False)
    assert any("target-b: node container" in p and "stopped" in p for p in st.problems())


def test_cli_pause_resume(env, monkeypatch, capsys) -> None:
    e, runner, nodes = env
    monkeypatch.setattr(Environment, "load", classmethod(lambda cls, *a, **k: e))
    assert cli_main(["cluster", "target-a", "pause"]) == 0
    assert "target-a (" in capsys.readouterr().out
    assert nodes.state[e.cluster("target-a").node_name] == "paused"
    assert cli_main(["cluster", "target-a", "resume", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["changed"] is True
    assert cli_main(["cluster", "hub", "pause"]) == 1
    assert "is the hub" in capsys.readouterr().err


def test_yard_unreachable_restores_on_failure_and_reset_resumes_leftovers(env) -> None:
    e, _, nodes = env
    target = yard_cluster.YardCluster(e.cluster("target-a"))
    node = e.cluster("target-a").node_name
    with pytest.raises(RuntimeError, match="test failed"), target.unreachable():
        assert nodes.state[node] == "paused" and target.paused
        raise RuntimeError("test failed")
    assert nodes.state[node] == "running" and not target.paused
    target.pause()  # without the context manager: the next reset resumes it
    assert yard_cluster.resume_paused() == ["target-a"]
    assert nodes.state[node] == "running" and yard_cluster.resume_paused() == []
