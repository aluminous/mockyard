"""M7: the real Jenkins in the hub, environment `m7-jenkins` (examples/jenkins/mockyard.yaml).

One hub cluster (emulators + Jenkins; nothing else fits the VM's disk next to a three-cluster
run). The module brings the environment up through the yard cluster backend, runs the tests
against one `YardSession` (as the pytest plugin would: begin/reset before, end after each test)
and deletes the environment at the end. It refuses to start below about 4 GB of free disk in
the Podman VM.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from live_support import REPO, leftovers, undeclared_by_cluster, vm_memory_mib

from mockyard.cluster import Environment
from mockyard.jenkins import inline_pipeline_xml
from mockyard.jenkins.manifests import NAMESPACE
from mockyard.testing import ClusterBackend, Yard, YardSession
from mockyard.testing.jenkins import (
    JenkinsBuildFailed,
    JenkinsBuildStuck,
    JenkinsBuildSuspicious,
)

pytestmark = [pytest.mark.live, pytest.mark.timeout(2400)]

EXAMPLE = REPO / "examples" / "jenkins"
ENV = os.environ.get("MOCKYARD_M7_ENV", "m7-jenkins")
MIN_FREE_GB = 4.0
GHES_URL = "http://ghes.acme.test"
APP_URL = f"{GHES_URL}/acme/app.git"
CI_TOKEN = "ghp_ci_jenkins_0002"  # examples/jenkins/config/ghes.yaml


def vm_free_gb() -> float:
    out = subprocess.run(["podman", "machine", "ssh", "df", "-B1", "--output=avail", "/"],
                         capture_output=True, text=True, check=True).stdout.split()
    return int(out[-1]) / 1e9


@pytest.fixture(scope="module")
def session() -> Iterator[YardSession]:
    free = vm_free_gb()
    if free < MIN_FREE_GB:
        pytest.fail(f"only {free:.1f} GB free in the Podman VM (need {MIN_FREE_GB} GB); free "
                    "disk (`podman image prune`, `podman machine ssh df -h /`) and retry",
                    pytrace=False)
    env = Environment.load(EXAMPLE / "mockyard.yaml", name=ENV, workspace=REPO)
    keep = os.environ.get("MOCKYARD_M7_KEEP") == "1"  # iterate on the tests: keep it up
    if not keep:
        env.down(purge=True)
    backend = ClusterBackend(environment=env, timeout=300, keep=keep)
    t0 = time.monotonic()
    try:
        endpoints = backend.start()
    except BaseException:
        backend.stop()  # an `up` that failed half-way leaves nothing behind
        raise
    up = time.monotonic() - t0
    print(f"\n[m7] free disk before: {free:.1f} GB; environment up (with Jenkins) in {up:.0f}s")
    s = YardSession(endpoints)
    try:
        yield s
    finally:
        s.close()
        backend.stop()  # created here: deleted (down --purge)
        print(f"[m7] free disk after: {vm_free_gb():.1f} GB")
        if not keep:
            containers, network = leftovers(f"my-{ENV}-", f"mockyard-{ENV}")
            assert containers == [] and not network


@pytest.fixture
def yard(session: YardSession, request: pytest.FixtureRequest) -> Iterator[Yard]:
    y = Yard(session, request.node.nodeid)
    y.begin()
    yield y
    y.end()


def env_of(yard: Yard) -> Environment:
    return Environment.load(EXAMPLE / "mockyard.yaml", name=ENV, workspace=REPO)


def seed(yard: Yard) -> None:
    gh = yard.github
    gh.create_repo("acme/jenkins-library", EXAMPLE / "library")
    gh.create_repo("acme/app", EXAMPLE / "app")
    gh.create_branch("acme/app", "release")
    gh.commit("acme/app", {"RELEASE.md": "release branch\n"}, branch="release",
              message="Release notes")


def jenkins_memory_mib(env: Environment, what: str = "current") -> float:
    """The Jenkins container's cgroup memory (`current`, or `peak` since the pod started)."""
    out = env.hub.kubectl.run("exec", "-n", NAMESPACE, "deploy/jenkins", "-c", "jenkins", "--",
                              "cat", f"/sys/fs/cgroup/memory.{what}", check=False).stdout.strip()
    return int(out) / 2**20 if out.isdigit() else 0.0


