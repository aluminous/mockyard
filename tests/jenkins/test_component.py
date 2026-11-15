"""The `jenkins` hub component: topology section, ordering, aliases, manifests, health."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mockyard.cluster.components import default_registry, order
from mockyard.cluster.components.jenkins import (
    JenkinsComponent,
    checks,
    health,
    pinned_plugins,
    recipe_version,
)
from mockyard.cluster.environment import Environment
from mockyard.cluster.profiles import ComponentPin, load_profile
from mockyard.core.errors import MockyardError, TopologyError
from mockyard.core.runner import CommandRunner
from mockyard.jenkins.manifests import JenkinsPlan, init_script, manifests, wait_script

REPO = Path(__file__).resolve().parents[2]
EXAMPLE = REPO / "examples" / "jenkins" / "mockyard.yaml"


class NullRunner(CommandRunner):
    """No subprocess: every command succeeds with the scripted stdout (by substring)."""

    def __init__(self, replies: dict[str, Any] | None = None) -> None:
        super().__init__()
        self.replies = replies or {}
        self.calls: list[tuple[str, ...]] = []

    def _spawn(self, argv: tuple[str, ...], input: str | None, env: Any, timeout: float,
               cwd: Any) -> tuple[int, str, str]:
        self.calls.append(argv)
        line = " ".join(argv)
        for key, value in self.replies.items():
            if key in line:
                if value is None:
                    return 1, "", "error: the server is currently unable to handle the request"
                return 0, json.dumps(value), ""
        return 0, "", ""


@pytest.fixture(autouse=True)
def _no_image_builds(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def fake(name: str) -> Any:
        return SimpleNamespace(name=name, archive=tmp_path / "x.tar", platform="linux/arm64",
                               seconds=0.0)

    monkeypatch.setattr(Environment, "emulator_build",
                        lambda self: fake("localhost/mockyard/emulators:0-abc"))
    monkeypatch.setattr(Environment, "jenkins_build",
                        lambda self: fake("localhost/mockyard/jenkins:2.426.1-abc"))


def _env(tmp_path: Path, text: str | None = None) -> Environment:
    if text is None:
        return Environment.load(EXAMPLE, workspace=tmp_path, runner=NullRunner())
    path = tmp_path / "mockyard.yaml"
    path.write_text(text)
    return Environment.load(path, workspace=tmp_path, runner=NullRunner())


def test_topology_section_order_and_aliases(tmp_path: Path) -> None:
    env = _env(tmp_path)
    assert env.hub.components == ("emulators", "jenkins") and env.jenkins_enabled
    env.sync_emulator_config()
    plan = env.jenkins_plan(image=False)
    assert plan.hostnames == ("jenkins", "jenkins.acme.test")
    assert plan.url == "http://jenkins.acme.test/"
    assert plan.labels == ("jenkins-slave",)  # examples/jenkins/mockyard.yaml
    # Jenkins waits for every emulator hostname (not its own).
    assert {"ghes", "ghes.acme.test", "inventory", "inventory.acme.test"} <= set(plan.wait_for)
    assert "jenkins" not in plan.wait_for
    rules = {(a.hostname, a.target) for a in env.aliases()["hub"]}
    assert ("jenkins", "jenkins.mockyard-jenkins.svc.cluster.local") in rules
    assert ("jenkins.acme.test", "jenkins.mockyard-jenkins.svc.cluster.local") in rules
    assert ("ghes.acme.test", "ghes.mockyard-system.svc.cluster.local") in rules
    assert "tcp:jenkins.acme.test:80" in env.expected_checks(env.hub)
    from mockyard.fetch.jenkins_plugins import load_declared

    assert set(load_declared().plugins) <= set(plan.plugins)  # the lock's resolved closure
    assert len(plan.plugins) > len(load_declared().plugins)
    assert env.setup_variables(env.hub)["ghes.url"] == "http://ghes.acme.test"
    assert env.jenkins_plan().image == "localhost/mockyard/jenkins:2.426.1-abc"
    ctx = env.component_context()
    assert ctx.options["jenkins"].image == env.jenkins_plan().image
    env.check()


def test_ordering_and_hash(tmp_path: Path) -> None:
    base = "schema: 1\nname: x\nclusters:\n  hub: {roles: [hub], components: [jenkins]}\n"
    env = _env(tmp_path, base + "emulators: {}\n")
    assert env.hub.components == ("emulators", "jenkins")  # re-ordered by `after`
    assert env.jenkins_plan(image=False).hostnames == ("jenkins",)
    reg = default_registry()
    names = [c.name for c in order([reg.get("jenkins"), reg.get("istio"), reg.get("emulators")])]
    assert names == ["istio", "emulators", "jenkins"]
    plain = _env(tmp_path, "schema: 1\nname: x\nclusters:\n  hub: {roles: [hub]}\n")
    with_jenkins = _env(tmp_path, "schema: 1\nname: x\nclusters:\n  hub: {roles: [hub]}\n"
                                  "jenkins: {}\n")
    assert with_jenkins.hub.components == ("jenkins",)
    assert plain.topology_hash == with_jenkins.topology_hash  # re-applied by every `up`
    off = _env(tmp_path, "schema: 1\nname: x\nclusters:\n  hub: {roles: [hub]}\n"
                         "jenkins: {enabled: false}\n")
    assert not off.jenkins_enabled and off.aliases() == {}
    # Jenkins without emulators: only its own aliases, nothing to wait for.
    assert {a.hostname for a in with_jenkins.aliases()["hub"]} == {"jenkins"}
    assert with_jenkins.jenkins_plan(image=False).wait_for == ()


@pytest.mark.parametrize(("snippet", "message"), [
    ("jenkins: {hostnames: [jenkins]}", "always a hostname"),
    ("jenkins: {hostnames: [Bad_Name]}", "not a valid lowercase DNS name"),
    ("jenkins: {heap: 2GB}", "jenkins.heap"),
    ("jenkins: {executors: 0}", "jenkins.executors"),
    ("jenkins: {colour: red}", "jenkins.colour: unknown key"),
    ("jenkins: {labels: ['a b']}", "letters, digits"),
    ("jenkins: {labels: [\"x'\"]}", "letters, digits"),
])
def test_topology_errors(tmp_path: Path, snippet: str, message: str) -> None:
    with pytest.raises(TopologyError, match=message):
        _env(tmp_path, f"schema: 1\nname: x\nclusters:\n  hub: {{roles: [hub]}}\n{snippet}\n")


def test_profile_pin_must_match_the_recipe() -> None:
    modern = load_profile("modern", REPO)
    assert modern.jenkins is not None and modern.jenkins.version == recipe_version() == "2.479.1"
    JenkinsComponent().check(modern)
    other = modern.model_copy(update={"jenkins": ComponentPin(version="2.440.1")})
    with pytest.raises(MockyardError, match="pins Jenkins 2.440.1"):
        JenkinsComponent().check(other)
    assert JenkinsComponent().images(modern) == []


def test_manifests() -> None:
    plan = JenkinsPlan(image="localhost/mockyard/jenkins:2.426.1-abc",
                       hostnames=("jenkins", "jenkins.acme.test"),
                       wait_for=("ghes.acme.test", "inventory"), plugins=pinned_plugins())
    objs = manifests(plan)
    assert [(o["kind"], o["metadata"]["name"]) for o in objs] == [
        ("Namespace", "mockyard-jenkins"), ("ConfigMap", "jenkins-init"), ("Deployment", "jenkins"),
        ("Service", "jenkins")]
    deploy = objs[2]
    assert deploy["spec"]["strategy"] == {"type": "Recreate"}
    pod = deploy["spec"]["template"]["spec"]
    [c] = pod["containers"]
    assert c["image"] == plan.image and c["imagePullPolicy"] == "IfNotPresent"
    opts = next(e["value"] for e in c["env"] if e["name"] == "JAVA_OPTS")
    for flag in ("-Xmx768m", "-Djenkins.install.runSetupWizard=false",
                 "-Dhudson.model.UpdateCenter.never=true", "-Dsun.net.inetaddr.negative.ttl=0"):
        assert flag in opts.split()
    assert c["resources"]["limits"] == {"memory": "2Gi"}
    assert c["readinessProbe"]["httpGet"] == {"path": "/api/json?tree=mode", "port": 8080}
    assert c["startupProbe"]["failureThreshold"] * c["startupProbe"]["periodSeconds"] >= 300
    assert {"name": "home", "emptyDir": {}} in pod["volumes"]
    [init] = pod["initContainers"]
    script = init["command"][-1]
    assert init["image"] == plan.image and "ghes.acme.test inventory" in script
    assert "getent hosts" in script
    svc = objs[3]["spec"]
    assert [(p["port"], p["targetPort"]) for p in svc["ports"]] == [(80, 8080), (8080, 8080)]
    groovy = objs[1]["data"]["mockyard.groovy"]
    assert "setNumExecutors(2)" in groovy and "setQuietPeriod(0)" in groovy
    assert "loc.setUrl('http://jenkins.acme.test/')" in groovy
    assert "SecurityRealm.NO_AUTHENTICATION" in groovy
    assert "j.setLabelString('')" in groovy  # no labels by default
    labelled = manifests(JenkinsPlan(image=plan.image, labels=("jenkins-slave", "linux")))
    assert "j.setLabelString('jenkins-slave linux')" in labelled[1]["data"]["mockyard.groovy"]
    assert (labelled[2]["spec"]["template"]["metadata"]["annotations"]
            != manifests(JenkinsPlan(image=plan.image))[2]["spec"]["template"]["metadata"][
                "annotations"])  # changing labels rolls the pod (init.groovy.d runs on start)
    # A different init script (executors) rolls the pod.
    other = manifests(JenkinsPlan(image=plan.image, executors=4))
    a = deploy["spec"]["template"]["metadata"]["annotations"]["mockyard.io/init-hash"]
    b = other[2]["spec"]["template"]["metadata"]["annotations"]["mockyard.io/init-hash"]
    assert a != b and "initContainers" not in other[2]["spec"]["template"]["spec"]
    assert init_script(plan).count("setUrl") == 1 and "3" in wait_script(["x"])


def test_health_and_status_checks() -> None:
    plan = JenkinsPlan(image="", plugins=("git", "workflow-cps", "structs"),
                       labels=("jenkins-slave",))
    plugins = {"plugins": [
        {"shortName": "git", "active": True,
         "dependencies": [{"shortName": "git-client", "optional": False},
                          {"shortName": "token-macro", "optional": True}]},
        {"shortName": "workflow-cps", "active": False},
        {"shortName": "javax-activation-api", "active": True}]}
    runner = NullRunner({"proxy/computer/(built-in)/api/json": {"assignedLabels": [
                             {"name": "built-in"}, {"name": "jenkins-slave"}]},
                         "proxy/api/json": {"mode": "NORMAL", "numExecutors": 2},
                         "proxy/pluginManager": plugins})
    kubectl = SimpleNamespace(run=lambda *a, **k: runner.run(["kubectl", *a],
                                                              check=False, timeout=5))
    h = health(kubectl, plan)  # type: ignore[arg-type]
    assert h.up and h.executors == 2 and h.inactive == ("workflow-cps",)
    assert h.missing == ("structs",) and h.extra == ("javax-activation-api",) and not h.ok
    assert h.unmet == ("git needs git-client",)  # an optional dependency is not required
    assert any("services/jenkins:http/proxy/pluginManager/api/json?depth=1" in " ".join(c)
               for c in runner.calls)
    [up, plug] = checks(kubectl, plan)  # type: ignore[arg-type]
    assert up.name == "jenkins" and up.level == "ok"
    assert "labels built-in jenkins-slave" in up.detail and h.missing_labels == ()
    unlabelled = NullRunner({"proxy/computer/(built-in)/api/json": {"assignedLabels": [
                                 {"name": "built-in"}]},
                             "proxy/api/json": {"mode": "NORMAL", "numExecutors": 2},
                             "proxy/pluginManager": {"plugins": []}})
    ku = SimpleNamespace(run=lambda *a, **k: unlabelled.run(["kubectl", *a], check=False,
                                                             timeout=5))
    [bad, _] = checks(ku, JenkinsPlan(image="", labels=("jenkins-slave",)))  # type: ignore[arg-type]
    assert bad.level == "fail" and "lacks label(s) jenkins-slave" in bad.detail
    assert plug.level == "fail"
    assert "3 failed: workflow-cps, structs, git needs git-client" in plug.detail
    down = NullRunner({"proxy/api/json": None})
    kd = SimpleNamespace(run=lambda *a, **k: down.run(["kubectl", *a], check=False, timeout=5))
    [only] = checks(kd, plan)  # type: ignore[arg-type]
    assert only.level == "fail" and "not answering" in only.detail
