"""Jenkins agents as pods (`jenkins.agents`; docs/jenkins.md, "Agents"), environment
`agents-live` (override: MOCKYARD_AGENTS_ENV): one hub with the emulators and Jenkins with
security on, the built-in node at 0 executors, and three agents:

* `linux`: a toolchain image built here with `podman build` (python3 and make, no git, user
  1001 without a passwd entry), declared as a local image;
* `fallback`: the pinned `python:3.12-slim-bookworm`, labels `jenkins-slave` and
  `pipelib-fallback`, mode exclusive (the owner's library falls back to `node('jenkins-slave')`);
* `musl`: the pinned `python:3.12-alpine` with zero replicas (scaled up by one test: the
  injected glibc Java cannot run there).

The project's Configuration as Code declares the `nodes:` of pipelib's and relcut's real CasC
files (read from ../toy-services when present; an equivalent copy otherwise): an inbound
permanent node and an ssh one (`ssh-slaves` is added as a project plugin, so the lock is
resolved by the fixture). The measured behaviours are printed at the end and recorded in
docs/jenkins.md.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from live_support import REPO, leftovers

from mockyard.cli.app import main as cli
from mockyard.cluster import Environment
from mockyard.core.errors import MockyardError
from mockyard.jenkins import inline_pipeline_xml
from mockyard.testing import ClusterBackend, Yard, YardSession
from mockyard.testing.jenkins import JenkinsBuildStuck

pytestmark = [pytest.mark.live, pytest.mark.timeout(3000)]

ENV = os.environ.get("MOCKYARD_AGENTS_ENV", "agents-live")
LABEL = "mockyard-live=jenkins-agents"
TOOLCHAIN = "localhost/mockyard-live-agent:dev"
SLIM = "docker.io/library/python:3.12-slim-bookworm"
ALPINE = "docker.io/library/python:3.12-alpine"
TOY = Path(os.environ.get("MOCKYARD_TOY_SERVICES", "~/dev/toy-services")).expanduser()
NUMBERS: dict[str, Any] = {}
# What the two real CasC files declare (used when ../toy-services is not there).
NODES_FALLBACK = [
    {"permanent": {"name": "pipelib-fallback-1", "labelString": "pipelib-fallback",
                   "remoteFS": "/var/lib/jenkins-agent", "numExecutors": 2, "mode": "EXCLUSIVE",
                   "launcher": {"inbound": {"webSocket": True}}, "retentionStrategy": "always"}},
    {"permanent": {"name": "relcut-agent-1", "labelString": "relcut", "numExecutors": 2,
                   "remoteFS": "/home/jenkins/agent",
                   "launcher": {"ssh": {"host": "relcut-agent-1.ci.example.com",
                                        "credentialsId": "jenkins-agent-ssh",
                                        "sshHostKeyVerificationStrategy":
                                            "knownHostsFileKeyVerificationStrategy"}}}},
]


def project_nodes() -> list[dict[str, Any]]:
    files = [TOY / "pipelib" / "jenkins" / "casc" / "jenkins.yaml",
             TOY / "relcut" / "jenkins" / "casc.yaml"]
    if not all(f.is_file() for f in files):
        return NODES_FALLBACK
    return [n for f in files for n in yaml.safe_load(f.read_text())["jenkins"]["nodes"]]


def build_toolchain(folder: Path) -> None:
    ctx = folder / "toolchain"
    ctx.mkdir()
    (ctx / "Dockerfile").write_text(
        f"FROM {SLIM}\nLABEL {LABEL}\n"
        "RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends make "
        ">/dev/null && rm -rf /var/lib/apt/lists/*\nUSER 1001\n")
    t = time.monotonic()
    subprocess.run(["podman", "build", "--pull=never", "-q", "-t", TOOLCHAIN, str(ctx)],
                   check=True, capture_output=True, text=True, timeout=600)
    NUMBERS["toolchain build_s"] = round(time.monotonic() - t, 1)


def remove_built_images() -> None:
    ids = subprocess.run(["podman", "images", "-q", "--filter", f"label={LABEL}"],
                         capture_output=True, text=True).stdout.split()
    if ids:
        subprocess.run(["podman", "rmi", "-f", *sorted(set(ids))], capture_output=True)


def write_project(folder: Path) -> Path:
    casc = folder / "jenkins" / "casc"
    casc.mkdir(parents=True)
    (casc / "nodes.yaml").write_text(yaml.safe_dump({"jenkins": {"nodes": project_nodes()}}))
    topo = folder / "mockyard.yaml"
    topo.write_text(yaml.safe_dump({
        "schema": 1, "name": ENV,
        "clusters": {"hub": {"profile": "modern", "roles": ["hub"]}},
        "images": {"source": "curl-oci", "refs": [{"ref": TOOLCHAIN, "local": True}, SLIM,
                                                  ALPINE]},
        "emulators": {},
        "jenkins": {
            "hostnames": ["jenkins.acme.test"],
            "plugins": ["ssh-slaves"],  # relcut's node has an ssh launcher
            "config": "jenkins",
            "security": {"users": [{"name": "alice", "admin": True}]},
            "agents": [
                {"name": "linux", "labels": ["linux"], "image": TOOLCHAIN},
                {"name": "fallback", "labels": ["jenkins-slave", "pipelib-fallback"],
                 "image": SLIM, "executors": 1, "mode": "exclusive"},
                {"name": "musl", "labels": ["musl"], "image": ALPINE, "replicas": 0},
            ],
        },
    }, sort_keys=False))
    return topo


@pytest.fixture(scope="module")
def session(tmp_path_factory: pytest.TempPathFactory) -> Iterator[YardSession]:
    folder = tmp_path_factory.mktemp("agents")
    build_toolchain(folder)
    topo = write_project(folder)
    assert cli(["lock", "update", "-f", str(topo), "--workspace", str(REPO)]) == 0
    env = Environment.load(topo, workspace=REPO)
    env.down(purge=True)
    backend = ClusterBackend(environment=env, timeout=300)
    t0 = time.monotonic()
    try:
        endpoints = backend.start()
    except BaseException:
        backend.stop()
        remove_built_images()
        raise
    NUMBERS["up_s"] = round(time.monotonic() - t0, 1)
    s = YardSession(endpoints)
    try:
        yield s
    finally:
        s.close()
        backend.stop()
        remove_built_images()
        print(f"\n[agents] numbers: {json.dumps(NUMBERS, indent=1)}")
        containers, network = leftovers(f"my-{ENV}-", f"mockyard-{ENV}")
        assert containers == [] and not network


@pytest.fixture
def yard(session: YardSession, request: pytest.FixtureRequest) -> Iterator[Yard]:
    y = Yard(session, request.node.nodeid)
    y.begin()
    yield y
    y.end()


def env_of(yard: Yard) -> Environment:
    env = yard.session.endpoints.environment
    assert env is not None
    return env


def pipeline(yard: Yard, name: str, script: str) -> str:
    yard.jenkins.create_job(name, inline_pipeline_xml(script))
    return name


def wait_console(build: Any, text: str, timeout: float = 120) -> float:
    t = time.monotonic()
    while text not in build.console:
        assert time.monotonic() - t < timeout, f"{text!r} not in {build!r}:\n{build.console}"
        time.sleep(0.25)
    return time.monotonic()


def agent_memory_mib(env: Environment, node: str) -> float:
    out = env.hub.kubectl.run("exec", f"deployment/jenkins-agent-{node}", "-n",
                              "mockyard-jenkins", "-c", "agent", "--", "cat",
                              "/sys/fs/cgroup/memory.current", check=False).stdout.strip()
    return int(out) / 2**20 if out.isdigit() else -1.0


def test_status_security_and_project_nodes(yard: Yard) -> None:
    st = env_of(yard).status()
    assert st.healthy, st.problems()
    by = {c.name: c for c in st.wiring}
    agents = by["jenkins agents"]
    assert agents.level == "warn", agents.detail  # no git in the toolchain; project nodes
    assert "linux online, labels linux, 2 executor(s), normal, " + TOOLCHAIN in agents.detail
    assert "java injected" in agents.detail and "no git: checkout scm fails" in agents.detail
    assert "fallback online, labels jenkins-slave pipelib-fallback, 1 executor(s), exclusive" \
        in agents.detail
    assert "project node(s) from Configuration as Code without a pod: pipelib-fallback-1, " \
        "relcut-agent-1 (offline, offline)" in agents.detail
    assert "healthy, 0 executor(s)" in by["jenkins"].detail
    jk = yard.jenkins
    assert jk.anonymous().get("/api/json").status_code == 403  # security on; agents connected
    assert [a.name for a in jk.agents()] == ["linux", "fallback", "musl"]
    assert jk.agent("linux").is_online and jk.agent("musl").nodes == []
    NUMBERS["agent memory idle MiB"] = {n: round(agent_memory_mib(env_of(yard), n))
                                        for n in ("linux", "fallback")}


def test_label_runs_the_toolchain(yard: Yard) -> None:
    job = pipeline(yard, "toolchain", """
