"""A Jenkins project defined as code, against the real Jenkins (examples/jenkins/project).

Environment `fixjenk-project` (override: MOCKYARD_JPROJ_ENV): one hub with the emulators and
Jenkins with two plugins added by the project (generic-webhook-trigger, matrix-auth),
Configuration as Code, Job DSL seeds, secrets from files and `jenkins.security` (Jenkins's
own user database, matrix authorization). The facade authenticates as Mockyard's admin user.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator

import httpx
import pytest
from live_support import REPO, leftovers

from mockyard.cluster import Environment
from mockyard.cluster.components import jenkins as jenkins_component
from mockyard.core.errors import MockyardError
from mockyard.jenkins import JenkinsError, inline_pipeline_xml
from mockyard.jenkins.manifests import DEPLOYMENT, NAMESPACE
from mockyard.testing import ClusterBackend, Yard, YardSession
from mockyard.testing.jenkins import JenkinsBuildFailed

pytestmark = [pytest.mark.live, pytest.mark.timeout(2400)]

PROJECT = REPO / "examples" / "jenkins" / "project"
ENV = os.environ.get("MOCKYARD_JPROJ_ENV", "fixjenk-project")
CASC = PROJECT / "jenkins" / "casc"


def load_env() -> Environment:
    return Environment.load(PROJECT / "mockyard.yaml", name=ENV, workspace=REPO)


@pytest.fixture(scope="module")
def session() -> Iterator[YardSession]:
    env = load_env()
    keep = os.environ.get("MOCKYARD_JPROJ_KEEP") == "1"
    if not keep:
        env.down(purge=True)
    backend = ClusterBackend(environment=env, timeout=300, keep=keep)
    t0 = time.monotonic()
    try:
        endpoints = backend.start()
    except BaseException:
        backend.stop()
        raise
    print(f"\n[jproj] environment up (Jenkins with project plugins) in "
          f"{time.monotonic() - t0:.0f}s")
    s = YardSession(endpoints)
    try:
        yield s
    finally:
        s.close()
        backend.stop()
        if not keep:
            containers, network = leftovers(f"my-{ENV}-", f"mockyard-{ENV}")
            assert containers == [] and not network


@pytest.fixture
def yard(session: YardSession, request: pytest.FixtureRequest) -> Iterator[Yard]:
    y = Yard(session, request.node.nodeid)
    y.begin()
    yield y
    y.end()


def test_status_plugins_config_and_security(yard: Yard) -> None:
    env = load_env()
    st = env.status()
    assert st.healthy, st.problems()
    by = {c.name: c for c in st.wiring}
    assert "2 added by the project: generic-webhook-trigger, matrix-auth" in \
        by["jenkins plugins"].detail, by["jenkins plugins"].detail
    assert by["jenkins config"].level == "ok", by["jenkins config"].detail
    assert "1/1 Job DSL seed(s) ok (4 job(s))" in by["jenkins config"].detail
    assert "security: matrix" in by["jenkins config"].detail
    jk = yard.jenkins
    active = {p["shortName"] for p in jk.client.plugins() if p["active"]}
    assert {"generic-webhook-trigger", "matrix-auth", "configuration-as-code", "job-dsl",
            "lockable-resources", "pipeline-stage-view", "pipeline-rest-api"} <= active
    assert jk.client.failed_plugins() == []
    assert jk.client.whoami()["name"] == "mockyard"
    # Anonymous is refused; the users get what the topology gave them.
    anon = jk.anonymous()
    assert anon.get("/api/json").status_code == 403
    assert jk.as_user("alice").whoami()["name"] == "alice"
    bot = jk.as_user("release-bot")
    assert bot.get("/job/project/job/release/api/json").status_code == 200  # Job/Read
    resp = bot.post("/job/project/job/release/config.xml", content=b"<x/>")
    assert resp.status_code == 403  # no Job/Configure
    # Crumbs: an API-token request needs none; a password session does.
    raw = httpx.post(f"{jk.url}/job/project/job/release/build?delay=0sec",
                     auth=("alice", jk.user("alice")["token"]))
    assert raw.status_code in (201, 400), raw.text[:300]  # 400: parameters required
    pw = httpx.post(f"{jk.url}/job/project/job/release/build?delay=0sec",
                    auth=("alice", jk.user("alice")["password"]))
    assert pw.status_code == 403 and "crumb" in pw.text.lower()
    # Settings Mockyard owns win over CasC (it says numExecutors: 0).
    assert jk.client.info()["numExecutors"] == 2


def test_casc_and_job_dsl_declared_state(yard: Yard) -> None:
    jk = yard.jenkins
    assert {"project", "project/release", "project/on-push", "project/app"} <= set(
        jk.list_jobs())
    cfg = jk.inspect_job("project/release")
    assert cfg.parameter_types == {"DRY_RUN": "boolean", "BUMP": "choice", "VERSION": "string"}
    ids = {c["id"]: c["type"] for c in jk.credentials()}
    assert ids == {"release-token": "StringCredentialsImpl",
                   "ghes-ci": "UsernamePasswordCredentialsImpl"}
    assert [lib.name for lib in jk.list_libraries()] == ["example"]
    assert jk.list_libraries()[0].repository_url == "http://ghes.acme.test/acme/jenkins-library.git"
    env = jk.client.set_global_env({})
    assert env == {"GHES_API": "http://ghes.acme.test/api/v3", "DEPLOY_TARGET": "staging"}


def test_release_typed_parameters_lock_credentials_and_input(yard: Yard) -> None:
    jk = yard.jenkins
    job = "project/release"
    build = jk.start(job, {"DRY_RUN": False, "BUMP": "minor"})
    pending = build.wait_for_input(timeout=180)
    assert pending.id == "Deploy" and pending.parameters == ("TICKET",)
    # Only alice may answer (submitter 'alice').
    with pytest.raises(JenkinsError):
        jk.as_user("release-bot").proceed_input(job, build.number, "Deploy", {"TICKET": "x"})
    jk.as_user("alice").proceed_input(job, build.number, "Deploy", {"TICKET": "CHG-1"})
    done = build.wait(timeout=180)
    console = done.console
    assert "PLAN dry=false (boolean) bump=minor" in console
    assert "TOKEN_OK" in console
    assert "GHES_API=http://ghes.acme.test/api/v3 DEPLOY_TARGET=staging" in console
    assert "APPROVED ticket=CHG-1" in console and "DEPLOYED under lock" in console
    assert "Lock acquired on [Resource: deploy-staging]" in console or \
        "Lock acquired on [deploy-staging]" in console, console
    stages = done.stages()
    assert [(s.name, s.status) for s in stages] == [
        ("Plan", "SUCCESS"), ("Credentials", "SUCCESS"), ("Approve", "SUCCESS"),
        ("Deploy", "SUCCESS")]
    # Dry run: the guarded stages are skipped (declarative's tag), no input.
    dry = jk.run(job, {"DRY_RUN": True}, timeout=180)
    tags = {s.name: s.tag for s in dry.stages()}
    assert tags["Approve"] == "SKIPPED_FOR_CONDITIONAL" and tags["Deploy"] == \
        "SKIPPED_FOR_CONDITIONAL"
    # Abort at the input: ABORTED.
    third = jk.start(job, {"DRY_RUN": False})
    third.wait_for_input(timeout=180)
    third.abort_input()
    assert third.wait(timeout=120, expected_result="ABORTED").result == "ABORTED"


FAIL_THEN_PASS = """\
pipeline {
    agent any
    stages {
        stage('Build') { steps { echo 'BUILT'; writeFile file: 'out.txt', text: 'x' } }
        stage('Deploy') {
            steps {
                script { if (env.FAIL_DEPLOY == '1') { error('deploy failed on purpose') } }
                echo 'DEPLOYED'
            }
        }
    }
}
"""


def test_failed_stage_restart_from_stage_env_and_executors(yard: Yard) -> None:
    jk = yard.jenkins
    jk.create_job("restartable", inline_pipeline_xml(FAIL_THEN_PASS))
    jk.set_env(FAIL_DEPLOY="1")
    with pytest.raises(JenkinsBuildFailed, match="failed in stage 'Deploy'") as e:
        jk.run("restartable", timeout=180)
    assert e.value.stage == "Deploy" and e.value.build is not None
    jk.set_env(FAIL_DEPLOY=None)
    again = e.value.build.restart_from("Deploy", timeout=180)
    assert "DEPLOYED" in again.console
    tags = {s.name: s.tag for s in again.stages()}
    assert tags["Build"] == "SKIPPED_FOR_RESTART", tags
    # Executors: with 0, a Pipeline build starts (on a flyweight executor) but its node
    # (`agent any`) waits in the queue as "part of <job> #<n>"; back to the topology's 2 on
    # reset.
    assert jk.set_executors(0) == 0
    held = jk.start("restartable")
    time.sleep(5)
    waiting = [i for i in jk.client.queue()
               if (i.get("task") or {}).get("name", "").endswith(f"restartable #{held.number}")]
    assert waiting and held.refresh().info.building, jk.client.queue()
    assert "BUILT" not in held.console
    jk.set_executors(1)
    assert "BUILT" in held.wait(timeout=120).console
    yard.reset()
    assert jk.client.info()["numExecutors"] == 2


def test_credential_types(yard: Yard) -> None:
    jk = yard.jenkins
    jk.create_secret_text("plain", "s3cr3t-text")
    jk.create_secret_file("kubeconfig", "config", "apiVersion: v1\nkind: Config\n")
    key = ("-----BEGIN OPENSSH PRIVATE KEY-----\nnot-a-real-key\n"
           "-----END OPENSSH PRIVATE KEY-----\n")
    jk.create_ssh_key("deploy-key", "deployer", key)
    script = """
