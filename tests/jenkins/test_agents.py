"""Jenkins agents as pods (`jenkins.agents`; mockyard.jenkins.agents): topology, manifests,
the launcher, the host-side sync/wait/status, and the facade's levers."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fakejenkins import BASE, FakeJenkins
from test_component import NullRunner, _env

from mockyard.cluster.components import jenkins as comp
from mockyard.cluster.kubectl import Kubectl
from mockyard.core.errors import MockyardError, TopologyError
from mockyard.core.runner import CommandRunner
from mockyard.jenkins import agents as ag
from mockyard.jenkins import scripts
from mockyard.jenkins.client import JenkinsClient
from mockyard.jenkins.diagnose import label_hint, waiting_for_offline
from mockyard.jenkins.manifests import JenkinsPlan, init_script, manifests
from mockyard.testing import jenkins as tj

HEAD = "schema: 1\nname: x\nclusters:\n  hub: {roles: [hub]}\n"
IMAGES = "images:\n  - {ref: localhost/acme/ci:dev, local: true}\n  - python:3.12-slim\n"
AGENTS = (HEAD + IMAGES + "jenkins:\n  agents:\n"
          "    - {name: linux, labels: [linux, docker], image: localhost/acme/ci:dev, "
          "replicas: 2, env: {TOOL: x}}\n"
          "    - {name: fallback, labels: [pipelib-fallback], image: python:3.12-slim, "
          "mode: exclusive, executors: 1, resources: {limits: {memory: 512Mi}}}\n")


def test_topology_agents_nodes_and_built_in_default(tmp_path: Path) -> None:
    env = _env(tmp_path, AGENTS)
    spec = env.topology.jenkins
    assert spec is not None and spec.executors == 0  # production shape with agents
    plan = env.jenkins_plan(image=False)
    assert plan.executors == 0
    linux, fallback = plan.agents
    assert linux.nodes == ("linux-1", "linux-2") and fallback.nodes == ("fallback",)
    assert linux.labels == ("linux", "docker") and fallback.mode == "exclusive"
    assert ("TOOL", "x") in linux.env and fallback.resources == {"limits": {"memory": "512Mi"}}
    assert fallback.node_names(3) == ["fallback", "fallback-2", "fallback-3"]
    assert linux.node_names(1) == ["linux-1"] and linux.scaled(0).nodes == ()
    # Mockyard's settings script creates the nodes (after CasC).
    settings = init_script(plan)
    assert "status.agents = mockyardAgents(S.agents, true)" in settings
    assert settings.index("mockyardAgents(S.agents") < settings.index("// 2. Security")
    assert json.dumps(ag.node_specs(plan.agents)) not in settings  # base64, not inlined
    explicit = _env(tmp_path, AGENTS.replace("jenkins:\n", "jenkins:\n  executors: 1\n"))
    assert explicit.jenkins_plan(image=False).executors == 1
    plain = _env(tmp_path, HEAD + "jenkins: {}\n")
    assert plain.jenkins_plan(image=False).executors == 2 and plain.jenkins_plan(
        image=False).agents == ()


@pytest.mark.parametrize(("snippet", "message"), [
    ("jenkins:\n  agents: [{name: a, image: localhost/nope:dev}]\n",
     r"jenkins.agents\[0\].image: localhost/nope:dev is not declared under images"),
    ("jenkins:\n  agents: [{name: a, image: localhost/acme/ci:dev}, "
     "{name: a, image: localhost/acme/ci:dev}]\n", "node name 'a' is also 'a''s"),
    ("jenkins:\n  agents: [{name: a, image: localhost/acme/ci:dev, replicas: 2}, "
     "{name: a-1, image: localhost/acme/ci:dev}]\n", "node name 'a-1'"),
    ("jenkins:\n  agents: [{name: built-in, image: localhost/acme/ci:dev}]\n", "built-in"),
    ("jenkins:\n  agents: [{name: a, image: localhost/acme/ci:dev, env: {MOCKYARD_X: y}}]\n",
     "set by Mockyard"),
    ("jenkins:\n  agents: [{name: a, image: localhost/acme/ci:dev, labels: ['a b']}]\n",
     "letters, digits"),
])
def test_agent_topology_errors(tmp_path: Path, snippet: str, message: str) -> None:
    with pytest.raises(TopologyError, match=message):
        _env(tmp_path, HEAD + IMAGES + snippet)


def test_an_image_declared_for_targets_only_is_refused(tmp_path: Path) -> None:
    text = ("schema: 1\nname: x\nclusters:\n  hub: {roles: [hub]}\n  t: {roles: [target]}\n"
            "images:\n  - {ref: python:3.12-slim, roles: [target]}\n"
            "jenkins:\n  agents: [{name: a, image: python:3.12-slim}]\n")
    with pytest.raises(TopologyError, match="not declared under images: for the hub"):
        _env(tmp_path, text)


def plan_with_agents() -> JenkinsPlan:
    return JenkinsPlan(image="localhost/mockyard/jenkins:2.479.1-abc", agents=(
        ag.AgentPlan("linux", "localhost/acme/ci:dev", ("linux-1", "linux-2"), ("linux",),
                     env=(("TOOL", "x"),), replicas=2),
        ag.AgentPlan("fallback", "python:3.12-slim", ("fallback",), ("pipelib-fallback",),
                     executors=1, mode="exclusive",
                     resources={"limits": {"memory": "512Mi"}})))


def test_agent_manifests() -> None:
    plan = plan_with_agents()
    secrets = {"linux-1": "s1", "linux-2": "s2", "fallback": "s3"}
    docs = ag.manifests(plan.agents, secrets, namespace=plan.namespace,
                        jenkins_image=plan.image, url=comp.agent_url(plan))
    secret, *deps = docs
    assert secret["kind"] == "Secret" and secret["stringData"] == secrets
    assert [d["metadata"]["name"] for d in deps] == [
        "jenkins-agent-linux-1", "jenkins-agent-linux-2", "jenkins-agent-fallback"]
    pod = deps[0]["spec"]["template"]["spec"]
    init, = pod["initContainers"]
    assert init["image"] == plan.image  # Java and agent.jar come from the Jenkins image
    assert "/opt/java/openjdk" in init["command"][2] and "remoting-" in init["command"][2]
    agent, = pod["containers"]
    assert agent["image"] == "localhost/acme/ci:dev"
    assert agent["command"] == ["sh", "/mockyard-agent/launch.sh"]
    assert agent["workingDir"] == "/home/jenkins/agent"
    env = {e["name"]: e["value"] for e in agent["env"]}
    assert env["MOCKYARD_AGENT_NODE"] == "linux-1" and env["TOOL"] == "x"
    assert env["MOCKYARD_AGENT_URL"] == "http://jenkins.mockyard-jenkins.svc.cluster.local:8080/"
    assert pod["automountServiceAccountToken"] is False and "securityContext" not in agent
    vol = next(v for v in pod["volumes"] if v["name"] == "secret")["secret"]
    assert vol["items"] == [{"key": "linux-1", "path": "secret"}]
    assert agent["resources"] == {"requests": {"cpu": "50m", "memory": "256Mi"},
                                  "limits": {"memory": "1Gi"}}
    assert deps[2]["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"] == \
        {"memory": "512Mi"}
    # The agent pods never match the Jenkins Service's selector.
    service = next(m for m in manifests(plan) if m["kind"] == "Service")
    assert not set(service["spec"]["selector"].items()) <= set(
        deps[0]["spec"]["template"]["metadata"]["labels"].items())
    # A new controller key (another secret) rolls that agent's pod.
    other = ag.manifests(plan.agents, {**secrets, "linux-1": "new"}, namespace=plan.namespace,
                         jenkins_image=plan.image, url=comp.agent_url(plan))
    ann = [d["spec"]["template"]["metadata"]["annotations"] for d in other[1:]]
    assert ann[0] != deps[0]["spec"]["template"]["metadata"]["annotations"]
    assert ann[1] == deps[1]["spec"]["template"]["metadata"]["annotations"]


def test_agent_pods_mount_the_environment_ca() -> None:
    plan = plan_with_agents()

    def pods(ca: str) -> list[dict[str, Any]]:
        return [d["spec"]["template"] for d in ag.manifests(
            plan.agents, {}, namespace=plan.namespace, jenkins_image=plan.image, url="u",
            ca=ca)[1:]]

    for t in pods("AB"):
        assert {"name": "ca", "configMap": {"name": "mockyard-ca"}} in t["spec"]["volumes"]
        for c in (*t["spec"]["initContainers"], *t["spec"]["containers"]):
            assert {"name": "ca", "mountPath": "/etc/mockyard-ca", "readOnly": True} in \
                c["volumeMounts"]
    assert pods("AB")[0]["metadata"]["annotations"] != pods("CD")[0]["metadata"]["annotations"]
    assert "mockyard-ca" not in json.dumps([t["spec"]["volumes"] for t in pods("")])
    runner = KubeRunner({"get deployments": {"items": []}}, script={"secrets": {}})
    comp.sync_agents(kube(runner), JenkinsPlan(image="x", ca="AB", agents=plan.agents))
    assert any("configMap" in (i or "") for i in runner.inputs)


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs sh")
@pytest.mark.parametrize("with_ca", [True, False])
def test_launcher_adds_the_ca_to_what_the_image_trusts(tmp_path: Path, with_ca: bool) -> None:
    rt, ca = tmp_path / "rt", tmp_path / "ca"
    (rt / "java" / "bin").mkdir(parents=True)
    ca.mkdir()
    if with_ca:
        (ca / "ca.pem").write_text("ENV-CA\n")
        (ca / "ca-bundle.pem").write_text("ROOTS\nENV-CA\n")
    (tmp_path / "image.pem").write_text("IMAGE-CORP-CA")  # no newline at the end
    fake = rt / "java" / "bin" / "java"  # records what the agent is started with, then ends it
    fake.write_text(f"""#!/bin/sh