def test_environment_with_jenkins(yard: Yard) -> None:
    env = env_of(yard)
    st = env.status()
    assert st.healthy, st.problems()
    by = {c.name: c for c in st.wiring}
    pinned = env.jenkins_plan(image=False).plugins
    assert by["jenkins"].level == "ok", by["jenkins"].detail
    assert "jenkins-slave" in by["jenkins"].detail  # topology jenkins.labels
    assert by["jenkins plugins"].level == "ok", by["jenkins plugins"].detail
    assert f"0 failed ({len(pinned)} pinned)" in by["jenkins plugins"].detail
    assert undeclared_by_cluster(env) == {k: [] for k in env.clusters}
    jk = yard.jenkins
    assert jk.client.version() == "2.479.1"
    assert jk.client.failed_plugins() == []
    active = {p["shortName"] for p in jk.client.plugins() if p["active"]}
    assert set(pinned) <= active
    assert jk.client.crumb() is not None  # CSRF protection on; the client sends crumbs
    java = env.hub.kubectl.run("exec", "-n", NAMESPACE, "deploy/jenkins", "-c", "jenkins", "--",
                               "java", "-version").stderr
    assert 'version "17.' in java, java
    node = subprocess.run(["podman", "stats", "--no-stream", "--format", "json",
                           f"my-{ENV}-hub-control-plane"], capture_output=True, text=True)
    node_mem = json.loads(node.stdout or "[{}]")[0].get("mem_usage", "?")
    print(f"\n[m7] {len(pinned)} plugins; Jenkins memory at idle {jenkins_memory_mib(env):.0f} "
          f"MiB; hub node {node_mem}; VM {vm_memory_mib()}")


def test_declarative_library_job_per_branch(yard: Yard) -> None:
    """The owner's shape: a two-line Jenkinsfile calling the library's declarative pipeline."""
    seed(yard)
    jk = yard.jenkins
    lib = jk.configure_library("example", "acme/jenkins-library")
    assert lib.repository_url == f"{GHES_URL}/acme/jenkins-library.git"
    assert [x.name for x in jk.list_libraries()] == ["example"]
    jobs = {b: jk.create_branch_job("acme/app", b, parameters={"GREETING": "hello"})
            for b in ("main", "release")}
    assert sorted(jk.list_jobs()) == ["app-main", "app-release"]
    env = env_of(yard)
    peak = 0.0
    for branch, job in jobs.items():
        jk.wait_for_job(job)
        jk.assert_job(job, repository_url="acme/app", branch=branch, script_path="Jenkinsfile")
        build = jk.run(job, timeout=300)
        peak = max(peak, jenkins_memory_mib(env))
        console = build.console
        assert APP_URL in console  # cloned from the GHES emulator's enterprise hostname
        assert "Loading library example@main" in console
        assert "EXAMPLE_LIBRARY says hello; inventory has 2 items" in console
        assert f"BRANCH=origin/{branch}" in console
        assert yard.github.branch_sha("acme/app", branch) in console
        assert "POST_NODE ran" in console  # node('jenkins-slave') inside the declarative post
        assert "[WS-CLEANUP]" in console   # cleanWs()
        report = build.test_report()
        assert report is not None and report["passCount"] == 2 and report["failCount"] == 0
        assert sorted(build.artifacts()) == ["build-info.txt", "inventory.json"]
        info = build.artifact("build-info.txt").decode()
        assert f"branch=origin/{branch}" in info and "service=app" in info
        assert json.loads(build.artifact("inventory.json"))["service"] == "app"
    print(f"\n[m7] Jenkins memory after two declarative builds {peak:.0f} MiB, cgroup peak "
          f"{jenkins_memory_mib(env, 'peak'):.0f} MiB")
    calls = yard.mocks.service("inventory").requests(method="GET", path="/items")
    assert len(calls) == 2 and all(c.query == "service=app" for c in calls)
    assert all(c.headers.get("host") == "inventory.acme.test" for c in calls)
    state = yard.state.read("jenkins", "jobs", "app-release", "builds", 1)
    assert state["result"] == "SUCCESS" and "inventory.json" in state["artifacts"]
    assert APP_URL in state["remote_urls"]  # (and the library repository)
    job_state = yard.state.read("jenkins", "jobs", "app-main")
    assert job_state["branch"] == "main" and job_state["last_build"]["result"] == "SUCCESS"
    assert yard.events.wait_for(kind="jenkins.build.completed",
                                where={"job": "app-release"}).test == yard.test_id


