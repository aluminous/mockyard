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
    # Of GHES's subdomain-isolation names, only the ones the emulator serves.
    assert [n for n in plan.wait_for if n.endswith(".ghes.acme.test")] == [
        "api.ghes.acme.test", "raw.ghes.acme.test"]
    assert ("uploads.ghes.acme.test", "ghes.mockyard-system.svc.cluster.local") in {
        (a.hostname, a.target) for a in env.aliases()["hub"]}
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
    ("jenkins: {executors: -1}", "jenkins.executors"),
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
                       wait_for=("ghes.acme.test", "inventory"), plugins=pinned_plugins(),
                       admin_token="11" + "a" * 32)
    objs = manifests(plan)
    assert [(o["kind"], o["metadata"]["name"]) for o in objs] == [
        ("Namespace", "mockyard-jenkins"), ("ConfigMap", "jenkins-init"),
        ("Secret", "jenkins-mockyard"), ("Deployment", "jenkins"), ("Service", "jenkins")]
    deploy = objs[3]
    assert deploy["spec"]["strategy"] == {"type": "Recreate"}
    pod = deploy["spec"]["template"]["spec"]
    [c] = pod["containers"]
    assert c["image"] == plan.image and c["imagePullPolicy"] == "IfNotPresent"
    env = {e["name"]: e["value"] for e in c["env"]}
    for flag in ("-Xmx768m", "-Djenkins.install.runSetupWizard=false",
                 "-Dhudson.model.UpdateCenter.never=true", "-Dsun.net.inetaddr.negative.ttl=0"):
        assert flag in env["JAVA_OPTS"].split()
    assert "CASC_JENKINS_CONFIG" not in env and "SECRETS" not in env  # no project folder
    assert c["resources"]["limits"] == {"memory": "2Gi"}
    # Readable whatever security is configured (503 while starting).
    assert c["readinessProbe"]["httpGet"] == {"path": "/whoAmI/api/json", "port": 8080}
    assert c["startupProbe"]["failureThreshold"] * c["startupProbe"]["periodSeconds"] >= 300
    assert {"name": "home", "emptyDir": {}} in pod["volumes"]
    assert not any(v["name"] == "config" for v in pod["volumes"])
    secret = objs[2]["stringData"]
    assert secret["admin-token"] == plan.admin_token
    assert json.loads(secret["mockyard.json"]) == {
        "admin": {"name": "mockyard", "token": plan.admin_token, "password": plan.admin_token},
        "security": None}
    [init] = pod["initContainers"]
    script = init["command"][-1]
    assert init["image"] == plan.image and "ghes.acme.test inventory" in script
    assert "getent hosts" in script
    svc = objs[4]["spec"]
    assert [(p["port"], p["targetPort"]) for p in svc["ports"]] == [(80, 8080), (8080, 8080)]
    groovy = objs[1]["data"]["mockyard.groovy"]
    assert "j.setNumExecutors(S.executors as int)" in groovy and "setQuietPeriod(0)" in groovy
    assert "hudson.model.Node.Mode.NORMAL" in groovy  # Mockyard's settings win over CasC
    assert "SecurityRealm.NO_AUTHENTICATION" in groovy and "DslScriptLoader" in groovy
    import base64
    import re

    [enc] = re.findall(r"decode\('([A-Za-z0-9+/=]+)'\)", groovy)
    assert json.loads(base64.b64decode(enc)) == {
        "executors": 2, "labels": [], "url": "http://jenkins.acme.test/",
        "configDir": "/mockyard/jenkins", "statusFile": "/var/jenkins_home/mockyard-status.json",
        "casc": False, "auth": "/run/mockyard/mockyard.json", "agents": []}
    labelled = manifests(JenkinsPlan(image=plan.image, labels=("jenkins-slave", "linux")))
    assert (labelled[3]["spec"]["template"]["metadata"]["annotations"]
            != manifests(JenkinsPlan(image=plan.image))[3]["spec"]["template"]["metadata"][
                "annotations"])  # changing labels rolls the pod (init.groovy.d runs on start)
    other = manifests(JenkinsPlan(image=plan.image, executors=4))
    a = deploy["spec"]["template"]["metadata"]["annotations"]["mockyard.io/init-hash"]
    b = other[3]["spec"]["template"]["metadata"]["annotations"]["mockyard.io/init-hash"]
    assert a != b and "initContainers" not in other[3]["spec"]["template"]["spec"]
    assert init_script(plan).count("loc.setUrl") == 1 and "3" in wait_script(["x"])
    # The project's folder: mounted, CasC and secrets pointed at, extra environment.
    full = manifests(JenkinsPlan(image=plan.image, config=True, casc=True, secrets=True,
                                 env=(("MOCKYARD_GHES_URL", "http://ghes.acme.test"),),
                                 security={"users": [], "anonymous_read": True}))
    fpod = full[3]["spec"]["template"]["spec"]
    fenv = {e["name"]: e["value"] for e in fpod["containers"][0]["env"]}
    assert fenv["CASC_JENKINS_CONFIG"] == "/mockyard/jenkins/casc"
    assert fenv["SECRETS"] == "/mockyard/jenkins/secrets"
    assert fenv["MOCKYARD_GHES_URL"] == "http://ghes.acme.test"
    assert {"name": "config", "hostPath": {"path": "/mockyard/share/jenkins",
                                           "type": "DirectoryOrCreate"}} in fpod["volumes"]
    assert json.loads(full[2]["stringData"]["mockyard.json"])["security"] == {
        "users": [], "anonymous_read": True}