[ "$1" = -version ] && exit 0
echo "$@" > {tmp_path}/args; env > {tmp_path}/env; kill $PPID
""")
    fake.chmod(0o755)
    script = ag.launcher_script().replace(ag.RUNTIME_DIR, str(rt)).replace(ag.CA_DIR, str(ca))
    subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=30,
                   env={"PATH": "/usr/bin:/bin", "MOCKYARD_AGENT_NODE": "n",
                        "SSL_CERT_FILE": str(tmp_path / "image.pem")})
    env = dict(ln.split("=", 1) for ln in (tmp_path / "env").read_text().splitlines()
               if "=" in ln)
    args = (tmp_path / "args").read_text()
    if not with_ca:
        assert env["SSL_CERT_FILE"] == str(tmp_path / "image.pem")
        assert "CURL_CA_BUNDLE" not in env and "trustStore" not in args
        return
    for name in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "GIT_SSL_CAINFO"):
        assert env[name] == str(rt / "ca-bundle.pem")
    bundle = (rt / "ca-bundle.pem").read_text().splitlines()
    assert {"ROOTS", "ENV-CA", "IMAGE-CORP-CA"} <= set(bundle)
    assert (rt / "ca-extra.pem").read_text().split() == ["ENV-CA"]
    assert env["NODE_EXTRA_CA_CERTS"] == str(rt / "ca-extra.pem")
    assert f"-Djavax.net.ssl.trustStore={rt}/java/lib/security/cacerts" in args


def test_node_script_and_lever_scripts() -> None:
    plan = plan_with_agents()
    sync = ag.sync_script(ag.node_specs(plan.agents))
    assert scripts.op_of(sync) == "agents-sync"
    args = scripts.args_of(sync)
    assert [s["node"] for s in args["specs"]] == ["linux-1", "linux-2", "fallback"]
    assert args["specs"][2] == {"node": "fallback", "agent": "fallback",
                                "labels": "pipelib-fallback", "executors": 1,
                                "mode": "exclusive"}
    assert "launcher.webSocket = true" in sync and "jnlpMac" in sync
    assert "Mockyard agent" in ag.NODES_GROOVY and "{" in ag.NODES_GROOVY
    assert scripts.args_of(ag.offline_script(["a"], True, "why")) == {
        "nodes": ["a"], "offline": True, "reason": "why"}
    assert scripts.op_of(ag.disconnect_script(["a"])) == "agent-disconnect"


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs sh")
def test_launcher_without_a_usable_java(tmp_path: Path) -> None:
    """The injected Java does not run (as on Alpine) and the image has none: the launcher
    says so and exits 1, recording the tools it found."""
    # Only what the launcher runs: the host's /usr/bin may have a Java 17+ (GitHub's runners).
    path = tmp_path / "bin"
    path.mkdir()
    for tool in ("sh", "grep", "head", "id", "sleep"):
        host = shutil.which(tool)
        assert host is not None, tool
        (path / tool).symlink_to(host)
    (path / "git").symlink_to(path / "sh")  # one of ag.TOOLS, only looked up
    rt = tmp_path / "rt"
    (rt / "java" / "bin").mkdir(parents=True)
    fake = rt / "java" / "bin" / "java"
    fake.write_text("#!/bin/sh\necho 'Error relocating: symbol not found' >&2\nexit 127\n")
    fake.chmod(0o755)
    script = ag.launcher_script().replace(ag.RUNTIME_DIR, str(rt))
    res = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=30,
                         env={"PATH": str(path), "MOCKYARD_AGENT_NODE": "musl"})
    assert res.returncode == 1, res
    assert "musl cannot start" in res.stderr and "apk add openjdk17-jre-headless" in res.stderr
    assert "(Error relocating: symbol not found)" in res.stderr
    tools = ag.parse_tools((rt / "tools").read_text())
    assert tools["java"] == "none" and tools["found"] == "git"
    assert tools["missing"].split() == [t for t in ag.TOOLS if t != "git"]
    assert subprocess.run(["sh", "-n", "-c", ag.runtime_script()]).returncode == 0


class KubeRunner(CommandRunner):
    """kubectl replies by substring; `exec ... sh -c` (the Jenkins script) answers `script`."""

    def __init__(self, replies: dict[str, Any], script: Any = None) -> None:
        super().__init__()
        self.replies, self.script = replies, script
        self.calls: list[tuple[str, ...]] = []
        self.inputs: list[str | None] = []

    def _spawn(self, argv: tuple[str, ...], input: str | None, env: Any, timeout: float,
               cwd: Any) -> tuple[int, str, str]:
        self.calls.append(argv)
        self.inputs.append(input)
        line = " ".join(argv)
        if "exec -i" in line and self.script is not None:
            return 0, f"x\n{scripts.RESULT_MARKER}{json.dumps(self.script)}\n", ""
        for key, value in self.replies.items():
            if key in line:
                return (0, value if isinstance(value, str) else json.dumps(value), "")
        return 0, "", ""


def kube(runner: CommandRunner) -> Kubectl:
    return Kubectl(runner, Path("/k"))


def test_sync_applies_secrets_and_prunes_stale_deployments() -> None:
    plan = plan_with_agents()
    runner = KubeRunner(
        {"get deployments": {"items": [{"metadata": {"name": "jenkins-agent-linux-1"}},
                                       {"metadata": {"name": "jenkins-agent-old"}}]}},
        script={"created": ["linux-1"], "updated": [], "removed": [], "replaced": [],
                "project": ["relcut-agent-1"],
                "secrets": {"linux-1": "a", "linux-2": "b", "fallback": "c"}})
    result = comp.sync_agents(kube(runner), plan)
    assert result["created"] == ["linux-1"] and "secrets" not in result
    applied = json.loads(next(i for c, i in zip(runner.calls, runner.inputs, strict=True)
                              if "apply" in c and i))
    assert applied["items"][0]["stringData"] == {"linux-1": "a", "linux-2": "b", "fallback": "c"}
    deletes = [c for c in runner.calls if "delete" in c]
    assert deletes and "jenkins-agent-old" in deletes[0]
    assert not any("jenkins-agent-linux-1" in c for c in deletes)
    # Without agents: whatever an earlier topology deployed is deleted by label.
    empty = KubeRunner({})
    assert comp.sync_agents(kube(empty), JenkinsPlan(image="x")) == {}
    assert "app.kubernetes.io/name=jenkins-agent" in " ".join(empty.calls[0])


def _pod(node: str, waiting: str | None = None, init_exit: int | None = None) -> dict[str, Any]:
    st: dict[str, Any] = {"containerStatuses": [
        {"name": "agent", "state": {"waiting": {"reason": waiting, "message": "not found"}}
         if waiting else {"running": {}}}]}
    if init_exit is not None:
        st["initContainerStatuses"] = [{"name": "runtime",
                                        "state": {"terminated": {"exitCode": init_exit}}}]
    return {"metadata": {"name": f"jenkins-agent-{node}-abc", "creationTimestamp": "t",
                         "labels": {ag.NODE_LABEL: node}}, "status": st}


def test_wait_fails_fast_naming_the_agent_and_its_log() -> None:
    plan = plan_with_agents()
    computers = {"computer": [{"displayName": "linux-1", "description": "Mockyard agent: linux"}]}
    runner = KubeRunner({"/computer/api/json": computers,
                         "get pods": {"items": [_pod("linux-2", "ImagePullBackOff")]},
                         "logs": "mockyard-agent: something\n"})
    with pytest.raises(MockyardError, match="(?s)Jenkins agent linux \\(node linux-2, image "
                                            "localhost/acme/ci:dev\\) did not connect: "
                                            "ImagePullBackOff.*something") as e:
        comp.wait_agents(kube(runner), plan, ["linux-2"])
    assert "declare localhost/acme/ci:dev under images:" in (e.value.hint or "")
    assert comp.pod_problem(_pod("x", init_exit=1)) == ("runtime", "init container exited 1")
    assert comp.pod_problem(_pod("x")) is None
    online = KubeRunner({"/computer/api/json": {"computer": [
        {"displayName": n, "offline": False} for n in ("linux-1", "linux-2", "fallback")]}})
    assert set(comp.wait_agents(kube(online), plan)) == {"linux-1", "linux-2", "fallback"}


def test_wait_names_an_agent_jenkins_took_offline_for_disk(
        monkeypatch: pytest.MonkeyPatch) -> None:
    full = {"computer": [{"displayName": "linux-2", "offline": True,
                          "offlineCauseReason": "Disk space is below threshold of 1.00 GiB."}]}
    runner = KubeRunner({"/computer/api/json": full, "get pods": {"items": [_pod("linux-2")]}})
    with pytest.raises(MockyardError, match="(?s)did not connect in 0s: offline: Disk space is "
                                            "below threshold.*check `disk`"):
        comp.wait_agents(kube(runner), plan_with_agents(), ["linux-2"], timeout=0)


def test_agents_status_check() -> None:
    plan = plan_with_agents()
    mark = "Mockyard agent: x"
    runner = KubeRunner({
        "/computer/api/json": {"computer": [
            {"displayName": "Built-In Node", "offline": False},
            {"displayName": "linux-1", "description": mark, "offline": False},
            {"displayName": "linux-2", "description": mark, "offline": True,
             "temporarilyOffline": True, "offlineCauseReason": "maintenance"},
            {"displayName": "fallback", "description": mark, "offline": False},
            {"displayName": "relcut-agent-1", "description": "", "offline": True}]},
        "cat /mockyard-agent/tools": "java=injected\nuser=1001\nfound= python3 make\n"
                                     "missing= git mvn\n"})
    check = comp.agents_check(kube(runner), plan)
    assert check is not None and check.level == "warn"
    assert "linux-1 online, labels linux, 2 executor(s), normal, localhost/acme/ci:dev, java " \
        "injected, tools python3 make; no git: checkout scm fails" in check.detail
    assert "linux-2 marked offline (maintenance)" in check.detail
    assert "fallback online, labels pipelib-fallback, 1 executor(s), exclusive" in check.detail
    assert "without a pod: relcut-agent-1 (offline)" in check.detail
    gone = KubeRunner({"/computer/api/json": {"computer": []}})
    assert comp.agents_check(kube(gone), plan).level == "fail"  # type: ignore[union-attr]
    assert comp.agents_check(kube(gone), JenkinsPlan(image="x")) is None


def test_offline_hints() -> None:
    assert waiting_for_offline("All nodes of label ‘linux’ are offline") == "linux"
    assert waiting_for_offline("‘linux’ is offline") == "linux"
    assert waiting_for_offline("linux seems to be removed or offline") is None
    assert "every node that has it is offline" in label_hint("x", offline=True)
    assert "declare an agent" in label_hint("x")


@pytest.fixture
def control() -> tuple[tj.Jenkins, FakeJenkins, KubeRunner]:
    fake = FakeJenkins()
    fake.queue_polls = 0
    plan = plan_with_agents()
    for a in plan.agents:
        for n in a.nodes:
            fake.nodes[n] = {"online": True, "temporarilyOffline": False,
                             "labels": list(a.labels), "description": "Mockyard agent: x"}
    client = JenkinsClient(BASE, transport=fake.transport())
    runner = KubeRunner({"/computer/api/json": {"computer": [
        {"displayName": n, "offline": False} for n in [*fake.nodes, "linux-3"]]},
        "get deployments": {"items": []}, "get pods": {"items": []}}, script={"secrets": {}})
    agents = tj.AgentControl(client, plan, kube(runner))
    return tj.Jenkins(client, agents=agents), fake, runner


def test_facade_levers(control: tuple[tj.Jenkins, FakeJenkins, KubeRunner]) -> None:
    jk, fake, runner = control
    assert [a.name for a in jk.agents()] == ["linux", "fallback"]
    linux = jk.agent("linux")
    assert linux.nodes == ["linux-1", "linux-2"] and linux.labels == ("linux",)
    assert jk.agent("linux-2").nodes == ["linux-2"]
    with pytest.raises(KeyError, match="topology jenkins.agents: linux, fallback"):
        jk.agent("nope")
    with linux.offline("maintenance", node="linux-2") as change:
        assert fake.nodes["linux-2"]["temporarilyOffline"] and \
            not fake.nodes["linux-1"]["temporarilyOffline"]
        assert not jk.agent("linux-2").is_online and jk.agent("linux-1").is_online
    assert change.restored and not fake.nodes["linux-2"]["temporarilyOffline"]
    jk.agent("fallback").disconnect()
    assert fake.nodes["fallback"]["disconnects"] == 1
    runner.calls.clear()
    with linux.kill(node="linux-1", hold=True):
        line = [" ".join(c) for c in runner.calls]
        assert any("scale deployment/jenkins-agent-linux-1 --replicas=0" in x for x in line)
        assert any("delete pod -l mockyard.io/jenkins-node=linux-1" in x and
                   "--grace-period=1" in x for x in line)
    assert any("--replicas=1" in " ".join(c) for c in runner.calls)  # restored
    with pytest.raises(KeyError, match="no node 'linux-9'"):
        linux.kill(node="linux-9")
    with linux.scale(3):
        assert linux.nodes == ["linux-1", "linux-2", "linux-3"]
        specs = scripts.args_of(runner.inputs[[i for i, c in enumerate(runner.calls)
                                               if "exec" in c][-1]] or "")["specs"]
        assert [s["node"] for s in specs] == ["linux-1", "linux-2", "linux-3", "fallback"]
    assert linux.nodes == ["linux-1", "linux-2"]


def test_reset_and_session_end_restore(control: tuple[tj.Jenkins, FakeJenkins, KubeRunner]
                                       ) -> None:
    jk, fake, runner = control
    assert jk._agents is not None
    session = SimpleNamespace(endpoints=SimpleNamespace(components={"jenkins": BASE}))
    setattr(session, tj._CLIENT_ATTR, jk.client)
    setattr(session, tj._AGENTS_ATTR, jk._agents)
    jk.agent("linux").scale(0)
    jk.agent("fallback").offline()
    runner.calls.clear()
    result = tj.reset(SimpleNamespace(session=session, jenkins=jk))  # type: ignore[arg-type]
    assert result is not None and result["agents_restored"]
    assert any("exec" in c for c in runner.calls) and jk.agent("linux").nodes == [
        "linux-1", "linux-2"]
    runner.calls.clear()
    assert tj.reset(SimpleNamespace(session=session, jenkins=jk)) is not None  # type: ignore
    assert not any("exec" in c for c in runner.calls)  # nothing changed: nothing to restore
    jk.agent("linux").kill()
    tj.close_session(session)  # type: ignore[arg-type]
    assert getattr(session, tj._AGENTS_ATTR) is None


def test_doctor_budgets_every_agent_pod(tmp_path: Path, monkeypatch: pytest.MonkeyPatch
                                        ) -> None:
    from mockyard.cluster import doctor

    seen: list[list[str]] = []
    monkeypatch.setattr(doctor, "check_runtime", lambda engine: doctor.Check("runtime", "ok"))
    monkeypatch.setattr(doctor, "check_memory", lambda e, n, r, components: seen.append(
        list(components)) or doctor.Check("memory", "ok"))
    env = _env(tmp_path, AGENTS)
    try:
        doctor.run_doctor(env.topology, workspace=tmp_path, runner=NullRunner(), network=False)
    except Exception:  # only the memory budget matters here
        pass
    assert seen and seen[0].count("jenkins-agent") == 3  # linux x2, fallback
    assert doctor.memory_budget_mib(1, seen[0]) == \
        717 + 2048 + 3 * doctor.COMPONENT_MIB["jenkins-agent"]


def test_project_casc_lists_mockyards_nodes_too() -> None:
    """With a project CasC, Mockyard's nodes are a second CasC file: JCasC concatenates the
    `nodes:` lists, so a project's `nodes:` no longer deletes Mockyard's at every reset."""
    from dataclasses import replace

    import yaml

    from mockyard.jenkins.manifests import AGENTS_CASC, agents_casc, container_env

    plan = replace(plan_with_agents(), casc=True)
    env = {e["name"]: e["value"] for e in container_env(plan)}
    assert env["CASC_JENKINS_CONFIG"] == \
        "/mockyard/jenkins/casc,/var/jenkins_home/init.groovy.d/mockyard-agents.yaml"
    nodes = yaml.safe_load(agents_casc(plan))["jenkins"]["nodes"]
    assert nodes[2] == {"permanent": {
        "name": "fallback", "nodeDescription": "Mockyard agent: fallback (pod "
        "jenkins-agent-fallback)", "labelString": "pipelib-fallback", "numExecutors": 1,
        "mode": "EXCLUSIVE", "remoteFS": "/home/jenkins/agent",
        "launcher": {"inbound": {"webSocket": True}}, "retentionStrategy": "always"}}
    cm = next(m for m in manifests(plan) if m["kind"] == "ConfigMap")
    assert set(cm["data"]) == {"mockyard.groovy", AGENTS_CASC}
    # The description is the one the settings script writes (it then leaves the node alone).
    assert '"${mark}: ${s.agent} (pod jenkins-agent-${name})"' in ag.NODES_GROOVY
    plain = replace(plan, casc=False)
    assert "CASC_JENKINS_CONFIG" not in {e["name"] for e in container_env(plain)}
    assert set(next(m for m in manifests(plain) if m["kind"] == "ConfigMap")["data"]) == {
        "mockyard.groovy"}