def test_scripted_jenkinsfile(yard: Yard) -> None:
    seed(yard)
    jk = yard.jenkins
    jk.configure_library("example", "acme/jenkins-library")
    job = jk.create_branch_job("acme/app", "release", name="app-scripted",
                               script_path="ci/scripted.Jenkinsfile",
                               parameters={"GREETING": "hej"})
    build = jk.run(job)
    assert "EXAMPLE_LIBRARY says hej" in build.console and "BRANCH=origin/release" in build.console
    assert b"branch=origin/release" in build.artifact("build-info.txt")
    [call] = yard.mocks.service("inventory").requests(method="GET", path="/items")
    assert "curl" in call.headers.get("user-agent", "")


def test_parameters_reruns_failure_and_guard(yard: Yard, tmp_path: Path) -> None:
    seed(yard)
    jk = yard.jenkins
    jk.configure_library("example", "acme/jenkins-library")
    job = jk.create_branch_job("acme/app", "main", parameters={"GREETING": "hello"})
    first = jk.run(job)
    build = jk.run(job, parameters={"GREETING": "bonjour"})
    assert build.number == first.number + 1 and build.parameters == {"GREETING": "bonjour"}
    assert "EXAMPLE_LIBRARY says bonjour" in build.console
    assert b"greeting=bonjour" in build.artifact("build-info.txt")
    # A build somebody else starts: wait_for_build(after=) picks the new one, not an old one.
    before = jk.latest_build_number(job)
    assert before == build.number
    jk.client.trigger(job, {"GREETING": "external"})
    newer = jk.wait_for_build(job, after=before, timeout=300)
    assert newer.number == before + 1 and newer.parameters["GREETING"] == "external"
    # A failing Jenkinsfile.
    fail = jk.create_branch_job("acme/app", "main", name="app-fail",
                                script_path="ci/fail.Jenkinsfile")
    jk.assert_job(fail, script_path="ci/fail.Jenkinsfile")
    failed = jk.run(fail, expected_result="FAILURE")
    assert failed.result == "FAILURE" and "DELIBERATE_FAILURE" in failed.console
    with pytest.raises(JenkinsBuildFailed, match="(?s)FAILURE, expected SUCCESS.*DELIBERATE"):
        jk.run(fail)
    # A step no plugin provides: flagged, with the step named, even when FAILURE is expected.
    jk.create_job("unknown-step", inline_pipeline_xml("node { frobnicate() }"))
    with pytest.raises(JenkinsBuildSuspicious, match="frobnicate"):
        jk.run("unknown-step", expected_result="FAILURE")
    # A label no node has: reported as such (with the setting to fix it), not a bare timeout.
    jk.create_job("no-label", inline_pipeline_xml("node('no-such-label') { echo 'never' }"))
    with pytest.raises(JenkinsBuildStuck, match=r"(?s)label 'no-such-label'.*labels: \[no-such-"):
        jk.run("no-label", timeout=30)
    # What a failing test would keep: every build's console under jenkins/.
    dest = yard.write_artifacts(tmp_path)
    logs = sorted(p.relative_to(dest).as_posix() for p in (dest / "jenkins").rglob("*.log"))
    assert logs == ["jenkins/app-fail/1.log", "jenkins/app-fail/2.log", "jenkins/app-main/1.log",
                    "jenkins/app-main/2.log", "jenkins/app-main/3.log",
                    "jenkins/no-label/1.log", "jenkins/unknown-step/1.log"]
    assert "DELIBERATE_FAILURE" in (dest / "jenkins" / "app-fail" / "1.log").read_text()


