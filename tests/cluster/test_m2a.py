"""M2a units: emulator plan and manifests, config sync, aliases, hub_setup, image source choice."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
import yaml
from fakes import EXAMPLES, REPO, FakeRunner

from mockyard.cluster import dns
from mockyard.cluster.emulators import (
    EXTRAS,
    ContainerExtras,
    emulator_variables,
    manifests,
    mock_hostnames,
    plan,
    sync_config,
    target_alias,
)
from mockyard.cluster.engine import ContainerEngine
from mockyard.cluster.environment import Environment
from mockyard.cluster.images import ImageArchive, RuntimeImageSource, ensure_node_image
from mockyard.cluster.setup import configmap_from_files, render_hub_setup
from mockyard.cluster.topology import load_topology
from mockyard.core.errors import TopologyError

STANDIN = REPO / "examples" / "standin"
MOCKS = EXAMPLES / "mocks"
IMAGE = "localhost/mockyard/emulators:0.0.1-abc"


def test_plan_follows_the_registry(tmp_path: Path) -> None:
    from mockyard.serve.components import COMPONENTS

    p = plan(IMAGE, STANDIN / "config", MOCKS)
    assert (
        p.names
        == [n for n in COMPONENTS if n in ("ghes", "mocks")]
        == list(n for n in COMPONENTS if n in p.names)
    )
    ghes, mocks = p.component("ghes"), p.component("mocks")
    assert ghes and ghes.port == 7301
    assert ghes.hostnames[:3] == ("ghes", "ghes.acme.test", "api.ghes.acme.test")
    assert len(ghes.hostnames) == 23  # + the other subdomain-isolation names
    assert mocks and mocks.port == 7302 and mocks.hostnames == ("inventory", "inventory.corp.test")
    empty = plan(IMAGE, tmp_path, None)
    assert empty.names == ["mocks"] and "ghes" in empty.skipped and not empty.mocks_mounted


def test_manifests_pod_services_and_volumes() -> None:
    objs = manifests(plan(IMAGE, STANDIN / "config", MOCKS))
    kinds = [(o["kind"], o["metadata"]["name"]) for o in objs]
    assert kinds == [
        ("Namespace", "mockyard-system"),
        ("Deployment", "emulators"),
        ("Service", "control"),
        ("Service", "ghes"),
        ("Service", "mocks"),
    ]
    pod = objs[1]["spec"]["template"]["spec"]
    assert objs[1]["spec"]["strategy"] == {"type": "Recreate"}
    by = {c["name"]: c for c in pod["containers"]}
    assert list(by) == ["control", "ghes", "mocks"]
    assert by["control"]["args"][-2:] == ["--expect", "ghes,mocks"]
    assert "--journal" in by["control"]["args"]
    assert by["ghes"]["args"][:3] == ["ghes", "--host", "0.0.0.0"]
    assert by["ghes"]["readinessProbe"]["httpGet"] == {"path": "/healthz", "port": 7301}
    assert all(c["image"] == IMAGE and c["imagePullPolicy"] == "IfNotPresent" for c in by.values())
    mounts = {m["mountPath"]: m for m in by["mocks"]["volumeMounts"]}
    assert mounts["/mockyard/share/config"] == {
        "name": "share",
        "mountPath": "/mockyard/share/config",
        "subPath": "config",
        "readOnly": True,
    }
    assert mounts["/mockyard/share/state"]["subPath"] == "state"
    assert mounts["/mockyard/mocks"]["readOnly"] is True
    vols = {v["name"]: v for v in pod["volumes"]}
    assert vols["share"]["hostPath"]["path"] == "/mockyard/share"
    assert vols["mocks"]["hostPath"]["path"] == "/mockyard/mocks" and "emptyDir" in vols["data"]
    ghes_svc = objs[3]["spec"]["ports"]
    assert ghes_svc == [
        {"name": "http", "port": 80, "targetPort": 7301},
        {"name": "native", "port": 7301, "targetPort": 7301},
    ]
    no_mocks = manifests(plan(IMAGE, STANDIN / "config", None))
    assert (
        "emptyDir"
        in {v["name"]: v for v in no_mocks[1]["spec"]["template"]["spec"]["volumes"]}["mocks"]
    )


def test_per_component_extras_hook() -> None:
    EXTRAS["ghes"] = lambda p: ContainerExtras(
        args=("--x",),
        volumes=({"name": "kc", "secret": {"secretName": "s"}},),
        volume_mounts=({"name": "kc", "mountPath": "/kc"},),
    )
    try:
        objs = manifests(plan(IMAGE, STANDIN / "config", MOCKS))
    finally:
        del EXTRAS["ghes"]
    pod = objs[1]["spec"]["template"]["spec"]
    ghes = next(c for c in pod["containers"] if c["name"] == "ghes")
    assert ghes["args"][-1] == "--x" and {"name": "kc", "mountPath": "/kc"} in ghes["volumeMounts"]
    assert {"name": "kc", "secret": {"secretName": "s"}} in pod["volumes"]


def test_target_alias_and_variables() -> None:
    svc, ep = target_alias("ghes", "10.89.0.5", 30301)
    assert svc["spec"] == {"ports": [{"name": "http", "port": 80, "targetPort": 30301}]}
    assert ep["subsets"] == [
        {"addresses": [{"ip": "10.89.0.5"}], "ports": [{"name": "http", "port": 30301}]}
    ]
    v = emulator_variables(plan(IMAGE, STANDIN / "config", MOCKS), mock_hostnames(MOCKS))
    assert v["emulators.image"] == IMAGE
    assert v["ghes.url"] == "http://ghes.acme.test" and v["ghes.api_url"].endswith("/api/v3")
    assert v["mocks.inventory.url"] == "http://inventory"
    assert v["control.url"] == "http://control.mockyard-system.svc.cluster.local"


def test_mock_claimed_ports_open_on_the_mocks_services(tmp_path: Path) -> None:
    """shipit F6: `prometheus-operated.monitoring.svc:9090` timed out: mocks answered on 80
    only. `hostnames: [host:port]` opens the port in the hub and in targets."""
    mocks = tmp_path / "mocks"
    shutil.copytree(MOCKS / "inventory", mocks / "inventory")
    (mocks / "prom").mkdir()
    (mocks / "prom" / "mock.yaml").write_text(
        "name: prom\nhostnames: [prometheus-operated.monitoring.svc:9090, other.svc:80]\n")
    (mocks / "prom" / "mock.py").write_text(
        "from mockyard.mocks import Mock\nmock = Mock('prom')\n")
    p = plan(IMAGE, STANDIN / "config", mocks)
    mc = p.component("mocks")
    assert mc and mc.ports == (9090,) and "prometheus-operated.monitoring.svc" in mc.hostnames
    svc = next(o for o in manifests(p) if o["kind"] == "Service"
               and o["metadata"]["name"] == "mocks")
    assert {"name": "p9090", "port": 9090, "targetPort": 7302} in svc["spec"]["ports"]
    svc, ep = target_alias("mocks", "10.89.0.5", 30302, mc.ports)
    assert svc["spec"]["ports"][1] == {"name": "p9090", "port": 9090, "targetPort": 30302}
    assert ep["subsets"][0]["ports"] == [{"name": "http", "port": 30302},
                                         {"name": "p9090", "port": 30302}]


def test_sync_config_keeps_the_executable_bit(tmp_path: Path) -> None:
    """prgate: the mirror wrote `ci/build.sh` 0644, so seeded repositories lost +x."""
    src, dest = tmp_path / "src", tmp_path / "dest"
    script = src / "ghes/repos/acme/app/ci/build.sh"
    script.parent.mkdir(parents=True)
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    assert sync_config(src, dest) is True
    copied = dest / "ghes/repos/acme/app/ci/build.sh"
    assert copied.stat().st_mode & 0o111
    script.chmod(0o644)  # a chmod alone is a change too
    assert sync_config(src, dest) is True and not copied.stat().st_mode & 0o111


def test_sync_config_mirrors_and_bumps_generation(tmp_path: Path) -> None:
    src, dest = tmp_path / "src", tmp_path / "dest"
    (src / "ghes/repos").mkdir(parents=True)
    (src / "ghes.yaml").write_text("a: 1\n")
    (src / "ghes/repos/x.txt").write_text("x")
    assert sync_config(src, dest) is True
    gen = (dest / ".generation").read_text()
    assert (dest / "ghes/repos/x.txt").read_text() == "x"
    assert sync_config(src, dest) is False and (dest / ".generation").read_text() == gen
    (src / "ghes/repos/x.txt").unlink()
    (src / "ghes.yaml").write_text("a: 2\n")
    assert sync_config(src, dest) is True
    assert not (dest / "ghes/repos").exists() and (dest / "ghes.yaml").read_text() == "a: 2\n"
    assert (dest / ".generation").read_text() != gen


def test_alias_corefile_patch() -> None:
    cf = ".:53 {\n    errors\n    kubernetes cluster.local\n}\n"
    a = [dns.AliasRule("ghes.acme.test", "ghes.mockyard-system.svc.cluster.local")]
    out = dns.patch_corefile(cf, [], aliases=a)
    assert out.splitlines()[2] == (
        "    rewrite name exact ghes.acme.test ghes.mockyard-system.svc.cluster.local answer auto"
    )
    assert dns.patch_corefile(out, [], aliases=a) == out
    assert dns.patch_corefile(out, []) == cf
    assert dns.managed_aliases(out) == a
    legacy = dns.patch_corefile(cf, [], aliases=a, legacy=True)
    assert r"name regex ^ghes\.acme\.test\.$ ghes.mockyard-system.svc.cluster.local." in legacy
    assert dns.managed_aliases(legacy) == a
    with pytest.raises(Exception, match="no `.:53"):
        dns.patch_corefile("x.org:53 {\n}\n", [], aliases=a)


def _example(tmp_path: Path, runner: FakeRunner) -> Environment:
    return Environment.load(EXAMPLES / "hub-emulators.yaml", workspace=tmp_path, runner=runner)


def test_status_lists_app_events_declared_never_sent(tmp_path: Path, monkeypatch) -> None:
    import mockyard.cluster.hub as hub_mod

    env = _example(tmp_path, FakeRunner())
    health = {"ok": True, "components": {"ghes": {"ok": True, "ghes": {
        "events_never_sent": {"ci-bot": ["pull_request_review"]}}}}}
    monkeypatch.setattr(hub_mod, "control_health", lambda k: health)
    checks = {c.name: c for c in env.emulator_checks()}
    assert checks["emulator ghes"].level == "ok"
    assert checks["emulator ghes"].detail == (
        "healthy; declared, never sent: app ci-bot: pull_request_review")


def test_environment_with_emulators(tmp_path: Path, monkeypatch) -> None:
    env = _example(tmp_path, FakeRunner())
    assert env.hub.components == ("emulators",)
    assert env.cluster("target-a").components == ("istio", "argo-rollouts")
    fake = type(
        "B",
        (),
        {"name": IMAGE, "archive": tmp_path / "e.tar", "platform": "linux/arm64", "seconds": 0.0},
    )()
    monkeypatch.setattr(Environment, "emulator_build", lambda self: fake)
    env.sync_emulator_config()
    assert (env.layout.share_config / "ghes.yaml").is_file()
    from mockyard_emulators.ghes.isolation import subdomain_hostnames

    isolation = subdomain_hostnames("ghes.acme.test")  # api.ghes.acme.test, raw..., ...
    aliases = env.aliases()
    assert {(a.hostname, a.target) for a in aliases["hub"]} == {
        ("ghes", "ghes.mockyard-system.svc.cluster.local"),
        ("ghes.acme.test", "ghes.mockyard-system.svc.cluster.local"),
        *((n, "ghes.mockyard-system.svc.cluster.local") for n in isolation),
        ("inventory", "mocks.mockyard-system.svc.cluster.local"),
        ("inventory.corp.test", "mocks.mockyard-system.svc.cluster.local"),
    }
    assert {a.hostname for a in aliases["target-a"]} == {
        "ghes",
        "ghes.acme.test",
        *isolation,
        "inventory",
        "inventory.corp.test",
    }
    # The isolation names are verified like the hostname: connect on 80 in every cluster.
    for h in (env.hub, env.cluster("target-a")):
        assert {f"tcp:{n}:80" for n in isolation} <= set(env.expected_checks(h))
    exposes = {(e.name, e.namespace, e.node_port) for e in env.effective_exposes()}
    assert {("ghes", "mockyard-system", 30301), ("mocks", "mockyard-system", 30302)} <= exposes
    assert "tcp:ghes.acme.test:80" in env.expected_checks(env.hub)
    assert "tcp:inventory.corp.test:80" in env.expected_checks(env.cluster("target-b"))
    v = env.setup_variables(env.hub)
    assert v["emulators.image"] == IMAGE and v["expose.release-api.port"] == "30080"
    objs = render_hub_setup(env.topology.hub_setup, v)
    assert [(o["kind"], o["metadata"]["name"]) for o in objs][:2] == [
        ("ConfigMap", "standin-config"),
        ("Namespace", "app"),
    ]
    deploy = next(o for o in objs if o["kind"] == "Deployment")
    assert deploy["spec"]["template"]["spec"]["containers"][0]["image"] == IMAGE
    # ConfigMap files are not rendered: the template keeps its SpEL expressions.
    assert "${ templateVariables.callbackUrl }" in objs[0]["data"]["template.json"]
    env.check()


def test_hash_ignores_emulators(tmp_path: Path, write_topology) -> None:
    base = "schema: 1\nname: x\nclusters:\n  hub: {roles: [hub]}\n"
    e1 = Environment.load(write_topology(base, "a.yaml"), workspace=tmp_path, runner=FakeRunner())
    e2 = Environment.load(
        write_topology(base + "emulators: {}\n", "b.yaml"), workspace=tmp_path, runner=FakeRunner()
    )
    assert e2.emulators_enabled and e2.hub.components == ("emulators",)
    assert e1.topology_hash == e2.topology_hash


def test_topology_emulator_and_hub_setup_errors(write_topology, tmp_path: Path) -> None:
    base = "schema: 1\nname: x\nclusters:\n  hub: {roles: [hub]}\n"
    for text, msg in [
        ("emulators: {config: nope}\n", "emulators.config: directory not found"),
        ("emulators: {expose_to_targets: [ghes]}\n", "needs a target cluster"),
        ("hub_setup: [nope.yaml]\n", "hub_setup[0].path: file not found"),
        (
            "hub_setup: [{path: a, configmap: {name: c, namespace: n, files: {k: a}}}]\n",
            "exactly one of",
        ),
        ("images: {source: ftp}\n", "images.source"),
    ]:
        with pytest.raises(TopologyError, match=msg.replace("[", r"\[")):
            load_topology(write_topology(base + text, "bad.yaml"))
    topo = load_topology(
        write_topology(base + "images: {source: curl-oci, refs: [python:3.12-alpine]}\n")
    )
    assert topo.images.source == "curl-oci" and topo.images.refs[0].ref == "python:3.12-alpine"


def test_unknown_expose_to_targets_entry(tmp_path: Path, monkeypatch) -> None:
    data = yaml.safe_load((EXAMPLES / "hub-emulators.yaml").read_text())
    data["emulators"]["expose_to_targets"] = ["nosuch"]
    data["emulators"]["config"] = str(STANDIN / "config")
    data["mounts"]["mocks"] = str(MOCKS)
    data["hub_setup"] = []
    data["target_setup"] = [str(EXAMPLES / "setup/rollouts-notifications.yaml")]
    path = tmp_path / "t.yaml"
    path.write_text(yaml.safe_dump(data))
    env = Environment.load(path, workspace=tmp_path, runner=FakeRunner())
    fake = type(
        "B", (), {"name": IMAGE, "archive": tmp_path / "e.tar", "platform": "x", "seconds": 0.0}
    )()
    monkeypatch.setattr(Environment, "emulator_build", lambda self: fake)
    env.sync_emulator_config()
    with pytest.raises(Exception, match="unknown component or mock 'nosuch'"):
        env.check()


def test_image_source_choice_and_curl_node_image(tmp_path: Path, write_topology) -> None:
    base = "schema: 1\nname: x\nclusters:\n  hub: {roles: [hub]}\n"
    from mockyard.fetch.sources import CurlOciImageSource

    # Default: curl-oci when the system curl exists; `runtime` is an explicit fallback;
    # offline always uses the cache-backed curl-oci source.
    env = Environment.load(write_topology(base), workspace=tmp_path, runner=FakeRunner())
    assert isinstance(env.image_source, CurlOciImageSource)
    rt = Environment.load(
        write_topology(base + "images: {source: runtime}\n", "r.yaml"),
        workspace=tmp_path,
        runner=FakeRunner(),
    )
    assert isinstance(rt.image_source, RuntimeImageSource)
    off = Environment.load(
        write_topology(base + "images: {source: runtime}\n", "o.yaml"),
        workspace=tmp_path,
        runner=FakeRunner(),
        offline=True,
    )
    assert isinstance(off.image_source, CurlOciImageSource) and off.fetcher.offline

    digest = "sha256:" + "ab" * 32
    platform_digest = "sha256:" + "cd" * 32

    class Source:
        def fetch(self, ref: str, *, platform: str):  # noqa: ANN202
            a = ImageArchive(tmp_path / "node.tar", ("docker.io/kindest/node:v1",), platform)
            object.__setattr__(a, "manifest_digest", platform_digest)  # what curl-oci reports
            return a

    runner = FakeRunner()
    runner.on("info", stdout={"host": {"arch": "arm64"}})
    loaded = {"done": False}

    def inspect(argv: tuple[str, ...], _i: str | None) -> tuple[int, str, str]:
        if not loaded["done"]:
            return 1, "", "no such image"
        return 0, json.dumps([{"RepoDigests": [f"docker.io/kindest/node@{platform_digest}"]}]), ""

    def load(argv: tuple[str, ...], _i: str | None) -> tuple[int, str, str]:
        loaded["done"] = True
        return 0, "Loaded image: docker.io/kindest/node:v1\n", ""

    runner.on("image", "inspect", fn=inspect)
    runner.on("load", "-i", fn=load)
    eng = ContainerEngine("podman", runner)
    assert ensure_node_image(eng, f"kindest/node:v1@{digest}", Source()) == (
        "localhost/mockyard/kindest-node:v1"
    )
    assert runner.commands("tag", "docker.io/kindest/node:v1", "localhost/mockyard/kindest-node:v1")
    assert not runner.commands("pull")


def test_configmap_from_files(tmp_path: Path) -> None:
    (tmp_path / "t.json").write_text('{"x": "${trigger.parameters.sha}"}')
    cm = configmap_from_files("c", "app", {"t.json": tmp_path / "t.json"})
    assert cm["data"]["t.json"] == '{"x": "${trigger.parameters.sha}"}'


def test_cluster_facade_and_backend_errors(tmp_path: Path) -> None:
    from mockyard.testing.backend import BackendError, ClusterBackend
    from mockyard.testing.cluster import lookup

    env = Environment.load(EXAMPLES / "three-cluster.yaml", workspace=tmp_path, runner=FakeRunner())
    c = lookup(env.clusters, "target-a")
    assert c.name == "target-a" and c.kind_name == "my-demo-target-a" and c.roles == ("target",)
    with pytest.raises(KeyError, match="clusters: hub, target-a, target-b"):
        lookup(env.clusters, "nope")
    with pytest.raises(BackendError, match="runs no emulators"):
        ClusterBackend(environment=env).start()
    runner = FakeRunner()
    runner.on("ps", stdout="[]")
    emu = Environment.load(EXAMPLES / "hub-emulators.yaml", workspace=tmp_path, runner=runner)
    with pytest.raises(BackendError, match="is not up and --mockyard-no-up"):
        ClusterBackend(environment=emu, up=False).start()


def test_cli_config_push_needs_a_config(tmp_path: Path, capsys) -> None:
    from mockyard.cli import main

    shutil.copy(EXAMPLES / "single-cluster.yaml", tmp_path / "mockyard.yaml")
    (tmp_path / "setup").mkdir()
    shutil.copy(EXAMPLES / "setup/rollouts-notifications.yaml", tmp_path / "setup")
    assert main(["config", "push", "-f", str(tmp_path / "mockyard.yaml")]) == 1
    assert "no emulators.config folder" in capsys.readouterr().err
