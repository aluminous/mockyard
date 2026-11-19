"""Environment planning, refusal rules, down robustness and the CLI, against a FakeRunner."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from fakes import EXAMPLES, FakeRunner

from mockyard.cli import main as cli_main
from mockyard.cli.app import build_parser
from mockyard.cluster.environment import Environment
from mockyard.cluster.registry import EnvRecord, save_record
from mockyard.core.errors import MockyardError


def three(tmp_path: Path, runner: FakeRunner) -> Environment:
    return Environment.load(EXAMPLES / "three-cluster.yaml", workspace=tmp_path, runner=runner)


def single(tmp_path: Path, runner: FakeRunner) -> Environment:
    return Environment.load(EXAMPLES / "single-cluster.yaml", workspace=tmp_path, runner=runner)


def ps(*nodes: tuple[str, str, str]) -> str:
    return json.dumps(
        [
            {
                "Names": [f"{c}-control-plane"],
                "State": state,
                "Networks": [net],
                "Labels": {"io.x-k8s.kind.cluster": c},
            }
            for c, state, net in nodes
        ]
    )


def test_handles_and_layout(tmp_path: Path, fake_runner: FakeRunner) -> None:
    env = Environment.load(
        EXAMPLES / "three-cluster.yaml", workspace=tmp_path, runner=fake_runner, name="m1a"
    )
    assert env.network == "mockyard-m1a"
    assert [h.name for h in env.clusters.values()] == [
        "my-m1a-hub",
        "my-m1a-target-a",
        "my-m1a-target-b",
    ]
    hub = env.hub
    assert hub.is_hub and not hub.is_target and hub.node_name == "my-m1a-hub-control-plane"
    assert hub.kubeconfig == tmp_path / ".mockyard/m1a/kubeconfig/hub.yaml"
    assert hub.kubectl.base_args() == ["kubectl", "--kubeconfig", str(hub.kubeconfig)]
    with pytest.raises(MockyardError, match="no cluster 'nope'"):
        env.cluster("nope")


def test_kind_configs_mount_share_and_mocks_into_hub_only(tmp_path: Path) -> None:
    env = three(tmp_path, FakeRunner())
    env._node_platform = "linux/arm64"
    env._write_configs()
    hub = yaml.safe_load(env.layout.kind_config("hub").read_text())
    ta = yaml.safe_load(env.layout.kind_config("target-a").read_text())
    tb = yaml.safe_load(env.layout.kind_config("target-b").read_text())
    mounts = hub["nodes"][0]["extraMounts"]
    certs = {"hostPath": str(env.layout.certs_dir.resolve()),
             "containerPath": "/etc/containerd/certs.d", "readOnly": True}
    assert mounts == [
        {"hostPath": str(env.layout.share.resolve()), "containerPath": "/mockyard/share"},
        {
            "hostPath": str((EXAMPLES / "mocks").resolve()),
            "containerPath": "/mockyard/mocks",
            "readOnly": True,
        },
        certs,
    ]
    # every node mirrors through the registry proxy; modern nodes need no containerd patch
    assert ta["nodes"][0]["extraMounts"] == [certs] == tb["nodes"][0]["extraMounts"]
    assert "containerdConfigPatches" not in hub
    assert (env.layout.certs_dir / "_default" / "hosts.toml").is_file()
    assert [c["networking"]["podSubnet"] for c in (hub, ta, tb)] == [
        "10.100.0.0/16",
        "10.110.0.0/16",
        "10.120.0.0/16",
    ]
    assert env.layout.share_state.is_dir() and env.layout.share_config.is_dir()
    assert all(str(env.layout.kubeconfig_dir) not in m["hostPath"] for m in mounts)


def test_expected_checks(tmp_path: Path) -> None:
    env = three(tmp_path, FakeRunner())
    assert env.expected_checks(env.hub) == [
        "tcp:my-demo-target-a-control-plane:6443",
        "tcp:my-demo-target-b-control-plane:6443",
    ]
    assert env.expected_checks(env.cluster("target-a")) == [
        "dns:my-demo-hub-control-plane",
        "dns:release-api.corp.test",
        "dns:rollouts-sink.corp.test",
    ]
    solo = single(tmp_path, FakeRunner())
    assert solo.expected_checks(solo.hub) == [
        "tcp:my-solo-main-control-plane:6443",
        "dns:my-solo-main-control-plane",
        "dns:release-api.corp.test",
        "dns:rollouts-sink.corp.test",
    ]
    rules = solo._rewrite_rules()
    assert list(rules) == ["main"] and rules["main"][0].target == "my-solo-main-control-plane"


def _record(env: Environment, topology_hash: str) -> None:
    save_record(
        env.layout.env_json,
        EnvRecord(node_config=1, 
            name=env.name,
            topology_path=None,
            topology_hash=topology_hash,
            provider="podman",
            network=env.network,
            created_at=datetime.now(UTC),
            clusters={},
        ),
    )


def test_up_refuses_changed_topology(tmp_path: Path) -> None:
    runner = FakeRunner()
    env = three(tmp_path, runner)
    runner.on("ps", stdout=ps(*[(h.name, "running", env.network) for h in env.clusters.values()]))
    _record(env, "different-hash")
    with pytest.raises(MockyardError) as ei:
        env.up()
    assert "different topology" in ei.value.message
    assert ei.value.hint and "recreate-only" in ei.value.hint
    assert not runner.commands("create", "cluster")


def test_up_refuses_partial_and_foreign(tmp_path: Path) -> None:
    runner = FakeRunner()
    env = three(tmp_path, runner)
    runner.on("ps", stdout=ps(("my-demo-hub", "running", env.network)))
    _record(env, env.topology_hash)
    with pytest.raises(MockyardError, match="incomplete"):
        env.up()
    runner.on("ps", stdout=ps(("my-demo-hub", "running", "kind")))
    with pytest.raises(MockyardError, match="not on network mockyard-demo"):
        env.up()


def test_up_refuses_unhealthy_existing(tmp_path: Path) -> None:
    runner = FakeRunner()
    env = three(tmp_path, runner)
    runner.on("ps", stdout=ps(*[(h.name, "exited", env.network) for h in env.clusters.values()]))
    _record(env, env.topology_hash)
    with pytest.raises(MockyardError) as ei:
        env.up()
    assert "not healthy" in ei.value.message and "recreate-only" in (ei.value.hint or "")


def test_down_with_nothing_present_is_clean(tmp_path: Path) -> None:
    runner = FakeRunner()
    env = three(tmp_path, runner)
    runner.on("ps", stdout="[]")
    runner.on("network", "inspect", rc=125)
    env.layout.kubeconfig_dir.mkdir(parents=True)
    env.layout.share_state.mkdir(parents=True)
    _record(env, "x")
    result = env.down()
    assert result.deleted == [] and not result.network_removed
    assert not env.layout.env_json.exists() and not env.layout.kubeconfig_dir.exists()
    assert env.layout.share_state.is_dir()  # state kept without --purge
    env.down(purge=True)
    assert not env.layout.root.exists()


def test_down_deletes_discovered_clusters_including_unknown_ones(
    tmp_path: Path, monkeypatch
) -> None:
    runner = FakeRunner()
    env = three(tmp_path, runner)
    # A cluster from an older topology still on this environment's network, plus a foreign one.
    runner.on(
        "ps",
        stdout=ps(
            ("my-demo-hub", "running", env.network),
            ("my-demo-old", "running", env.network),
            ("myd-poc-hub", "running", "myd-poc-net"),
        ),
    )
    runner.on("network", "inspect", stdout="[{}]")
    volumes = {"my-demo-hub-control-plane": "vol-hub", "my-demo-old-control-plane": "vol-old"}
    removed: list[str] = []
    gone: list[str] = []

    def rm(argv: tuple[str, ...], _i: str | None) -> tuple[int, str, str]:
        assert argv[:6] == ("podman", "rm", "-f", "-v", "-t", "0")  # no 10 s stop timeout
        removed.append(argv[-1])
        if len(removed) == 2:
            runner.on("ps", stdout="[]")
        return 0, "", ""

    def ls(argv: tuple[str, ...], _i: str | None) -> tuple[int, str, str]:
        node = argv[argv.index("--filter") + 1].removeprefix("label=")
        vol = volumes.get(node)
        return 0, (vol + "\n") if vol and vol not in gone else "", ""

    def vrm(argv: tuple[str, ...], _i: str | None) -> tuple[int, str, str]:
        gone.extend(argv[4:])
        return 0, "", ""

    runner.on("podman", "rm", "-f", fn=rm)
    runner.on("volume", "ls", fn=ls)
    runner.on("volume", "rm", fn=vrm)
    result = env.down()
    assert sorted(removed) == ["my-demo-hub-control-plane", "my-demo-old-control-plane"]
    assert sorted(gone) == ["vol-hub", "vol-old"]
    assert result.deleted == ["my-demo-hub", "my-demo-old"]
    assert result.network_removed
    assert not any("delete" in a and "cluster" in a for a, _ in runner.calls)  # no `kind delete`


def test_down_reports_leftover_volumes(tmp_path: Path) -> None:
    runner = FakeRunner()
    env = three(tmp_path, runner)
    runner.on("ps", stdout=ps(("my-demo-hub", "running", env.network)))

    def rm(argv: tuple[str, ...], _i: str | None) -> tuple[int, str, str]:
        runner.on("ps", stdout="[]")
        return 0, "", ""

    runner.on("podman", "rm", "-f", fn=rm)
    runner.on("volume", "ls", stdout="stuck-volume\n")
    runner.on("volume", "rm", rc=1, stderr="volume is being used")
    with pytest.raises(MockyardError, match="volume stuck-volume"):
        env.down()


def test_status_of_absent_environment(tmp_path: Path) -> None:
    runner = FakeRunner()
    runner.on("ps", stdout="[]")
    st = three(tmp_path, runner).status()
    assert not st.exists and not st.healthy and st.hint == "run `mockyard up`"
    assert st.to_dict()["problems"] == ["environment does not exist"]


def test_status_detects_changed_node_ip(tmp_path: Path) -> None:
    runner = FakeRunner()
    env = single(tmp_path, runner)
    runner.on("ps", stdout=ps(("my-solo-main", "running", env.network)))
    runner.on(
        "inspect",
        "my-solo-main-control-plane",
        stdout=[{"NetworkSettings": {"Networks": {env.network: {"IPAddress": "10.89.1.9"}}}}],
    )
    from mockyard.cluster.registry import ClusterRecord

    save_record(
        env.layout.env_json,
        EnvRecord(node_config=1, 
            name=env.name,
            topology_path=None,
            topology_hash=env.topology_hash,
            provider="podman",
            network=env.network,
            created_at=datetime.now(UTC),
            clusters={
                "main": ClusterRecord(
                    kind_name="my-solo-main",
                    node_name="my-solo-main-control-plane",
                    roles=["hub"],
                    profile="modern",
                    kubeconfig="k",
                    pod_subnet="p",
                    service_subnet="s",
                    node_ip="10.89.1.4",
                    kind_version="0.31.0",
                    node_image="i",
                )
            },
        ),
    )
    st = env.status(probes=False)
    (c,) = st.clusters
    assert c.node_ip == "10.89.1.9"
    assert any(k.name == "node-ip" and k.level == "fail" for k in c.checks)
    assert not st.healthy and "recreate-only" in (st.hint or "")


# -- CLI ---------------------------------------------------------------------------------------
def test_cli_parser() -> None:
    p = build_parser()
    a = p.parse_args(["down", "--purge", "-f", "x.yaml"])
    assert a.command == "down" and a.purge and a.file == Path("x.yaml")
    a = p.parse_args(["status", "--json"])
    assert a.json and a.file == Path("mockyard.yaml") and a.workspace is None
    a = p.parse_args(["kubectl", "target-a", "--", "get", "ns", "-A"])
    assert a.cluster == "target-a" and a.args == ["get", "ns", "-A"]
    a = p.parse_args(["kubeconfig", "hub", "--workspace", "/w"])
    assert a.cluster == "hub" and a.workspace == Path("/w")
    with pytest.raises(SystemExit):
        p.parse_args(["frobnicate"])


def test_cli_expected_failure_is_one_line_plus_hint(tmp_path: Path, capsys) -> None:
    rc = cli_main(["status", "-f", str(tmp_path / "missing.yaml")])
    err = capsys.readouterr().err
    assert rc == 1
    assert err.startswith("error: invalid topology file")
    assert "hint: pass -f" in err and "Traceback" not in err


def test_cli_kubeconfig_and_kubectl(tmp_path: Path, capsys, monkeypatch) -> None:
    runner = FakeRunner()
    env = Environment.load(EXAMPLES / "single-cluster.yaml", workspace=tmp_path, runner=runner)
    monkeypatch.setattr("mockyard.cli.app._environment", lambda args: env)
    assert cli_main(["kubeconfig", "main"]) == 1
    assert "run `mockyard up`" in capsys.readouterr().err
    env.hub.kubeconfig.parent.mkdir(parents=True)
    env.hub.kubeconfig.write_text("apiVersion: v1\n")
    assert cli_main(["kubeconfig", "main"]) == 0
    assert capsys.readouterr().out.strip() == str(env.hub.kubeconfig)
    seen: list[list[str]] = []
    monkeypatch.setattr(runner, "passthrough", lambda argv, env=None: seen.append(argv) or 7)
    assert cli_main(["kubectl", "main", "--", "get", "ns"]) == 7
    assert seen == [["kubectl", "--kubeconfig", str(env.hub.kubeconfig), "get", "ns"]]
    assert cli_main(["kubeconfig", "ghost"]) == 1
    assert "no cluster 'ghost'" in capsys.readouterr().err


# -- ownership of the names (two checkouts of one topology) -------------------------------------
def _proxy(runner: FakeRunner, env: Environment, workspace: str | None) -> None:
    from mockyard.cluster.mirror_env import ENV_LABEL, ROLE, ROLE_LABEL, WORKSPACE_LABEL

    labels = {ENV_LABEL: env.name, ROLE_LABEL: ROLE}
    if workspace is not None:
        labels[WORKSPACE_LABEL] = workspace
    runner.on("inspect", env.proxy_name,
              stdout=[{"State": {"Status": "running"}, "Config": {"Labels": labels}}])


def _removals(runner: FakeRunner) -> list[str]:
    removed: list[str] = []

    def rm(argv: tuple[str, ...], _i: str | None) -> tuple[int, str, str]:
        removed.append(argv[-1])
        runner.on("ps", stdout="[]")
        return 0, "", ""

    runner.on("podman", "rm", "-f", fn=rm)
    return removed


def test_down_and_up_refuse_an_environment_of_another_workspace(tmp_path: Path) -> None:
    runner = FakeRunner()
    env = three(tmp_path, runner)
    runner.on("ps", stdout=ps(("my-demo-hub", "running", env.network)))
    _proxy(runner, env, "/elsewhere/checkout")
    removed = _removals(runner)
    with pytest.raises(MockyardError, match="belongs to the workspace /elsewhere/checkout") as ei:
        env.down()
    assert "--force" in (ei.value.hint or "")
    with pytest.raises(MockyardError, match="belongs to the workspace /elsewhere/checkout"):
        env.up()
    assert removed == [] and not runner.commands("create", "cluster")
    env.down(force=True)  # that workspace is gone
    assert "my-demo-hub-control-plane" in removed


@pytest.mark.parametrize("owner", ["self", None])
def test_down_removes_an_environment_of_this_or_an_unknown_workspace(
        tmp_path: Path, owner: str | None) -> None:
    runner = FakeRunner()
    env = three(tmp_path, runner)
    runner.on("ps", stdout=ps(("my-demo-hub", "running", env.network)))
    _proxy(runner, env, str(env.workspace) if owner == "self" else None)  # None: older proxy
    removed = _removals(runner)
    assert env.down().deleted == ["my-demo-hub"]
    assert "my-demo-hub-control-plane" in removed


def test_down_skips_a_same_named_container_on_another_network(tmp_path: Path) -> None:
    runner = FakeRunner()
    env = three(tmp_path, runner)
    runner.on("ps", stdout=ps(("my-demo-hub", "running", "kind")))
    removed = _removals(runner)
    assert env.down().deleted == []
    assert "my-demo-hub-control-plane" not in removed  # `up` refuses it as foreign, too


def test_proxy_is_labelled_with_its_workspace_and_seen_started_across_a_rotation(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = FakeRunner()
    env = three(tmp_path, runner)
    log = env.layout.registry_log
    log.parent.mkdir(parents=True)
    old = {"event": "start", "t": 1.0, "pid": 1}
    log.with_name(log.name + ".1").write_text(json.dumps(old) + "\n")
    log.write_text(json.dumps({**old, "t": 2.0}) + "\n")

    def run(argv: tuple[str, ...], _i: str | None) -> tuple[int, str, str]:
        # the new proxy starts and its first record rotates the log: one old start is lost
        log.replace(log.with_name(log.name + ".1"))
        log.write_text(json.dumps({**old, "t": 3.0}) + "\n")
        return 0, "", ""

    runner.on("podman", "run", "-d", fn=run)
    monkeypatch.setattr("mockyard.cluster.mirror_env.time.sleep", lambda _s: None)
    env._start_proxy("img", "code", False)
    [argv] = runner.commands("run", "-d")
    assert f"io.mockyard.workspace={env.workspace}" in argv


# -- down with a topology whose files are gone --------------------------------------------------
LEFTOVER_TOPOLOGY = """\
schema: 1
name: gone
clusters:
  main: {profile: profiles/custom.yaml, roles: [hub, target]}