def test_the_controller_trusts_the_environment_ca(tmp_path: Path) -> None:
    env = _env(tmp_path)
    assert env.jenkins_plan(image=False).ca == ""  # read-only callers create no CA
    plan = env.jenkins_plan()
    ca = env.emulator_ca()
    assert ca is not None and plan.ca == ca.fingerprint
    objs = manifests(plan)
    # The ConfigMap comes with the namespace: `wire` publishes it only once Jenkins is ready.
    assert [o["kind"] for o in objs[:2]] == ["Namespace", "ConfigMap"]
    assert objs[1]["metadata"]["name"] == "mockyard-ca"
    assert objs[1]["metadata"]["namespace"] == "mockyard-jenkins"
    assert objs[1]["data"]["ca.pem"] == ca.pem()
    template = next(o for o in objs if o["kind"] == "Deployment")["spec"]["template"]
    pod = template["spec"]
    c = {e["name"]: e["value"] for e in pod["containers"][0]["env"]}
    for name in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "GIT_SSL_CAINFO"):
        assert c[name] == "/etc/mockyard-ca/ca-bundle.pem"
    assert c["NODE_EXTRA_CA_CERTS"] == "/etc/mockyard-ca/ca.pem"
    assert "-Djavax.net.ssl.trustStore=/mockyard/trust/cacerts" in c["JAVA_OPTS"].split()
    assert {"name": "ca", "configMap": {"name": "mockyard-ca"}} in pod["volumes"]
    init = pod["initContainers"][-1]
    assert init["name"] == "trust-store" and "keytool -importcert" in init["command"][-1]
    # Another CA rolls the pod; the project's own value of a variable wins, once.
    from dataclasses import replace

    other = manifests(replace(plan, ca="OTHER", env=(("SSL_CERT_FILE", "/mine.pem"),)))
    t2 = next(o for o in other if o["kind"] == "Deployment")["spec"]["template"]
    assert t2["metadata"]["annotations"] != template["metadata"]["annotations"]
    assert [e["value"] for e in t2["spec"]["containers"][0]["env"]
            if e["name"] == "SSL_CERT_FILE"] == ["/mine.pem"]
    # Without emulators there is no CA: nothing is mounted.
    plain = _env(tmp_path, HUB + "jenkins: {}\n").jenkins_plan()
    assert plain.ca == "" and "mockyard-ca" not in json.dumps(manifests(plain))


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
    [up, plug, dsk] = checks(kubectl, plan)  # type: ignore[arg-type]
    assert (dsk.name, dsk.level) == ("jenkins disk", "warn") and "cannot read" in dsk.detail
    assert up.name == "jenkins" and up.level == "ok"
    assert "labels built-in jenkins-slave" in up.detail and h.missing_labels == ()
    unlabelled = NullRunner({"proxy/computer/(built-in)/api/json": {"assignedLabels": [
                                 {"name": "built-in"}]},
                             "proxy/api/json": {"mode": "NORMAL", "numExecutors": 2},
                             "proxy/pluginManager": {"plugins": []}})
    ku = SimpleNamespace(run=lambda *a, **k: unlabelled.run(["kubectl", *a], check=False,
                                                             timeout=5))
    [bad, _, _] = checks(ku, JenkinsPlan(image="", labels=("jenkins-slave",)))  # type: ignore[arg-type]
    assert bad.level == "fail" and "lacks label(s) jenkins-slave" in bad.detail
    assert plug.level == "fail"
    assert "3 failed: workflow-cps, structs, git needs git-client" in plug.detail
    down = NullRunner({"proxy/api/json": None})
    kd = SimpleNamespace(run=lambda *a, **k: down.run(["kubectl", *a], check=False, timeout=5))
    [only] = checks(kd, plan)  # type: ignore[arg-type]
    assert only.level == "fail" and "not answering" in only.detail


