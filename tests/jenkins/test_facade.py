"""`yard.jenkins` (mockyard.testing.jenkins) against the fake Jenkins and a recording admin."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fakejenkins import BASE, FakeJenkins

from mockyard.jenkins.client import JenkinsClient
from mockyard.testing import jenkins as tj
from mockyard.testing.backend import Endpoints
from mockyard.testing.jenkins import Jenkins, JenkinsBuildFailed, JenkinsUnavailable


class RecordingAdmin:
    def __init__(self) -> None:
        self.drafts: list[Any] = []

    def append(self, drafts: list[Any]) -> list[int]:
        self.drafts += drafts
        return list(range(len(drafts)))

    def entity(self, path: str) -> dict[str, Any] | None:
        found = [d for d in self.drafts if d.entity == path]
        return dict(found[-1].state) if found else None


@pytest.fixture
def fake() -> FakeJenkins:
    return FakeJenkins()


@pytest.fixture
def admin() -> RecordingAdmin:
    return RecordingAdmin()


@pytest.fixture
def jk(fake: FakeJenkins, admin: RecordingAdmin) -> Jenkins:
    fake.queue_polls = 0
    client = JenkinsClient(BASE, transport=fake.transport())
    return Jenkins(client, admin=admin, ghes_url="http://ghes.acme.test")  # type: ignore[arg-type]


def test_branch_jobs_runs_and_reports(jk: Jenkins, fake: FakeJenkins,
                                      admin: RecordingAdmin) -> None:
    assert jk.repository_url("acme/app") == "http://ghes.acme.test/acme/app.git"
    assert jk.repository_url("http://x/y.git") == "http://x/y.git"
    with pytest.raises(ValueError):
        jk.repository_url("app")
    name = jk.create_branch_job("acme/app", "release/1", parameters={"GREETING": "hi"})
    assert name == "app-release-1" and jk.list_jobs() == [name]
    jk.wait_for_job(name)
    jk.assert_job(name, repository_url="acme/app", branch="release/1", script_path="Jenkinsfile")
    with pytest.raises(AssertionError, match="branch"):
        jk.assert_job(name, branch="main")
    fake.next_artifacts = {"build-info.txt": b"branch=release/1\n"}
    build = jk.run(name, parameters={"GREETING": "yo"})
    assert build.number == 1 and build.result == "SUCCESS" and build.parameters == {
        "GREETING": "yo"}
    assert build.artifacts() == ["build-info.txt"]
    assert build.artifact("build-info.txt") == b"branch=release/1\n"
    assert "Finished: SUCCESS" in build.console and jk.latest_build_number(name) == 1
    state = admin.entity(f"jenkins/jobs/{name}/builds/1")
    assert state is not None and state["result"] == "SUCCESS"
    assert state["parameters"] == {"GREETING": "yo"} and state["artifacts"] == ["build-info.txt"]
    assert "Finished: SUCCESS" in state["console_tail"]
    job = admin.entity(f"jenkins/jobs/{name}")
    assert job is not None and job["branch"] == "release/1" and job["kind"] == "pipeline"
    assert job["repository"] == "http://ghes.acme.test/acme/app.git"
    assert job["last_build"] == {"number": 1, "result": "SUCCESS"}
    kinds = [d.kind for d in admin.drafts]
    assert kinds[0] == "jenkins.job.updated" and "jenkins.build.completed" in kinds
    assert {d.source for d in admin.drafts} == {"jenkins"}


def test_expected_results_and_wait_for_build(jk: Jenkins, fake: FakeJenkins) -> None:
    name = jk.create_branch_job("acme/app", "main", name="app")
    fake.next_result = "FAILURE"
    fake.next_console = "line\n" * 50 + "ERROR: deliberate failure\nFinished: FAILURE\n"
    with pytest.raises(JenkinsBuildFailed, match="(?s)FAILURE, expected SUCCESS.*deliberate"):
        jk.run(name)
    assert jk.run(name, expected_result="FAILURE").number == 2
    fake.next_result = "SUCCESS"
    fake.next_console = ""
    before = jk.latest_build_number(name)
    assert before == 2
    # Started by someone else (an SCM trigger, the application under test); the fake
    # creates the build when its queue item is polled.
    jk.client.wait_queue(jk.client.trigger(name), interval=0)
    build = jk.wait_for_build(name, after=before, timeout=5)
    assert build.number == 3 and build.result == "SUCCESS"
    assert jk.wait_for_build(name, timeout=5).number == 3  # latest when after is None
    assert [b.number for b in jk.builds] == [1, 2, 3]


def test_cleanup_reset_and_artifacts(jk: Jenkins, fake: FakeJenkins, tmp_path: Path) -> None:
    jk.create_branch_job("acme/app", "main")
    jk.configure_library("example", "acme/jenkins-library")
    jk.create_credential("ghes", "admin", "token")
    fake.jobs["foreign"] = fake.jobs["app-main"].__class__("<project/>")  # not ours: kept
    assert [lib.name for lib in jk.list_libraries()] == ["example"]
    assert fake.libraries[0]["repositoryUrl"] == "http://ghes.acme.test/acme/jenkins-library.git"
    jk.run("app-main")
    written = jk.write_artifacts(tmp_path)
    assert written == [tmp_path / "jenkins" / "app-main" / "1.log"]
    assert "Finished: SUCCESS" in written[0].read_text()
    jk.cleanup()
    assert list(fake.jobs) == ["foreign"] and fake.libraries == [] and fake.credentials == []
    assert jk.created_jobs == []
    # yard.reset() -> baseline removes everything, ours or not.
    session = SimpleNamespace(endpoints=Endpoints("http://c", {"jenkins": BASE}), admin=None)
    setattr(session, tj._CLIENT_ATTR, jk.client)
    yard = SimpleNamespace(session=session, jenkins=jk)
    jk.created_jobs.append("x")
    result = tj.reset(yard)  # type: ignore[arg-type]
    assert result is not None and result["jobs"] == ["foreign"] and fake.jobs == {}
    assert jk.created_jobs == []


def test_unavailable_without_jenkins() -> None:
    session = SimpleNamespace(endpoints=Endpoints("http://c", {"ghes": "http://g"}))
    with pytest.raises(JenkinsUnavailable, match="cluster backend"):
        tj.facade_for(SimpleNamespace(session=session))  # type: ignore[arg-type]
    assert tj.reset(SimpleNamespace(session=session)) is None  # type: ignore[arg-type]


def test_run_flags_builds_that_did_nothing_or_lacked_a_step(jk: Jenkins, fake: FakeJenkins
                                                            ) -> None:
    from mockyard.testing.jenkins import JenkinsBuildSuspicious

    name = jk.create_branch_job("acme/app", "main", name="app")
    fake.next_console = ("Started by user anonymous\n[Pipeline] Start of Pipeline\n"
                         "[Pipeline] End of Pipeline\nFinished: SUCCESS\n")
    with pytest.raises(JenkinsBuildSuspicious,
                       match="(?s)SUCCESS but .*without running a single step.*"
                             "pipeline-model-definition"):
        jk.run(name)
    assert jk.run(name, check_console=False).result == "SUCCESS"
    fake.next_result = "FAILURE"
    fake.next_console = ("[Pipeline] node\njava.lang.NoSuchMethodError: No such DSL method "
                         "'readJSON' found among steps [echo]\nFinished: FAILURE\n")
    with pytest.raises(JenkinsBuildSuspicious, match="pipeline-utility-steps"):
        jk.run(name, expected_result="FAILURE")  # "expected" failure, but for the wrong reason
    with pytest.raises(JenkinsBuildFailed, match=r"expected SUCCESS \(.*readJSON.*"
                                                 "pipeline-utility-steps"):
        jk.run(name)


def test_waiting_for_a_label_no_node_has(jk: Jenkins, fake: FakeJenkins) -> None:
    from mockyard.testing.jenkins import JenkinsBuildStuck

    name = jk.create_branch_job("acme/app", "main", name="app")
    fake.next_polls = 10**6  # never finishes
    fake.next_console = ("[Pipeline] Start of Pipeline\n[Pipeline] node\n"
                         "Still waiting to schedule task\n"
                         "There are no nodes with the label ‘jenkins-slave’\n")
    with pytest.raises(JenkinsBuildStuck, match=r"(?s)label 'jenkins-slave'.*"
                                                r"`jenkins: \{labels: \[jenkins-slave\]\}`"):
        jk.run(name, timeout=0.5)
    assert jk.builds[-1].number == 1  # its console goes to the failure artifacts
    with pytest.raises(JenkinsBuildStuck, match="jenkins-slave"):
        jk.wait_for_build(name, after=0, timeout=0.5)
    # Jenkins 2.479: the console shows only "[Pipeline] node" for minutes; the node step's
    # queue item says why.
    fake.next_console = "[Pipeline] Start of Pipeline\n[Pipeline] node\n"
    why = "\u2018Jenkins\u2019 doesn\u2019t have label \u2018no-such\u2019"
    n = fake.jobs["app"].next_number  # the build this run starts
    fake.queue_listing = [{"id": 7, "task": {"name": f"part of app #{n}"}, "why": why},
                          {"id": 8, "task": {"name": "part of other #1"}, "why": "x"}]
    with pytest.raises(JenkinsBuildStuck, match="label 'no-such'"):
        jk.run(name, timeout=0.5)
    fake.queue_listing = []
    # A plain timeout stays a timeout.
    fake.next_console = "[Pipeline] node\n[Pipeline] sh\n+ sleep 1000\n"
    from mockyard.jenkins.client import JenkinsTimeout

    with pytest.raises(JenkinsTimeout):
        jk.run(name, timeout=0.5)
    # Waiting in the queue itself (the job's own label).
    fake.queue_polls = 10**6
    fake.queue_why = "There are no nodes with the label ‘gpu’"
    with pytest.raises(JenkinsBuildStuck, match="label 'gpu'"):
        jk.run(name, timeout=0.5)


# -- gaps the CI evaluations hit -----------------------------------------------------------------
def jk_op(script: str) -> str | None:
    from mockyard.jenkins import scripts

    return scripts.op_of(script)


def test_input_proceed_with_parameters_and_abort(jk: Jenkins, fake: FakeJenkins) -> None:
    name = jk.create_branch_job("acme/app", "main", name="app")
    fake.next_polls = 3
    fake.next_inputs = [{"id": "Deploy", "message": "Deploy to production?",
                         "proceedText": "Ship it", "inputs": [{"name": "TICKET"}]}]
    build = jk.start(name)
    assert build.number == 1 and not build.info.finished
    pending = build.wait_for_input(timeout=5)
    assert pending.id == "Deploy" and pending.parameters == ("TICKET",)
    assert pending.proceed_text == "Ship it"
    assert build.proceed({"TICKET": "CHG-1"}) == "Deploy"
    [(iid, action, form)] = fake.jobs["app"].builds[1].answers
    assert (iid, action) == ("Deploy", "submit") and form["proceed"] == "Proceed"
    assert '"name": "TICKET", "value": "CHG-1"' in form["json"]
    assert build.pending_inputs() == []
    assert build.wait(timeout=5).result == "SUCCESS"
    # Abort: by id (case-insensitive), the build ends ABORTED.
    fake.next_inputs = [{"id": "Approve", "message": "ok?", "proceedText": "Proceed"}]
    second = jk.start(name)
    assert second.abort_input("approve") == "Approve"
    assert fake.jobs["app"].builds[2].answers[0][1] == "abort"
    assert second.wait(timeout=5, expected_result="ABORTED").result == "ABORTED"
    fake.next_inputs = []
    third = jk.start(name)
    with pytest.raises(Exception, match="waits for no input"):
        third.proceed()
    fake.next_polls = 1
    with pytest.raises(JenkinsBuildFailed, match="without waiting for input"):
        jk.start(name).wait_for_input(timeout=5)


def test_stages_failed_stage_and_restart(jk: Jenkins, fake: FakeJenkins) -> None:
    name = jk.create_branch_job("acme/app", "main", name="app")
    fake.next_result = "FAILURE"
    fake.next_stages = [
        {"name": "Build", "status": "SUCCESS", "durationMillis": 1200, "startTimeMillis": 5},
        {"name": "Publish", "status": "SUCCESS", "durationMillis": 3,
         "tag": "SKIPPED_FOR_CONDITIONAL"},
        {"name": "Deploy", "status": "FAILED", "durationMillis": 40,
         "error": {"message": "No such DSL method 'lock'"}},
    ]
    with pytest.raises(JenkinsBuildFailed, match="failed in stage 'Deploy'") as e:
        jk.run(name)
    assert e.value.stage == "Deploy" and e.value.build is not None
    build = e.value.build
    stages = build.stages()
    assert [s.name for s in stages] == ["Build", "Publish", "Deploy"]
    assert stages[0].duration_ms == 1200 and not stages[0].skipped
    assert stages[1].skipped and stages[1].tag == "SKIPPED_FOR_CONDITIONAL"
    assert build.stage("Deploy").error == "No such DSL method 'lock'"
    assert build.failed_stage == "Deploy"
    fake.next_result, fake.next_stages = "SUCCESS", []
    again = build.restart_from("Deploy", timeout=5)
    assert again.number == 2 and again.result == "SUCCESS"
    assert "restart-from-stage" in [jk_op(s) for s in fake.scripts]


def test_typed_parameters(jk: Jenkins, fake: FakeJenkins) -> None:
    from mockyard.jenkins.jobs import Param, parse_job_config

    name = jk.create_branch_job("acme/app", "main", name="rel", parameters={
        "REPOSITORY": "acme/hello", "DRY_RUN": False, "BUMP": ["auto", "patch", "minor"],
        "TOKEN": Param.password("s3cret"), "NOTES": Param.text("x", description="notes")})
    cfg = parse_job_config(fake.jobs[name].xml)
    assert cfg.parameter_types == {"REPOSITORY": "string", "DRY_RUN": "boolean",
                                   "BUMP": "choice", "TOKEN": "password", "NOTES": "text"}
    assert cfg.parameters["DRY_RUN"] == "false" and cfg.parameters["BUMP"] == "auto"
    assert "<string>patch</string>" in fake.jobs[name].xml
    jk.run(name, parameters={"DRY_RUN": True, "BUMP": "minor"})
    [post] = fake.posts("buildWithParameters")
    assert b"DRY_RUN=true" in post.content and b"BUMP=minor" in post.content
    with pytest.raises(TypeError, match="Param"):
        Param.of(3)


def test_credentials_env_executors_and_script_errors(jk: Jenkins, fake: FakeJenkins) -> None:
    import base64

    from mockyard.jenkins.scripts import ScriptError, args_of

    jk.create_secret_text("spinnaker-token", "t0k")
    jk.create_secret_file("kubeconfig", "config", b"apiVersion: v1\n")
    jk.create_ssh_key("deploy-key", "deployer", "-----BEGIN OPENSSH PRIVATE KEY-----\n...")
    jk.create_credential("ghes", "u", "p")
    assert sorted(c["id"] for c in jk.credentials()) == [
        "deploy-key", "ghes", "kubeconfig", "spinnaker-token"]
    file_args = args_of(next(s for s in fake.scripts if jk_op(s) == "create-secret-file"))
    assert base64.b64decode(file_args["content"]) == b"apiVersion: v1\n"
    assert jk.delete_credential("ghes") and "ghes" not in jk.created_credentials
    assert jk.set_env(PIPELIB_REGISTRY="registry.acme.test") == {
        "PIPELIB_REGISTRY": "registry.acme.test"}
    assert jk.set_executors(0) == 0 and fake.executors == 0
    jk.cleanup()
    assert fake.credentials == [] and fake.global_env == {}
    # A Groovy error raises instead of coming back as text (relcut: a failed credential
    # set-up went unnoticed).
    with pytest.raises(ScriptError, match="MissingPropertyException"):
        jk.client.script("println(x)")
    assert "MissingPropertyException" in jk.client.script("println(x)", check=False)
    assert jk.client.script("// mockyard-op: list-credentials\n").startswith("some log")


def test_builds_started_elsewhere_are_observed(jk: Jenkins, fake: FakeJenkins,
                                               admin: RecordingAdmin, tmp_path: Path) -> None:
    import time as _time

    name = jk.create_branch_job("acme/app", "main", name="app")
    fake.next_timestamp = 1  # before the facade existed: not this test's
    jk.client.wait_queue(jk.client.trigger(name), interval=0)
    fake.next_timestamp = int(_time.time() * 1000)
    jk.client.wait_queue(jk.client.trigger(name), interval=0)  # e.g. a webhook trigger
    written = jk.write_artifacts(tmp_path)
    assert written == [tmp_path / "jenkins" / "app" / "2.log"]
    assert admin.entity("jenkins/jobs/app/builds/2") is not None
    assert admin.entity("jenkins/jobs/app/builds/1") is None


def test_reset_reapplies_configuration(jk: Jenkins, fake: FakeJenkins) -> None:
    session = SimpleNamespace(endpoints=Endpoints("http://c", {"jenkins": BASE}), admin=None)
    setattr(session, tj._CLIENT_ATTR, jk.client)
    jk.set_executors(0)
    result = tj.reset(SimpleNamespace(session=session, jenkins=jk))  # type: ignore[arg-type]
    assert result is not None and result["reapplied"]["settings"] == "ok"
    assert fake.reapplied == 1 and fake.executors == 2  # the topology's executors again


def test_users_and_authenticated_session() -> None:
    session = SimpleNamespace(endpoints=Endpoints("http://c", {"jenkins": BASE}, info={
        "jenkins": {"auth": {"user": "mockyard", "token": "11" + "a" * 32},
                    "users": {"alice": {"password": "pw", "token": "11" + "b" * 32}}}}),
        admin=None)
    client = tj.session_client(session)  # type: ignore[arg-type]
    assert client._http.auth is not None
    jk = tj.facade_for(SimpleNamespace(session=session))  # type: ignore[arg-type]
    assert jk.user("alice")["password"] == "pw"
    with pytest.raises(KeyError, match="jenkins.security"):
        jk.user("bob")
    alice = jk.as_user("alice")
    assert alice is jk.as_user("alice") and alice.base_url == BASE
    tj.close_session(session)  # type: ignore[arg-type]
