"""The `up`/`down` speed-ups (docs/performance.md): Rollouts notification setup before the
controller starts, quicker readiness probes, one tag resolution per `up`, direct node removal."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from fakes import EXAMPLES, FakeRunner

from mockyard.cluster.components import argo_rollouts, istio
from mockyard.cluster.components.base import ComponentContext
from mockyard.cluster.engine import ContainerEngine
from mockyard.cluster.environment import Environment, UpResult
from mockyard.cluster.resolve import RunRegistryClient
from mockyard.cluster.wiring import WiringReport
from mockyard.fetch.oci import RegistryClient

CM = argo_rollouts.NOTIFICATION_CONFIGMAP
NS = argo_rollouts.NAMESPACE


def three(tmp_path: Path, runner: FakeRunner) -> Environment:
    return Environment.load(EXAMPLES / "three-cluster.yaml", workspace=tmp_path, runner=runner)


def _deployment(probe: dict[str, Any]) -> dict[str, Any]:
    return {"apiVersion": "apps/v1", "kind": "Deployment",
            "metadata": {"name": argo_rollouts.DEPLOYMENT, "namespace": NS},
            "spec": {"template": {"spec": {"containers": [
                {"name": "argo-rollouts", "image": "quay.io/argoproj/argo-rollouts:v1.8.3",
                 "imagePullPolicy": "Always", "readinessProbe": probe,
                 "livenessProbe": {"initialDelaySeconds": 30, "periodSeconds": 20}}]}}}}


def test_quick_readiness_only_touches_the_controllers_readiness_timing() -> None:
    probe = {"httpGet": {"path": "/metrics", "port": 8090}, "initialDelaySeconds": 10,
             "periodSeconds": 5, "failureThreshold": 3}
    other = _deployment(dict(probe))
    other["metadata"]["name"] = "something-else"
    [dep, untouched] = argo_rollouts.quick_readiness([_deployment(dict(probe)), other])
    c = dep["spec"]["template"]["spec"]["containers"][0]
    assert c["readinessProbe"] == {"httpGet": {"path": "/metrics", "port": 8090},
                                   "initialDelaySeconds": 1, "periodSeconds": 1,
                                   "failureThreshold": 3}
    assert c["livenessProbe"] == {"initialDelaySeconds": 30, "periodSeconds": 20}
    assert untouched["spec"]["template"]["spec"]["containers"][0]["readinessProbe"] == probe


def test_notification_objects_need_the_controllers_namespace() -> None:
    objs = [
        {"kind": "ConfigMap", "metadata": {"name": CM, "namespace": NS}},
        {"kind": "ConfigMap", "metadata": {"name": CM}},  # would land in `default`
        {"kind": "Secret", "metadata": {"name": argo_rollouts.NOTIFICATION_SECRET,
                                        "namespace": NS}},
        {"kind": "Namespace", "metadata": {"name": "release-app"}},
    ]
    assert argo_rollouts.notification_objects(objs) == [objs[0], objs[2]]


def test_rollouts_install_applies_setup_before_the_controller(tmp_path: Path) -> None:
    runner = FakeRunner()
    env = three(tmp_path, runner)
    h = env.clusters["target-a"]
    upstream_cm = {"apiVersion": "v1", "kind": "ConfigMap",
                   "metadata": {"name": CM, "namespace": NS}, "data": {"template.x": "up"}}
    upstream_secret = {"apiVersion": "v1", "kind": "Secret",
                       "metadata": {"name": argo_rollouts.NOTIFICATION_SECRET, "namespace": NS}}
    crd = {"apiVersion": "apiextensions.k8s.io/v1", "kind": "CustomResourceDefinition",
           "metadata": {"name": "rollouts.argoproj.io"}}
    files = {
        "install": tmp_path / "install.yaml",
        "notifications": tmp_path / "notifications.yaml",
    }
    files["install"].write_text(yaml.safe_dump_all([crd, _deployment(
        {"initialDelaySeconds": 10, "periodSeconds": 5})]))
    files["notifications"].write_text(yaml.safe_dump_all([upstream_cm, upstream_secret]))
    mine = {"apiVersion": "v1", "kind": "ConfigMap",
            "metadata": {"name": CM, "namespace": NS}, "data": {"service.webhook.x": "me"}}
    ctx = ComponentContext(runner, tmp_path, options={argo_rollouts.SETUP_OPTION: {
        "target-a": [mine]}})
    arts = argo_rollouts.ArgoRollouts().artifacts(h.profile)
    by_sha = {a.sha256: files[k] for k, a in arts.items()}
    ctx.artifact = lambda art, what=None: by_sha[art.sha256]  # type: ignore[method-assign]
    argo_rollouts.ArgoRollouts().install(h, ctx)
    applied = [json.loads(i or "{}")["items"] for a, i in runner.calls if "apply" in a]
    kinds = [[o["kind"] for o in items] for items in applied]
    assert kinds == [["Namespace"], ["CustomResourceDefinition"], ["Secret", "ConfigMap"],
                     ["Deployment"]]
    assert applied[2][1]["data"] == {"service.webhook.x": "me"}  # target_setup's, not upstream's
    c = applied[3][0]["spec"]["template"]["spec"]["containers"][0]
    assert c["imagePullPolicy"] == "Always"  # upstream's: each start asks the registry proxy
    assert (c["readinessProbe"]["initialDelaySeconds"], c["readinessProbe"]["periodSeconds"]) \
        == (1, 1)


def test_rollouts_setup_is_rendered_per_target(tmp_path: Path) -> None:
    runner = FakeRunner()
    runner.on("podman", "info", stdout={"host": {"arch": "arm64"}})
    env = three(tmp_path, runner)
    setup = env.rollouts_setup()
    assert sorted(setup) == ["target-a", "target-b"]
    for key, objs in setup.items():
        assert [(o["kind"], o["metadata"]["name"]) for o in objs] == [("ConfigMap", CM)]
        assert key in json.dumps(objs)  # ${cluster} rendered for this target
    ctx = env.component_context(["emulators"])
    assert argo_rollouts.SETUP_OPTION not in ctx.options
    assert env.component_context().options[argo_rollouts.SETUP_OPTION] == setup


def test_modern_istio_probes_the_gateway_every_second() -> None:
    assert istio.MODERN.istiod(None)["global.proxy.readinessPeriodSeconds"] == "1"
    assert "global.proxy.readinessPeriodSeconds" not in istio.MODERN.istiod(None, tuning=False)


# -- Istio harness tuning -------------------------------------------------------------------------
@pytest.mark.parametrize("family", [istio.MODERN, istio.LEGACY_1_10])
def test_istio_tuning_off_leaves_only_the_required_values(family: istio.Family) -> None:
    on, off = family.istiod(None), family.istiod(None, tuning=False)
    assert off == {}  # the chart's own defaults
    assert set(on) - set(off) == set(family.istiod_tuning)
    assert all(why for _, why in family.istiod_tuning.values())  # every override says why
    g_on, g_off = family.gateway("1.25.5"), family.gateway("1.25.5", tuning=False)
    assert set(g_on) - set(g_off) == set(family.gateway_tuning)
    assert not any("CLOUD_PLATFORM" in k or "resources" in k for k in g_off)
    if family is istio.LEGACY_1_10:  # still the official images, not gcr.io/istio-testing
        assert g_off["global.hub"] == "docker.io/istio"
    # the arm64 pilot image is not tuning: it is how 1.10 runs on arm64 at all
    assert family.istiod("x/pilot:1", tuning=False)["pilot.image"] == "x/pilot:1"


def test_istio_tuning_in_the_topology(tmp_path: Path, write_topology: Any) -> None:
    from mockyard.cluster.topology import load_topology

    base = (EXAMPLES / "three-cluster.yaml").read_text()
    for d in ("setup", "mocks"):
        if (EXAMPLES / d).is_dir():
            import shutil

            shutil.copytree(EXAMPLES / d, tmp_path / d, dirs_exist_ok=True)
    default = Environment(load_topology(write_topology(base)), workspace=tmp_path,
                          runner=FakeRunner())
    explicit = Environment(load_topology(write_topology(
        base + "istio: {harness_tuning: true}\n", "on.yaml")), workspace=tmp_path,
        runner=FakeRunner())
    off_runner = FakeRunner()
    off_runner.on("podman", "info", stdout={"host": {"arch": "arm64"}})
    off = Environment(load_topology(write_topology(
        base + "istio: {harness_tuning: false}\n", "off.yaml")), workspace=tmp_path,
        runner=off_runner)
    assert default.topology.istio.harness_tuning and not off.topology.istio.harness_tuning
    assert default.topology_hash == explicit.topology_hash  # existing environments unchanged
    assert off.topology_hash != default.topology_hash  # recreate-only, like other components
    assert off.component_context().options[istio.TUNING_OPTION] is False
    with pytest.raises(Exception, match="harness_tunin"):
        load_topology(write_topology(base + "istio: {harness_tunin: false}\n", "typo.yaml"))


@pytest.mark.parametrize("tuning", [True, False])
def test_istio_install_passes_the_chosen_values_to_helm(tmp_path: Path, tuning: bool,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    runner = FakeRunner()
    env = three(tmp_path, runner)
    h = env.clusters["target-a"]
    comp = istio.Istio()
    monkeypatch.setattr(istio.Istio, "charts", lambda self, profile, ctx: {
        c: f"/charts/{c}.tgz" for c in istio.CHARTS})
    ctx = ComponentContext(runner, tmp_path, platform="linux/arm64",
                           options={istio.TUNING_OPTION: tuning})
    comp.install(h, ctx)
    helm = [a for a, _ in runner.calls if a[0] == "helm"]
    sets = {a[3]: [a[i + 1] for i, x in enumerate(a) if x == "--set"] for a in helm}
    assert ("pilot.resources.requests.memory=256Mi" in sets["istiod"]) is tuning
    assert ("global.proxy.readinessPeriodSeconds=1" in sets["istiod"]) is tuning
    assert ("env.CLOUD_PLATFORM=none" in sets["istio-ingress"]) is tuning
    assert not any("imagePullPolicy" in v for vs in sets.values() for v in vs)


# -- one resolution per `up` -----------------------------------------------------------------
def test_run_registry_client_memoizes_only_inside_remembering(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []

    def pull(self: RegistryClient, ref: Any, platform: str) -> Any:
        calls.append((str(ref), platform))
        return object()

    monkeypatch.setattr(RegistryClient, "pull", pull)
    env = three(tmp_path, FakeRunner())
    client = env.client
    assert isinstance(client, RunRegistryClient)
    client.pull("python:3.12-alpine", "linux/arm64")
    client.pull("python:3.12-alpine", "linux/arm64")
    assert len(calls) == 2  # outside a run: always resolved
    with client.remembering():
        a = client.pull("python:3.12-alpine", "linux/arm64")
        b = client.pull("docker.io/library/python:3.12-alpine", "linux/arm64")  # same image
        with client.remembering():
            c = client.pull("python:3.12-alpine", "linux/arm64")
        client.pull("python:3.12-alpine", "linux/amd64")
        assert a is b is c
    assert len(calls) == 4
    client.pull("python:3.12-alpine", "linux/arm64")
    assert len(calls) == 5  # forgotten after the run


def test_up_remembers_pulls_for_the_whole_run(monkeypatch: pytest.MonkeyPatch,
                                              tmp_path: Path) -> None:
    seen: list[bool] = []

    def fake_up(self: Environment) -> UpResult:
        seen.append(self.client._memo is not None)
        return UpResult(True, 0.0, WiringReport())

    monkeypatch.setattr(Environment, "_up", fake_up)
    env = three(tmp_path, FakeRunner())
    env.up()
    assert seen == [True] and env.client._memo is None


# -- direct node removal -------------------------------------------------------------------------
@pytest.mark.parametrize(("provider", "kill"), [("podman", ["-t", "0"]), ("docker", [])])
def test_remove_node_kills_at_once_and_removes_kinds_volumes(provider: str,
                                                             kill: list[str]) -> None:
    runner = FakeRunner()
    runner.on("volume", "ls", stdout="v1\nv2\n")
    removed = ContainerEngine(provider, runner).remove_node("n-control-plane")  # type: ignore[arg-type]
    assert removed == ["v1", "v2"]
    argv = [a for a, _ in runner.calls]
    assert argv[0] == (provider, "rm", "-f", "-v", *kill, "n-control-plane")
    assert argv[1] == (provider, "volume", "ls", "--filter", "label=n-control-plane",
                       "--format", "{{.Name}}")
    assert argv[2] == (provider, "volume", "rm", "-f", "v1", "v2")


def test_remove_node_without_volumes_removes_none() -> None:
    runner = FakeRunner()
    assert ContainerEngine("podman", runner).remove_node("n") == []
    assert not any("rm" in a and "volume" in a for a, _ in runner.calls)