pipeline {
  agent { label 'linux' }
  stages { stage('Tools') { steps {
    sh 'python3 --version && make --version | head -1 && id -u && echo "NODE=$NODE_NAME"'
  } } }
}""")
    t = time.monotonic()
    build = yard.jenkins.run(job)
    NUMBERS["label build_s"] = round(time.monotonic() - t, 1)
    assert "Running on linux in /home/jenkins/agent/workspace/toolchain" in build.console
    assert "Python 3.12" in build.console and "GNU Make 4.3" in build.console
    assert "\n1001\n" in build.console and "NODE=linux" in build.console
    NUMBERS["agent memory after build MiB"] = round(agent_memory_mib(env_of(yard), "linux"))


def test_https_with_the_environment_ca(yard: Yard) -> None:
    """The controller and the agents trust the environment CA: any HTTP status (501: no mock
    claims the name) means the TLS handshake passed."""
    url = "https://mocks.mockyard-system.svc.cluster.local/"
    code = ("import sys, urllib.request, urllib.error\\n"
            "try: urllib.request.urlopen(sys.argv[1])\\n"
            "except urllib.error.HTTPError as e: print('PYTHON', e.code)\\n")
    for label in ("linux", "jenkins-slave"):  # uid 1001, and root
        job = pipeline(yard, f"https-{label}", f"""