# -- the project's plugins, Jenkins folder, secrets and users ------------------------------------
HUB = "schema: 1\nname: x\nclusters:\n  hub: {roles: [hub]}\n"


def test_project_plugins_and_stale_lock(tmp_path: Path) -> None:
    from mockyard.cluster.components.jenkins import additions, effective_lock
    from mockyard.fetch import jenkins_plugins as jp
    from mockyard.fetch.lock import Lock, LockedFile, packaged_lock

    (tmp_path / "plugins.txt").write_text("# pinned\ngeneric-webhook-trigger:2.3.1\njob-dsl\n")
    env = _env(tmp_path, HUB + "jenkins:\n  plugins: [lockable-resources, "
                              "{name: matrix-auth, version: '3.2.6'}, 'github-branch-source']\n"
                              "  plugins_file: plugins.txt\n")
    add = additions(env)
    assert add == {"generic-webhook-trigger": "2.3.1", "github-branch-source": None,
                   "job-dsl": None, "lockable-resources": None, "matrix-auth": "3.2.6"}
    assert env.topology.jenkins is not None and env.topology.jenkins.plugins_file is not None
    assert env.topology.jenkins.plugins_file.is_absolute()
    # No lock yet: up / fetch / the image build need `lock update -f` first ...
    with pytest.raises(MockyardError, match=r"does not hold this topology.s Jenkins "
                                            r"plugins") as e:
        effective_lock(env)
    assert "lock update -f" in (e.value.hint or "")
    # ... status and names fall back to the default set.
    assert effective_lock(env, strict=False).jenkins == packaged_lock().jenkins
    # A lock resolved for this request is used.
    packaged = packaged_lock()
    request = jp.effective_request(jp.load_declared(), add)
    extra = [LockedFile(name=n, url=f"https://u/{n}.hpi", sha256="1" * 64,
                        purpose="jenkins-plugin", version="1") for n in add
             if n not in jp.closure_versions(packaged)]
    section = packaged.jenkins.model_copy(update={"requested": request,  # type: ignore[union-attr]
                                                  "added": sorted(add)})
    env.lock = Lock(files=[*packaged.files_for("jenkins-plugin"), *extra], jenkins=section)
    got = effective_lock(env)
    assert len(got.files_for("jenkins-plugin")) == len(packaged.files_for("jenkins-plugin")) + 3
    plan = env.jenkins_plan(image=False)
    assert plan.added == tuple(sorted(add)) and "matrix-auth" in plan.plugins
    # Without additions: always the packaged default closure (an old project lock is ignored).
    plain = _env(tmp_path, HUB + "jenkins: {}\n")
    plain.lock = env.lock
    assert effective_lock(plain).files_for("jenkins-plugin") == packaged.files_for(
        "jenkins-plugin")