mounts: {mocks: mocks}
hub_setup:
  - setup/app.yaml
"""


def test_down_works_when_files_the_topology_names_are_gone(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    from mockyard.cluster.environment import DownResult

    topo = tmp_path / "mockyard.yaml"
    topo.write_text(LEFTOVER_TOPOLOGY)  # profile file, mocks folder and hub_setup file missing
    (tmp_path / "mockyard.lock.yaml").write_text("not: [a lock")
    seen: list[Environment] = []

    def down(self: Environment, *, purge: bool = False, force: bool = False) -> DownResult:
        seen.append(self)
        return DownResult([], False, purge, 0.0)

    monkeypatch.setattr(Environment, "down", down)
    assert cli_main(["down", "-f", str(topo), "--workspace", str(tmp_path)]) == 0
    [env] = seen
    assert env.name == "gone" and env.hub.name == "my-gone-main" and env.lock is None
    assert cli_main(["status", "-f", str(topo), "--workspace", str(tmp_path)]) == 1
    assert "file not found" in capsys.readouterr().err  # status stays strict


def test_down_with_an_unreadable_topology_says_why(tmp_path: Path, capsys) -> None:
    topo = tmp_path / "mockyard.yaml"
    topo.write_text("schema: 1\nname: [broken\n")
    assert cli_main(["down", "-f", str(topo), "--workspace", str(tmp_path)]) == 1
    err = capsys.readouterr().err
    assert "not valid YAML" in err and "reads the environment's name" in err


def test_wire_without_an_environment_fails_before_doing_work(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = three(tmp_path, FakeRunner())
    monkeypatch.setattr(Environment, "sync_emulator_config",
                        lambda self, **_k: pytest.fail("config synced"))
    monkeypatch.setattr(Environment, "derived_images", lambda self: pytest.fail("image built"))
    with pytest.raises(MockyardError, match="is not up") as ei:
        env.wire()
    assert ei.value.hint == "run `mockyard up`"


def test_messages_name_the_state_file(tmp_path: Path, caplog) -> None:
    runner = FakeRunner()
    env = three(tmp_path, runner)
    runner.on("ps", stdout=ps(("my-demo-hub", "running", env.network)))
    with pytest.raises(MockyardError, match=r"state file \(env.json\) missing"):
        env._existing_state()
    runner.on("ps", stdout="[]")
    _record(env, env.topology_hash)
    with caplog.at_level("INFO"):
        assert env._existing_state() == "absent"
    assert "removing stale state file (env.json)" in caplog.text