node('{label}') {{
  def r = httpRequest(url: '{url}', validResponseCodes: '501')
  echo "STEP ${{r.status}}"
  writeFile file: 't.py', text: "{code}"
  sh 'python3 t.py {url}'
}}""")
        console = yard.jenkins.run(job).console
        assert "STEP 501" in console and "PYTHON 501" in console, console
    out = yard.jenkins.client.script(f"""
println 'JVM ' + new URL('{url}').openConnection().responseCode
println 'CURL ' + ['curl', '-sS', '-o', '/dev/null', '-w', '%{{http_code}}', '{url}'].execute().text
def g = ['git', 'ls-remote', '{url}a.git'].execute(); g.waitFor(); println 'GIT ' + g.err.text
""")
    assert "JVM 501" in out and "CURL 501" in out, out
    assert "returned error: 501" in out, out


def test_agent_any_lands_on_an_agent(yard: Yard) -> None:
    job = pipeline(yard, "any", """
pipeline {
  agent any
  stages { stage('Where') { steps { sh 'echo "NODE=$NODE_NAME"' } } }
}""")
    build = yard.jenkins.run(job)
    # The built-in node has 0 executors; `fallback` is exclusive: only `linux` takes it.
    assert "NODE=linux" in build.console, build.console


LIBRARY_FALLBACK = """
pipeline {
  agent { label 'linux' }
  stages { stage('Build') { steps { sh 'echo WORKING; sleep 300' } } }
  post { always { node('jenkins-slave') { sh 'echo "REPORTED from $NODE_NAME"' } } }
}"""


def test_fallback_when_the_agent_dies(yard: Yard) -> None:
    """The owner's library pattern: the build's agent dies mid-`sh`; `post` reports from
    `node('jenkins-slave')` on the second agent. The pod comes back (Deployment)."""
    jk = yard.jenkins
    job = pipeline(yard, "fallback", LIBRARY_FALLBACK)
    build = jk.start(job)
    wait_console(build, "WORKING")
    t = time.monotonic()
    jk.agent("linux").kill()
    done = build.wait(timeout=600, expected_result="FAILURE")
    NUMBERS["kill: build finished after_s"] = round(time.monotonic() - t, 1)
    console = done.console
    assert "linux seems to be removed or offline" in console
    assert "REPORTED from fallback" in console
    assert "missing workspace /home/jenkins/agent/workspace/fallback on linux" in console
    NUMBERS["kill: console"] = [ln for ln in console.splitlines()
                                if "offline" in ln or "online" in ln or "ERROR" in ln]
    jk.agent("linux").wait_online()


def test_fallback_when_the_agent_stays_dead(yard: Yard) -> None:
    """The same with `hold=True`: the node never comes back during the build."""
    jk = yard.jenkins
    job = pipeline(yard, "fallback-held", LIBRARY_FALLBACK)
    build = jk.start(job)
    wait_console(build, "WORKING")
    t = time.monotonic()
    with jk.agent("linux").kill(hold=True):
        done = build.wait(timeout=900, expected_result=None)
        NUMBERS["kill hold: build finished after_s"] = round(time.monotonic() - t, 1)
        NUMBERS["kill hold: result"] = done.result
        console = done.console
        NUMBERS["kill hold: console"] = [ln for ln in console.splitlines()
                                         if "offline" in ln or "online" in ln or "ERROR" in ln
                                         or "REPORTED" in ln or "Finished" in ln]
        assert "REPORTED from fallback" in console
    assert jk.agent("linux").is_online  # restored on leaving the block


def test_disconnect_keeps_the_build(yard: Yard) -> None:
    jk = yard.jenkins
    job = pipeline(yard, "disconnect", """