@pytest.mark.parametrize(("snippet", "message"), [
    ("jenkins: {plugins: ['Bad Name']}", "not a plugin short name"),
    ("jenkins: {plugins_file: nope.txt}", "jenkins.plugins_file: file not found"),
    ("jenkins: {config: nope}", "jenkins.config: directory not found"),
    ("jenkins: {env: {JAVA_OPTS: x}}", "set by Mockyard"),
    ("jenkins: {security: {users: [{name: mockyard}]}}", "Mockyard's own admin user"),
    ("jenkins: {security: {users: [{name: a, permissions: [build]}]}}", "Group/Name"),
])
def test_project_topology_errors(tmp_path: Path, snippet: str, message: str) -> None:
    with pytest.raises(TopologyError, match=message):
        _env(tmp_path, f"{HUB}{snippet}\n")


def _project(tmp_path: Path) -> Environment:
    cfg = tmp_path / "config" / "jenkins"
    (cfg / "casc").mkdir(parents=True)
    (cfg / "jobs").mkdir()
    (cfg / "casc" / "jenkins.yaml").write_text(
        "credentials:\n  system:\n    domainCredentials:\n      - credentials:\n"
        "          - string: {id: tok, secret: '${RELCUT_TOKEN}'}\n"
        "          - gitHubApp: {id: app, appID: '1', privateKey: '${KEY}'}\n")
    (cfg / "jobs" / "relcut.groovy").write_text("pipelineJob('relcut') {}\n")
    (tmp_path / "config" / "ghes.yaml").write_text(
        (REPO / "examples" / "jenkins" / "config" / "ghes.yaml").read_text())
    secrets = tmp_path / "outside-secrets"
    secrets.mkdir()
    (secrets / "RELCUT_TOKEN").write_text("t0k")
    return _env(tmp_path, HUB + "emulators: {config: config}\n"
                "jenkins:\n  secrets: outside-secrets\n"
                "  env: {GHES_API: '${ghes.api_url}'}\n"
                "  security:\n    users:\n      - {name: alice, admin: true}\n"
                "      - {name: bob, password: hunter2}\n")


def test_project_folder_secrets_env_and_users(tmp_path: Path) -> None:
    from mockyard.cluster.components.jenkins import auth, variables

    env = _project(tmp_path)
    spec = env.topology.jenkins
    assert spec is not None and spec.config == (tmp_path / "config" / "jenkins").resolve()
    env.sync_emulator_config()
    assert env.sync_jenkins_config() is True
    share = env.layout.share / "jenkins"
    assert (share / "casc" / "jenkins.yaml").is_file()
    assert (share / "jobs" / "relcut.groovy").is_file()
    assert (share / "secrets" / "RELCUT_TOKEN").read_text() == "t0k"
    assert env.sync_jenkins_config() is False  # unchanged
    plan = env.jenkins_plan(image=False)
    assert plan.config and plan.casc and plan.secrets and plan.seeds == ("relcut.groovy",)
    values = dict(plan.env)
    assert values["GHES_API"] == "http://ghes.acme.test/api/v3"
    assert values["MOCKYARD_GHES_URL"] == "http://ghes.acme.test"
    assert values["MOCKYARD_JENKINS_URL"] == "http://jenkins/"
    assert not any("token" in k.lower() for k in values)
    # Users: generated once per environment, a topology password wins; tokens are in the
    # fixed format Jenkins accepts.
    a = auth(env)
    assert a == auth(env) and set(a["users"]) == {"alice", "bob"}
    assert a["users"]["bob"]["password"] == "hunter2"
    assert all(len(u["token"]) == 34 and u["token"].startswith("11") for u in a["users"].values())
    assert (env.layout.root / "jenkins-auth.json").stat().st_mode & 0o777 == 0o600
    assert plan.security is not None and plan.security["users"][0]["admin"] is True
    assert plan.admin_token == a["admin_token"]
    v = variables(env)
    assert v["jenkins.users.alice.token"] == a["users"]["alice"]["token"]
    assert env.setup_variables(env.hub)["jenkins.url"] == "http://jenkins/"
    assert plan.plugin_hints == (GITHUB_APP_HINT,)
    # Permissions need matrix-auth.
    (tmp_path / "m.yaml").write_text(HUB + "jenkins:\n  security:\n    users:\n"
                                     "      - {name: a, permissions: [Overall/Read]}\n")
    menv = Environment.load(tmp_path / "m.yaml", workspace=tmp_path, runner=NullRunner())
    with pytest.raises(MockyardError, match="need the matrix-auth plugin"):
        menv.jenkins_plan(image=False)


