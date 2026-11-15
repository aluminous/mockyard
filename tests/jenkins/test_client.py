"""`mockyard.jenkins`: config XML builders and parsing, the client against a fake Jenkins."""

from __future__ import annotations

import re

import pytest
from fakejenkins import BASE, FakeJenkins

from mockyard.jenkins import scripts
from mockyard.jenkins.client import (
    JenkinsClient,
    JenkinsError,
    QueueItemCancelled,
    artifact_path,
    job_path,
    queue_id_from_location,
)
from mockyard.jenkins.jobs import (
    CPS_SCM,
    BranchJob,
    JobConfigError,
    branch_from_spec,
    inline_pipeline_xml,
    parse_job_config,
)

URL = "http://ghes.acme.test/acme/app.git"


@pytest.fixture
def fake() -> FakeJenkins:
    return FakeJenkins()


@pytest.fixture
def client(fake: FakeJenkins) -> JenkinsClient:
    return JenkinsClient(BASE, transport=fake.transport())


# -- paths -------------------------------------------------------------------------------------
def test_job_paths_are_quoted_per_segment() -> None:
    assert job_path("app-main") == "/job/app-main"
    assert job_path("team/my job") == "/job/team/job/my%20job"
    assert job_path("/a/b%c/") == "/job/a/job/b%25c"
    assert job_path("a/x?y#z") == "/job/a/job/x%3Fy%23z"
    with pytest.raises(ValueError):
        job_path("/")
    assert artifact_path("out/a b.txt") == "out/a%20b.txt"
    assert queue_id_from_location("http://j/queue/item/42/") == 42
    with pytest.raises(JenkinsError):
        queue_id_from_location("http://j/job/x/")


# -- config XML --------------------------------------------------------------------------------
def test_branch_job_xml_round_trip() -> None:
    xml = BranchJob(URL, "release", script_path="ci/Jenkinsfile", credentials_id="ghes",
                    parameters={"GREETING": "hello", "EMPTY": ""}).to_xml()
    assert xml.startswith("<?xml version='1.1'")
    assert "<name>*/release</name>" in xml and CPS_SCM in xml
    cfg = parse_job_config(xml)
    assert cfg.kind == "pipeline" and cfg.from_scm
    assert cfg.repository_url == URL and cfg.branch == "release"
    assert cfg.branch_specs == ("*/release",)
    assert cfg.script_path == "ci/Jenkinsfile" and cfg.lightweight is True
    assert cfg.credentials_ids == ("ghes",)
    assert cfg.parameters == {"GREETING": "hello", "EMPTY": ""}
    assert cfg.to_dict()["branches"] == ["release"]
    plain = parse_job_config(BranchJob(URL, "main", lightweight=False).to_xml())
    assert plain.parameters == {} and plain.credentials_ids == () and plain.lightweight is False


def test_xml_escapes_values() -> None:
    xml = BranchJob("http://h/a&b.git", "main", parameters={"X": "<'\"&>"}).to_xml()
    assert "a&amp;b.git" in xml
    cfg = parse_job_config(xml)
    assert cfg.repository_url == "http://h/a&b.git" and cfg.parameters == {"X": "<'\"&>"}


def test_parse_other_job_kinds() -> None:
    multibranch = """<?xml version='1.1' encoding='UTF-8'?>
<org.jenkinsci.plugins.workflow.multibranch.WorkflowMultiBranchProject plugin="wm">
  <sources class="jenkins.branch.MultiBranchProject$BranchSourceList">
    <data><jenkins.branch.BranchSource>
      <source class="jenkins.plugins.git.GitSCMSource">
        <remote>http://ghes.acme.test/acme/app.git</remote><credentialsId>c1</credentialsId>
      </source>
    </jenkins.branch.BranchSource></data>
  </sources>
  <factory class="org.jenkinsci.plugins.workflow.multibranch.WorkflowBranchProjectFactory">
    <scriptPath>Jenkinsfile</scriptPath>
  </factory>
</org.jenkinsci.plugins.workflow.multibranch.WorkflowMultiBranchProject>"""
    cfg = parse_job_config(multibranch)
    assert cfg.kind == "multibranch" and cfg.repository_urls == (URL,)
    assert cfg.script_path == "Jenkinsfile" and cfg.credentials_ids == ("c1",)
    inline = parse_job_config(inline_pipeline_xml("echo 'hi'", parameters={"A": "1"}))
    assert inline.kind == "pipeline" and not inline.from_scm and inline.parameters == {"A": "1"}
    freestyle = parse_job_config("<project><disabled>true</disabled></project>")
    assert freestyle.kind == "freestyle" and freestyle.disabled
    with pytest.raises(JobConfigError):
        parse_job_config("<project>")
    assert [branch_from_spec(s) for s in ("*/main", "origin/a/b", "refs/heads/x", "abc")] == [
        "main", "a/b", "x", "abc"]