node('') {
  withCredentials([string(credentialsId: 'plain', variable: 'S'),
                   file(credentialsId: 'kubeconfig', variable: 'KC'),
                   sshUserPrivateKey(credentialsId: 'deploy-key', keyFileVariable: 'K',
                                     usernameVariable: 'U')]) {
    sh 'test "$S" = s3cr3t-text && grep -q "kind: Config" "$KC" && \\
        test "$U" = deployer && grep -q not-a-real-key "$K" && echo CREDS_OK'
  }
}
"""
    jk.create_job("creds", inline_pipeline_xml(script))
    assert "CREDS_OK" in jk.run("creds", timeout=180).console


def test_webhook_from_ghes_builds_through_generic_webhook_trigger(yard: Yard) -> None:
    gh, jk = yard.github, yard.jenkins
    before = jk.latest_build_number("project/on-push") or 0
    gh.create_repo("acme/app", {"README.md": "app\n"})
    gh.commit("acme/app", {"CHANGE.md": "x\n"}, branch="main", message="A push")
    build = jk.wait_for_build("project/on-push", after=before, timeout=180)
    assert "PUSHED acme/app refs/heads/main" in build.console
    assert any("push to acme/app" in c for c in build.info.causes), build.info.causes
    deliveries = [e for e in yard.events.list(kind="ghes.webhook.delivery")
                  if e.data.get("event") == "push"]
    assert deliveries and all(e.data.get("status_code") == 200 for e in deliveries), deliveries


def test_org_webhook_push_builds_through_generic_webhook_trigger(yard: Yard) -> None:
    """An organization webhook (no App: how a Jenkins without GitHub plugins is triggered)
    posts the push to Generic Webhook Trigger, which builds the job with its token."""
    gh, jk = yard.github, yard.jenkins
    gh.set_app_webhook(101, None)  # only the org hook calls Jenkins (reset restores the App's)
    before = jk.latest_build_number("project/on-push") or 0
    hook = gh.create_hook("acme", url="http://jenkins.acme.test/generic-webhook-trigger/"
                          "invoke?token=project-push", events=["push"], secret="org-hook-secret")
    gh.create_repo("acme/app", {"README.md": "app\n"})
    gh.commit("acme/app", {"CHANGE.md": "x\n"}, branch="main", message="A push")
    build = jk.wait_for_build("project/on-push", after=before, timeout=180)
    assert "PUSHED acme/app refs/heads/main" in build.console
    pushes = [d for d in gh.deliveries(event="push") if d.get("hook_id") == hook["id"]]
    assert pushes and all(d["status_code"] == 200 for d in pushes), pushes
    headers = pushes[-1]["request"]["headers"]
    assert headers["X-GitHub-Hook-Installation-Target-Type"] == "organization"
    assert "installation" not in pushes[-1]["request"]["payload"]


def test_multibranch_git_branch_source(yard: Yard) -> None:
    gh, jk = yard.github, yard.jenkins
    jenkinsfile = ("pipeline { agent any; stages { stage('Hello') { steps { "
                   "echo \"BRANCH=${env.BRANCH_NAME}\" } } } }\n")
    gh.create_repo("acme/app", {"Jenkinsfile": jenkinsfile})
    gh.create_branch("acme/app", "feature-x")
    resp = jk.client.post("/job/project/job/app/build", params={"delay": "0"})
    assert resp.status_code in (200, 201, 302), resp.text[:300]
    jk.wait_for_job("project/app/main", timeout=120)
    jk.wait_for_job("project/app/feature-x", timeout=120)
    main = jk.wait_for_build("project/app/main", timeout=180)
    assert "BRANCH=main" in main.console


def test_reset_keeps_declared_jobs_and_drops_test_jobs(yard: Yard) -> None:
    jk = yard.jenkins
    jk.create_job("scratch", inline_pipeline_xml("echo 'hi'"))
    jk.run("project/release", {"DRY_RUN": True}, timeout=180)
    jk.create_secret_text("temp", "x")
    yard.reset()
    jobs = set(jk.list_jobs())
    assert "scratch" not in jobs and "project/release" in jobs
    assert jk.latest_build_number("project/release") is None  # declared again, no builds
    assert {c["id"] for c in jk.credentials()} == {"release-token", "ghes-ci"}


def test_wire_reapplies_edited_casc_and_reports_errors(yard: Yard) -> None:
    env = load_env()
    jk = yard.jenkins
    path = CASC / "jenkins.yaml"
    original = path.read_text()
    bad = CASC / "zz-bad.yaml"
    try:
        path.write_text(original.replace("jenkins-project example (Configuration as Code)",
                                         "edited by the live test"))
        env.wire()
        assert jk.client.get_json("/api/json", tree="description")["description"] == \
            "edited by the live test"
        bad.write_text("unclassified:\n  noSuchThing: {x: 1}\n")
        with pytest.raises(MockyardError, match="noSuchThing"):
            env.wire()
    finally:
        bad.unlink(missing_ok=True)
        path.write_text(original)
        env.wire()
    assert jk.client.get_json("/api/json", tree="description")["description"] == \
        "jenkins-project example (Configuration as Code)"


def test_jenkins_restart_keeps_declared_jobs(yard: Yard) -> None:
    env = load_env()
    k = env.hub.kubectl
    plan = env.jenkins_plan(image=False)
    k.run("delete", "pod", "-n", NAMESPACE, "-l", "app.kubernetes.io/name=jenkins",
          "--wait=true", timeout=120)
    k.rollout_status(f"deployment/{DEPLOYMENT}", namespace=NAMESPACE, timeout=600)
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        out = jenkins_component.exec_jenkins(k, plan, "GET",
                                             "/api/json?tree=jobs[fullName,jobs[fullName]]")
        if out and "project/release" in out:
            break
        time.sleep(3)
    else:
        pytest.fail("declared jobs did not come back after the Jenkins restart")
    status = jenkins_component.config_status(k, plan)
    assert status is not None and jenkins_component.config_problems(status) == []