GITHUB_APP_HINT = ("casc/jenkins.yaml uses `gitHubApp` (github-branch-source is not in the "
                   "plugin set: add it to jenkins.plugins)")


def test_plugin_hints_are_for_keys_and_plugins_the_project_lacks(tmp_path: Path) -> None:
    _project(tmp_path)
    jenkins = tmp_path / "config" / "jenkins"
    # A plugin the topology asks for but the lock does not hold yet: `lock update` is the fix.
    env = _env(tmp_path, HUB + "emulators: {config: config}\n"
               "jenkins: {plugins: [github-branch-source]}\n")
    assert env.jenkins_plan(image=False).plugin_hints == ()
    # A key, not the word: a URL is no use of the kubernetes plugin.
    (jenkins / "jobs" / "relcut.groovy").write_text("// https://kubernetes.default\n")
    assert env.jenkins_plan(image=False).plugin_hints == ()
    (jenkins / "jobs" / "relcut.groovy").write_text("genericTrigger {\n}\n")
    assert [h.split(" (")[0] for h in env.jenkins_plan(image=False).plugin_hints] == [
        "jobs/relcut.groovy uses `genericTrigger`"]


def test_a_jenkins_config_error_names_the_missing_plugin(monkeypatch: pytest.MonkeyPatch) -> None:
    from mockyard.cluster.components import jenkins as comp

    error = "io.jenkins.plugins.casc.UnknownAttributesException: credentials: gitHubApp."
    plan = JenkinsPlan(image="", config=True, casc=True, plugin_hints=(GITHUB_APP_HINT,))
    seeds = {"seeds": {"a.groovy": {"ok": False, "error": "No such property"}}}

    class K:
        started = False

        def rollout_status(self, *a: Any, **k: Any) -> None:
            if not self.started:
                raise MockyardError("timed out")

        def run(self, *a: str, **k: Any) -> Any:
            out = json.dumps(seeds) if "cat" in a else error if a[0] in ("logs", "exec") else ""
            return SimpleNamespace(ok=a[0] != "get", stdout=out, stderr="")

    k: Any = K()
    cluster: Any = SimpleNamespace(kubectl=k, key="hub")
    ctx: Any = SimpleNamespace(options={"jenkins": plan})
    # `up`, Jenkins did not start; `status` then; `wire`, the reload failed.
    with pytest.raises(MockyardError, match="did not start") as e:
        comp.JenkinsComponent().wait_ready(cluster, ctx)
    assert GITHUB_APP_HINT in (e.value.hint or "")
    [check] = comp.checks(k, plan)
    assert error in check.detail and GITHUB_APP_HINT in check.detail
    with pytest.raises(MockyardError, match="re-applying the configuration failed") as e:
        comp.reapply(k, plan)
    assert e.value.hint == GITHUB_APP_HINT
    # A failed seed, in `up` and `status`.
    k.started = True
    monkeypatch.setattr(comp, "health", lambda *a: comp.JenkinsHealth(up=True))
    with pytest.raises(MockyardError, match="seed.* failed") as e:
        comp.JenkinsComponent().wait_ready(cluster, ctx)
    assert GITHUB_APP_HINT in (e.value.hint or "")
    config = comp.config_check(k, plan)
    assert config is not None and config.detail.endswith(GITHUB_APP_HINT)
    # Nothing to name: the general hint stays.
    k.started = False
    ctx.options["jenkins"] = JenkinsPlan(image="", config=True, casc=True)
    with pytest.raises(MockyardError) as e:
        comp.JenkinsComponent().wait_ready(cluster, ctx)
    assert "an unknown key usually means its plugin is missing" in (e.value.hint or "")