# -- scripts -----------------------------------------------------------------------------------
def test_library_script_encodes_arguments() -> None:
    evil = "x'; Jenkins.get().doSafeExit(null); '"
    text = scripts.configure_library(evil, "http://ghes.acme.test/acme/lib.git",
                                     default_version="main", implicit=True)
    assert scripts.op_of(text) == "configure-library"
    assert evil not in text and "doSafeExit" not in text  # never interpolated into Groovy
    line = next(ln for ln in text.splitlines() if ln.startswith("def ARGS_B64"))
    assert re.fullmatch(r"def ARGS_B64 = '[A-Za-z0-9+/=]+'", line)
    args = scripts.args_of(text)
    assert args["name"] == evil and args["implicit"] is True and args["credentialsId"] == ""
    assert scripts.decode_args(scripts.encode_args({"a": "é"})) == {"a": "é"}
    assert scripts.parse_result("noise\nMOCKYARD-RESULT [1, 2]\n", "x") == [1, 2]
    with pytest.raises(scripts.ScriptError, match="MissingPropertyException"):
        scripts.parse_result("groovy.lang.MissingPropertyException: boom\n", "x")


def test_libraries_and_credentials_through_the_script_console(
        client: JenkinsClient, fake: FakeJenkins) -> None:
    lib = client.configure_library("example", "http://ghes.acme.test/acme/lib.git",
                                   default_version="v1", implicit=True)
    assert lib.name == "example" and lib.default_version == "v1" and lib.implicit
    client.configure_library("example", "http://ghes.acme.test/acme/lib2.git")
    client.configure_library("other", "http://ghes.acme.test/acme/other.git")
    libs = {x.name: x for x in client.libraries()}
    assert set(libs) == {"example", "other"}
    assert libs["example"].repository_url.endswith("lib2.git")  # replaced, not duplicated
    assert client.remove_library("other") and not client.remove_library("other")
    assert client.remove_all_libraries() == ["example"] and client.libraries() == []
    client.create_username_password("ghes", "admin", "ghp_secret")
    assert client.credentials() == [{"id": "ghes", "username": "admin"}]
    assert all("ghp_secret" not in s for s in fake.scripts)  # base64-encoded, not in source
    assert client.remove_credentials(None) == ["ghes"]
    with pytest.raises(scripts.ScriptError):
        client.run_script(scripts.render("unknown", "boom()"))


# -- crumbs ------------------------------------------------------------------------------------
def test_crumb_is_fetched_once_and_refreshed_on_rejection(
        client: JenkinsClient, fake: FakeJenkins) -> None:
    client.create_job("a", BranchJob(URL, "main").to_xml())
    client.create_job("b", BranchJob(URL, "main").to_xml())
    crumb_gets = [r for r in fake.requests if r.url.path == "/crumbIssuer/api/json"]
    assert len(crumb_gets) == 1
    assert all(r.headers["jenkins-crumb"] == "crumb-1" for r in fake.posts("createItem"))
    # The session cookie from the crumb response is sent back (crumbs are session-bound).
    assert "JSESSIONID.x=sess" in fake.posts("createItem")[0].headers.get("cookie", "")
    fake.crumb = "crumb-2"  # e.g. Jenkins restarted
    client.delete_job("a")
    assert len([r for r in fake.requests if r.url.path == "/crumbIssuer/api/json"]) == 2
    assert fake.posts("doDelete")[-1].headers["jenkins-crumb"] == "crumb-2"
    assert "a" not in fake.jobs


def test_no_crumb_issuer_means_no_header() -> None:
    fake = FakeJenkins(csrf=False)
    client = JenkinsClient(BASE, transport=fake.transport())
    assert client.crumb() is None
    client.create_job("a", BranchJob(URL, "main").to_xml())
    assert "jenkins-crumb" not in fake.posts("createItem")[0].headers