pipeline {
  agent { label 'linux' }
  stages { stage('Work') { steps { sh 'echo WORKING; sleep 20; echo SURVIVED' } } }
}""")
    build = jk.start(job)
    wait_console(build, "WORKING")
    t = time.monotonic()
    jk.agent("linux").disconnect()
    jk.agent("linux").wait_online()
    NUMBERS["disconnect: back online after_s"] = round(time.monotonic() - t, 1)
    done = build.wait(timeout=300)
    assert "SURVIVED" in done.console and "linux is back online" in done.console


def test_stuck_on_a_label_without_agents_or_offline(yard: Yard) -> None:
    jk = yard.jenkins
    job = pipeline(yard, "wants-linux", """
pipeline {
  agent { label 'linux' }
  stages { stage('x') { steps { echo 'ran' } } }
}""")
    with jk.agent("linux").offline("maintenance window"):
        assert jk.agent("linux").states()["linux"].temporarily_offline
        with pytest.raises(JenkinsBuildStuck, match="every node that has it is offline"):
            jk.run(job, timeout=20)
    t = time.monotonic()
    with jk.agent("linux").scale(0):
        NUMBERS["scale 0_s"] = round(time.monotonic() - t, 1)
        assert jk.agent("linux").nodes == []
        with pytest.raises(JenkinsBuildStuck, match="no node has it: declare an agent"):
            jk.run(job, timeout=20)
    assert jk.agent("linux").is_online
    jk.run(job)


def test_scale_up_and_reset_restores(yard: Yard) -> None:
    jk = yard.jenkins
    t = time.monotonic()
    jk.agent("linux").scale(2)
    NUMBERS["scale 1->2_s"] = round(time.monotonic() - t, 1)
    assert jk.agent("linux").nodes == ["linux", "linux-2"]
    assert jk.agent("linux-2").is_online
    jk.agent("fallback").offline("left offline by the test")
    jk.agent("linux").kill(node="linux", hold=True)
    jk.agent("linux").wait_offline(node="linux")
    t = time.monotonic()
    yard.reset()
    NUMBERS["reset with restore_s"] = round(time.monotonic() - t, 1)
    assert jk.agent("linux").nodes == ["linux"] and jk.agent("linux").is_online
    assert jk.agent("fallback").is_online
    assert "linux-2" not in jk.client.get_json("/computer/api/json", "nodes",
                                               tree="computer[displayName]").__str__()
    t = time.monotonic()
    yard.reset()  # nothing changed: the project CasC's nodes: re-creates Mockyard's
    NUMBERS["reset (CasC nodes, agents reconnect)_s"] = round(time.monotonic() - t, 1)
    assert jk.agent("linux").is_online and jk.agent("fallback").is_online


def test_alpine_cannot_run_the_injected_java(yard: Yard) -> None:
    jk = yard.jenkins
    with pytest.raises(MockyardError, match="(?s)Jenkins agent musl.*does not run in this "
                                            "image.*apk add openjdk17-jre-headless"):
        jk.agent("musl").scale(1)
    yard.reset()
    assert jk.agent("musl").nodes == []


def test_reset_timing_without_changes(yard: Yard) -> None:
    t = time.monotonic()
    yard.reset()
    NUMBERS["reset plain_s"] = round(time.monotonic() - t, 1)
    # CasC (with the project's nodes:) re-applied: Mockyard's nodes were kept, not re-created.
    agents = yard.jenkins.reapply()["agents"]
    assert agents["created"] == [] and agents["updated"] == [], agents
    assert {"pipelib-fallback-1", "relcut-agent-1"} <= set(agents["project"])
    assert yard.jenkins.agent("linux").is_online and yard.jenkins.agent("fallback").is_online