def test_casc_and_seed_errors_surface() -> None:
    from mockyard.cluster.components.jenkins import casc_error, config_check, startup_error

    log = ("2026-11-20 INFO hudson.WebAppMain$3#run: Jenkins is fully up\n"
           "SEVERE\tjenkins.InitReactorRunner$1#onTaskFailed: Failed ConfigurationAsCode.init\n"
           "io.jenkins.plugins.casc.UnknownAttributesException: credentials: Invalid "
           "configuration elements for type: class com.cloudbees.plugins.credentials."
           "domains.DomainCredentials : gitHubApp.\n"
           "\tat io.jenkins.plugins.casc.BaseConfigurator.configure(...)\n")
    assert casc_error(log) == (
        "io.jenkins.plugins.casc.UnknownAttributesException: credentials: Invalid "
        "configuration elements for type: class com.cloudbees.plugins.credentials.domains."
        "DomainCredentials : gitHubApp.")
    assert casc_error("all fine") is None
    plan = JenkinsPlan(image="", config=True, casc=True)
    runner = NullRunner()
    runner.replies = {"logs deployment/jenkins": log}  # type: ignore[dict-item]

    class K:
        def run(self, *a: str, **k: Any) -> Any:
            line = " ".join(a)
            if a[0] == "logs":
                return SimpleNamespace(ok=True, stdout=log, stderr="")
            if "cat" in a:
                status = {"casc": "/mockyard/jenkins/casc", "security": "unsecured",
                          "warnings": ["w1"],
                          "seeds": {"a.groovy": {"ok": True, "jobs": ["x", "y"]},
                                    "b.groovy": {"ok": False,
                                                 "error": "javaposse.jobdsl.dsl.DslException: "
                                                          "No such property: github"}}}
                return SimpleNamespace(ok=True, stdout=json.dumps(status), stderr="")
            raise AssertionError(line)

    assert startup_error(K(), plan) is not None  # type: ignore[arg-type]
    check = config_check(K(), plan)  # type: ignore[arg-type]
    assert check is not None and check.level == "fail"
    assert "1/2 Job DSL seed(s) ok (2 job(s))" in check.detail and "warning: w1" in check.detail
    assert "jobs/b.groovy: javaposse.jobdsl.dsl.DslException" in check.detail


def test_health_falls_back_to_the_admin_user_when_secured() -> None:
    calls: list[tuple[str, ...]] = []

    class K:
        def run(self, *a: str, **k: Any) -> Any:
            calls.append(a)
            if a[0] == "get":
                return SimpleNamespace(ok=False, stdout="", stderr="Error from server "
                                       "(Forbidden): the server rejected our request")
            path = a[-1]
            if path.startswith("/api/json"):
                return SimpleNamespace(ok=True, stdout='{"numExecutors": 3}', stderr="")
            return SimpleNamespace(ok=True, stdout='{"plugins": []}', stderr="")

    h = health(K(), JenkinsPlan(image=""))  # type: ignore[arg-type]
    assert h.up and h.executors == 3
    execs = [c for c in calls if c[0] == "exec"]
    assert execs and execs[0][-2:] == ("GET", "/api/json?tree=mode%2CnumExecutors")
    assert "admin-token" in execs[0][-4]  # the token is read inside the pod, never on argv