# -- jobs --------------------------------------------------------------------------------------
def test_job_tree_create_update_delete(client: JenkinsClient, fake: FakeJenkins) -> None:
    client.create_job("app-main", BranchJob(URL, "main").to_xml())
    fake.jobs["team/nested job"] = fake.jobs["app-main"].__class__(BranchJob(URL, "x").to_xml())
    jobs = client.jobs()
    assert [(j.full_name, j.kind) for j in jobs] == [
        ("app-main", "pipeline"), ("team", "folder"), ("team/nested job", "pipeline")]
    assert [j.full_name for j in client.jobs(recursive=False)] == ["app-main", "team"]
    assert client.inspect("team/nested job").branch == "x"
    assert any(r.url.raw_path == b"/job/team/job/nested%20job/config.xml" for r in fake.requests)
    # createItem in a folder goes to the folder's URL; an existing job is updated.
    client.create_job("team/second", BranchJob(URL, "y").to_xml())
    assert fake.posts("/job/team/createItem")[0].url.params["name"] == "second"
    client.create_job("app-main", BranchJob(URL, "release").to_xml())
    assert client.inspect("app-main").branch == "release"
    with pytest.raises(JenkinsError, match="already exists"):
        client.create_job("app-main", BranchJob(URL, "main").to_xml(), update=False)
    assert client.delete_job("app-main") and not client.delete_job("app-main")
    assert client.job("app-main") is None and not client.exists("nope")


# -- builds ------------------------------------------------------------------------------------
def test_trigger_queue_build_console_artifacts(client: JenkinsClient, fake: FakeJenkins) -> None:
    client.create_job("plain", BranchJob(URL, "main").to_xml())
    client.create_job("param", BranchJob(URL, "main", parameters={"GREETING": "hi"}).to_xml())
    assert client.latest_build_number("plain") is None
    fake.queue_polls = 2
    fake.next_artifacts = {"out/a b.txt": b"artifact\n"}
    fake.next_console = "Checking out Revision abc\nFinished: SUCCESS\n"
    qid = client.trigger("plain")
    assert fake.posts("/job/plain/build") and not fake.posts("/job/plain/buildWithParameters")
    number = client.wait_queue(qid, interval=0)
    info = client.wait_build("plain", number, interval=0)
    assert info.finished and info.result == "SUCCESS" and info.number == 1
    assert info.causes == ("Started by user anonymous",) and info.revisions == ("0" * 40,)
    assert info.remote_urls == (URL,) and info.duration_ms == 1234
    assert client.console("plain", 1).startswith("Checking out Revision abc")
    assert info.artifacts == ("out/a b.txt",)
    assert client.artifact("plain", 1, "out/a b.txt") == b"artifact\n"
    assert any(r.url.raw_path == b"/job/plain/1/artifact/out/a%20b.txt" for r in fake.requests)
    assert client.latest_build_number("plain") == 1 and client.build_numbers("plain") == [1]
    # A parameterized job: with values, and with none (its defaults).
    client.wait_queue(client.trigger("param", {"GREETING": "yo"}), interval=0)
    assert fake.posts("buildWithParameters")[-1].content == b"GREETING=yo"
    client.trigger("param")
    assert fake.posts("buildWithParameters")[-1].content == b""
    with pytest.raises(JenkinsError, match="no parameter"):
        client.trigger("param", {"OTHER": "x"})
    with pytest.raises(JenkinsError, match="declares no parameters"):
        client.trigger("plain", {"GREETING": "x"})


def test_cancelled_queue_item(client: JenkinsClient, fake: FakeJenkins) -> None:
    client.create_job("plain", BranchJob(URL, "main").to_xml())
    fake.cancel_next = True
    qid = client.trigger("plain")
    with pytest.raises(QueueItemCancelled, match=f"queue item {qid} was cancelled"):
        client.wait_queue(qid, interval=0)
    qid = client.trigger("plain")
    client.cancel_queue_item(qid)
    with pytest.raises(QueueItemCancelled):
        client.wait_queue(qid, interval=0)


def test_baseline_and_health(client: JenkinsClient, fake: FakeJenkins) -> None:
    client.create_job("a", BranchJob(URL, "main").to_xml())
    client.configure_library("example", URL)
    client.create_username_password("c", "u", "p")
    removed = client.baseline()
    assert removed["jobs"] == ["a"] and removed["libraries"] == ["example"]
    assert removed["credentials"] == ["c"]
    assert client.jobs() == [] and client.libraries() == []
    assert client.info()["mode"] == "NORMAL" and client.version() == "2.426.1"
    assert client.failed_plugins() == []