def test_new_commit_and_private_repository(yard: Yard) -> None:
    seed(yard)
    gh, jk = yard.github, yard.jenkins
    jk.configure_library("example", "acme/jenkins-library")
    job = jk.create_branch_job("acme/app", "main")
    jk.run(job)
    commit = gh.commit("acme/app", {"CHANGE.md": "a change\n"}, branch="main",
                       message="Change after the first build")
    sha = gh.branch_sha("acme/app", "main")
    assert sha and sha == commit.sha
    build = jk.run(job)
    assert f"COMMIT={sha}" in build.console and sha in build.revisions
    assert f"Checking out Revision {sha}" in build.console
    # A private repository through a username/token credential. (The GHES emulator accepts
    # any credentials, and Jenkins's git answers its 401 challenge with empty ones, so an
    # anonymous job would also clone: what we check is that the token is the one sent.)
    gh.create_repo("acme/secret-app", {"Jenkinsfile": "node {\n  checkout scm\n"
                                                      "  echo 'SECRET_APP_BUILT'\n}\n"},
                   private=True)
    jk.create_credential("ghes-ci", "ci", CI_TOKEN)
    authed = jk.create_branch_job("acme/secret-app", "main", name="secret-ci",
                                  credentials_id="ghes-ci")
    assert jk.inspect_job(authed).credentials_ids == ("ghes-ci",)
    since = yard.events.since()
    assert "SECRET_APP_BUILT" in jk.run(authed, timeout=180).console
    fetches = [e for e in yard.events.list(kind="ghes.git.request", since=since)
               if e.data.get("repo") == "acme/secret-app" and e.data.get("status") == 200]
    assert fetches and all(e.data["identity"].get("login") == "ci" for e in fetches)
    assert all(e.data["identity"].get("matched") == "token" for e in fetches)  # ci's token


def test_reset_brings_jenkins_to_baseline(yard: Yard) -> None:
    seed(yard)
    jk = yard.jenkins
    jk.configure_library("example", "acme/jenkins-library")
    job = jk.create_branch_job("acme/app", "main")
    jk.run(job)
    epoch = yard.epoch
    yard.state.sync()
    yard.reset()
    assert jk.list_jobs() == [] and jk.list_libraries() == []
    assert jk.client.credentials() == []
    history = yard.state.path / "history" / f"epoch-{epoch}" / "jenkins" / "jobs"
    build_file = history / "app-main" / "builds" / "1.yaml"
    assert build_file.is_file(), sorted(p.as_posix() for p in history.parent.rglob("*"))
    assert "result: SUCCESS" in build_file.read_text()
    # end-of-test cleanup removes what the facade created (and only that).
    jk.create_branch_job("acme/app", "main", name="left-behind")
    jk.client.create_job("not-ours", jk.client.config_xml("left-behind"))
    yard.end()
    assert jk.list_jobs() == ["not-ours"]


def test_second_test_starts_clean(yard: Yard) -> None:
    jk = yard.jenkins
    assert jk.list_jobs() == [] and jk.list_libraries() == [] and jk.client.credentials() == []
    assert yard.state.entities("jenkins") == {}