def test_doctor_budget_counts_jenkins_and_reports_the_plugin_set(tmp_path: Path) -> None:
    from mockyard.cluster.doctor import check_jenkins_plugins, memory_budget_mib
    from mockyard.cluster.topology import load_topology

    assert memory_budget_mib(1, ["emulators", "jenkins"]) == 717 + 700 + 2048
    path = tmp_path / "mockyard.yaml"
    path.write_text(HUB + "jenkins: {}\n")
    ok = check_jenkins_plugins(load_topology(path))
    assert ok is not None and ok.level == "ok" and "default set" in ok.detail
    path.write_text(HUB + "jenkins: {plugins: [lockable-resources, gwt]}\n")
    stale = check_jenkins_plugins(load_topology(path))
    assert stale is not None and stale.level == "fail"
    assert "lock update -f" in stale.detail and "gwt, lockable-resources" in stale.detail


def test_example_project_topology_and_its_lock(tmp_path: Path) -> None:
    from mockyard.cluster.components.jenkins import additions, effective_lock

    env = Environment.load(REPO / "examples" / "jenkins" / "project" / "mockyard.yaml",
                           workspace=tmp_path, runner=NullRunner())
    assert additions(env) == {"generic-webhook-trigger": None, "matrix-auth": None}
    lock = effective_lock(env)  # the committed lock holds exactly this request
    assert lock.jenkins is not None
    assert lock.jenkins.added == ["generic-webhook-trigger", "matrix-auth"]
    env.sync_emulator_config()
    plan = env.jenkins_plan(image=False)
    assert plan.casc and plan.secrets and plan.seeds == ("project.groovy",)
    assert [u["name"] for u in (plan.security or {})["users"]] == ["alice", "release-bot"]


def test_seeds_and_reapply_run_as_the_system() -> None:
    from mockyard.jenkins import scripts

    # A reset through the script console may run as a caller that the CasC just applied
    # locked out (anonymous under a new matrix): seeds and CasC run as the system.
    assert "ACL.as2(hudson.security.ACL.SYSTEM2)" in init_script(JenkinsPlan(image=""))
    assert "ACL.as2(hudson.security.ACL.SYSTEM2)" in scripts.reapply()


# -- disk space: Jenkins' own node monitors -------------------------------------------------------
def _computer(name: str, free: int, *, offline: bool = False, tmp: int | None = None,
              threshold: int = 1024**3) -> dict[str, Any]:
    space = {"_class": "hudson.node_monitors.DiskSpaceMonitorDescriptor$DiskSpace",
             "threshold": threshold, "warningThreshold": 2 * threshold,
             "totalSize": 100 * 1024**3}
    return {
        "displayName": name, "offline": offline, "temporarilyOffline": offline,
        "offlineCause": {"_class": space["_class"]} if offline else None,
        "offlineCauseReason": "Disk space is below threshold of 1.00 GiB. Only 800.00 MiB out "
                              "of 100.00 GiB left on /var/jenkins_home." if offline else "",
        "monitorData": {
            "hudson.node_monitors.SwapSpaceMonitor": None,
            "hudson.node_monitors.DiskSpaceMonitor": {**space, "path": "/var/jenkins_home",
                                                      "size": free},
            "hudson.node_monitors.TemporarySpaceMonitor": {
                **space, "path": "/tmp", "size": free if tmp is None else tmp}}}


def _disk(computers: Any) -> Any:
    from mockyard.cluster.components.jenkins import disk_check

    runner = NullRunner({"proxy/computer/api/json": computers})
    kubectl = SimpleNamespace(run=lambda *a, **k: runner.run(["kubectl", *a], check=False,
                                                              timeout=5))
    return disk_check(kubectl, JenkinsPlan(image=""))  # type: ignore[arg-type]


def test_jenkins_disk_check() -> None:
    gib = 1024**3
    ok = _disk({"computer": [_computer("Built-In Node", 30 * gib), _computer("linux-1", 9 * gib)]})
    assert ok.level == "ok" and ok.detail.startswith(
        "built-in: 30.0 GiB free on /var/jenkins_home (Jenkins takes a node offline at 1.0 GiB); "
        "linux-1: 9.0 GiB free")
    low = _disk({"computer": [_computer("Built-In Node", 30 * gib, tmp=int(1.5 * gib)),
                              _computer("linux-1", 9 * gib)]})  # the lower of home and temp
    assert low.level == "warn" and "built-in: 1.5 GiB free on /tmp" in low.detail
    assert "linux-1" not in low.detail
    off = _disk({"computer": [_computer("Built-In Node", 800 * 1024**2, offline=True)]})
    assert off.level == "fail" and off.detail.startswith(
        "offline for lack of disk space: built-in: 800 MiB free on /var/jenkins_home")
    assert "wait in the queue" in off.detail and "back online by itself" in off.detail
    own = _disk({"computer": [_computer("Built-In Node", 3 * gib, threshold=2 * gib)]})
    assert own.level == "warn" and "offline at 2.0 GiB" in own.detail  # the project's threshold
    fresh = _disk({"computer": [{"displayName": "Built-In Node", "offline": False,
                                 "monitorData": {}}]})
    assert fresh.level == "ok" and "no reading yet" in fresh.detail
    other = _disk({"computer": [{"displayName": "linux-1", "offline": True, "offlineCause": {
        "_class": "hudson.slaves.OfflineCause$ChannelTermination"}}]})
    assert other.level == "ok"  # offline, but not for disk space: the agents check's business
    unreachable = _disk(None)
    assert unreachable.level == "warn" and unreachable.ok and "cannot read" in unreachable.detail


def test_stuck_build_names_the_full_disk() -> None:
    from mockyard.testing.jenkins import _stuck_hint

    why = "All nodes of label \u2018linux\u2019 are offline"
    full = SimpleNamespace(get_json=lambda *a, **k: {"computer": [
        _computer("linux-1", 800 * 1024**2, offline=True)]})
    hint = _stuck_hint(why, full)
    assert hint is not None and "every node that has it is offline: Jenkins took them offline " \
        "for lack of disk space (linux-1: 800 MiB free on /var/jenkins_home" in hint
    held = SimpleNamespace(get_json=lambda *a, **k: {"computer": [
        {"displayName": "linux-1", "offline": True}]})
    assert "killed with hold=True" in (_stuck_hint(why, held) or "")  # the usual reading

    def down(*a: Any, **k: Any) -> Any:
        raise RuntimeError("no answer")

    assert "killed with hold=True" in (_stuck_hint(why, SimpleNamespace(get_json=down)) or "")
    assert "killed with hold=True" in (_stuck_hint(why) or "")


def test_jenkins_that_does_not_start_names_a_low_disk() -> None:
    from mockyard.cluster.components.jenkins import low_disk_note

    def note(free_kb: int | None) -> str:
        out = None if free_kb is None else (
            "Filesystem 1024-blocks Used Available Capacity Mounted on\n"
            f"overlay 104857600 1 {free_kb} 99% /var/jenkins_home\n")
        res = SimpleNamespace(ok=out is not None, stdout=out or "")
        return low_disk_note(SimpleNamespace(run=lambda *a, **k: res),  # type: ignore[arg-type]
                             JenkinsPlan(image=""))

    assert "its disk is low: 300 MiB free" in note(300 * 1024) and "1 GiB" in note(300 * 1024)
    assert note(30 * 1024**2) == "" and note(None) == ""
