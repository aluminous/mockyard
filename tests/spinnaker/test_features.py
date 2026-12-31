"""Conformance with golden capture 3 (``fixtures/spinnaker/1.25.4/features/``,
``docs/poc-findings/golden-capture-3.md``): limitConcurrent queueing, declared and webhook
triggers, pipeline expected artifacts, runJobManifest, stage timeouts."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from .features import FEATURES, check_finals, echo_types, load, recorded_echo_types, replay
from .harness import Harness, running


@pytest.fixture
def h() -> Iterator[Harness]:
    with running(scale=0.01) as harness:
        yield harness


def setup_case(h: Harness, case: Path) -> None:
    pipeline = load(case / "pipeline.json") if (case / "pipeline.json").exists() else None
    if pipeline is not None:
        h.ensure_app(str(pipeline["application"]))
    if (case / "template.json").exists():
        h.save_template(load(case / "template.json"))


# ------------------------------------------------------------------ limitConcurrent

LIMIT_CASES = sorted(p.name for p in (FEATURES / "limit-concurrent").iterdir() if p.is_dir())


@pytest.mark.parametrize("case", LIMIT_CASES)
def test_limit_concurrent(h: Harness, case: str) -> None:
    folder = FEATURES / "limit-concurrent" / case
    setup_case(h, folder)
    r = replay(h, folder)
    problems = check_finals(r)
    for label, eid in r.labels.items():
        if (folder / f"{label}-echo-events.json").exists():
            got, want = echo_types(h, eid), recorded_echo_types(folder, label)
            if sorted(got) != sorted(want):  # arrival order is not emission order
                problems.append(f"echo {label}: {got}, recorded {want}")
    assert not problems, "\n".join(problems)


def test_absent_limit_concurrent_differs_by_pipeline_kind(h: Harness) -> None:
    """Plain config without the fields: false; v2 templated (template and instance without
    them): limitConcurrent true, keepWaitingPipelines false (both recorded)."""
    plain = load(FEATURES / "limit-concurrent/absent-plain/a-final.json")
    tpl = load(FEATURES / "limit-concurrent/absent-templated/a-final.json")
    assert (plain["limitConcurrent"], tpl["limitConcurrent"]) == (False, True)
    assert tpl["keepWaitingPipelines"] is False


def test_waiting_execution_in_the_state_entity(h: Harness) -> None:
    folder = FEATURES / "limit-concurrent" / "second-trigger-waits"
    setup_case(h, folder)
    pipeline = load(folder / "pipeline.json")
    h.save_pipeline(pipeline)
    app, name = pipeline["application"], pipeline["name"]
    a = h.trigger(app, name, {"type": "manual", "user": "u"})
    from .features import quiet

    quiet(h)
    h.clock.limit = h.clock.now()  # read before StartExecution is handled (shipit F3)
    try:
        b = h.trigger(app, name, {"type": "manual", "user": "u"})
        assert h.emu.store.executions[b].summary()["waiting"]["behind"] == [a]
    finally:
        h.clock.limit = None
    quiet(h)
    summary = h.emu.store.executions[b].summary()
    assert summary["status"] == "NOT_STARTED"
    assert summary["waiting"]["behind"] == [a]
    assert echo_types(h, b) == []
    h.gate.put(f"/pipelines/{a}/cancel")
    h.finish(a)
    quiet(h)
    assert "waiting" not in h.emu.store.executions[b].summary()
    assert h.emu.store.executions[b].status == "RUNNING"


def test_reset_clears_the_queue(h: Harness) -> None:
    folder = FEATURES / "limit-concurrent" / "second-trigger-waits"
    setup_case(h, folder)
    pipeline = load(folder / "pipeline.json")
    h.save_pipeline(pipeline)
    app, name = pipeline["application"], pipeline["name"]
    h.trigger(app, name, {"type": "manual", "user": "u"})
    from .features import quiet

    quiet(h)
    h.trigger(app, name, {"type": "manual", "user": "u"})
    quiet(h)
    assert h.emu.executor.pending
    h.reset()
    assert not h.emu.executor.pending and not h.emu.store.executions
    # the queue starts empty again: a new trigger runs at once
    h.ensure_app(app)
    h.save_pipeline(pipeline)
    c = h.trigger(app, name, {"type": "manual", "user": "u"})
    quiet(h)
    assert h.emu.store.executions[c].status == "RUNNING"


def _start_window(h: Harness, keep: bool, *, cancel_b: bool = False) -> tuple[str, ...]:
    """A runs, B waits; A ends and, while B's start is pending (``timing.start_waiting``),
    C and D are triggered (and, with ``cancel_b``, B is canceled). Emulated time cannot pass
    the window while the test acts."""
    from .features import quiet

    pipeline = {**load(FEATURES / "limit-concurrent/third-trigger-keep-waiting-false/"
                       "pipeline.json"), "keepWaitingPipelines": keep}
    h.ensure_app(pipeline["application"])
    h.save_pipeline(pipeline)
    app, name = pipeline["application"], pipeline["name"]
    a = h.trigger(app, name, {"type": "manual", "user": "u"})
    quiet(h)
    b = h.trigger(app, name, {"type": "manual", "user": "u"})
    quiet(h)
    store = h.emu.store.executions
    h.clock.limit = h.clock.now() + 0.01  # well inside start_waiting (0.2 s)
    try:
        assert h.gate.put(f"/pipelines/{a}/cancel").status_code == 200
        h.wait(lambda: store[a].status == "CANCELED", "A canceled")
        c = h.trigger(app, name, {"type": "manual", "user": "u"})
        d = h.trigger(app, name, {"type": "manual", "user": "u"})
        if cancel_b:
            assert h.gate.put(f"/pipelines/{b}/cancel").status_code == 200
        assert store[b].status in ("NOT_STARTED", "CANCELED")
    finally:
        h.clock.limit = None
    quiet(h)
    return a, b, c, d


@pytest.mark.parametrize("keep", [False, True])
def test_trigger_during_a_pending_start_queues_behind_it(h: Harness, keep: bool) -> None:
    """Orca handles StartExecution messages in the order they were pushed: B's (pushed by
    StartWaitingExecutions when A ended) before C's and D's (pushed at their triggers). So B
    starts and C, D queue behind it (``shouldQueue``: B RUNNING); when B ends, the supersede
    rule of B's ``keepWaitingPipelines`` decides between C and D."""
    a, b, c, d = _start_window(h, keep)
    store = h.emu.store.executions
    assert (store[b].status, store[c].status, store[d].status) == (
        "RUNNING", "NOT_STARTED", "NOT_STARTED")
    assert store[c].summary()["waiting"]["behind"] == [b]
    assert h.gate.put(f"/pipelines/{b}/cancel").status_code == 200
    h.finish(b)
    from .features import quiet

    quiet(h)
    first, other = (c, d) if keep else (d, c)
    assert store[first].status == "RUNNING"
    assert store[other].status == ("NOT_STARTED" if keep else "CANCELED")
    if not keep:
        assert store[other].canceled_by == "spinnaker"


@pytest.mark.parametrize("keep", [False, True])
def test_cancel_of_a_pending_start_hands_the_turn_on(h: Harness, keep: bool) -> None:
    """B canceled while its start is pending: StartExecutionHandler.terminate sends
    StartWaitingExecutions for B, so C/D get the turn by B's ``keepWaitingPipelines``."""
    a, b, c, d = _start_window(h, keep, cancel_b=True)
    store = h.emu.store.executions
    assert store[b].status == "CANCELED" and store[b].start_time is None
    first, other = (c, d) if keep else (d, c)
    assert store[first].status == "RUNNING"
    assert store[other].status == ("NOT_STARTED" if keep else "CANCELED")


# ----------------------------------------------------------------------- triggers

TRIGGERS = FEATURES / "triggers"


def webhook_setup(h: Harness) -> None:
    setup = TRIGGERS / "_webhook-setup"
    h.ensure_app("trigapp")
    for name in ("pipeline-hook-target.json", "pipeline-hook-disabled.json",
                 "pipeline-hook-any.json"):
        h.save_pipeline(h.rewrite(load(setup / name)))
    source = load(setup / "artifact-source.json")
    h.serve_manifests(source["url"], source["content"])


@pytest.mark.parametrize("case", ["manual-declared-triggers-and-notifications",
                                  "manual-no-triggers"])
def test_manual_trigger_of_a_pipeline_declaring_triggers(h: Harness, case: str) -> None:
    folder = TRIGGERS / case
    setup_case(h, folder)
    r = replay(h, folder)
    assert not check_finals(r), "\n".join(check_finals(r))


WEBHOOK_CASES = sorted(p.name for p in TRIGGERS.iterdir() if p.name.startswith("webhook-"))


@pytest.mark.parametrize("case", WEBHOOK_CASES)
def test_webhook(h: Harness, case: str) -> None:
    folder = TRIGGERS / case
    webhook_setup(h)
    meta = load(folder / "_exchanges.json")
    r = replay(h, folder, lists=False)
    answer = r.answers["02-webhook.json"].json()
    assert answer["eventProcessed"] is True and len(answer["eventId"]) == 36
    assert len(r.answers["new"]) == len(meta["newExecutions"])
    problems = check_finals(r)
    for label, eid in r.labels.items():
        got, want = echo_types(h, eid), recorded_echo_types(folder, label)
        if sorted(got) != sorted(want):
            problems.append(f"echo {label}: {got}, recorded {want}")
        trigger = h.gate.get(f"/pipelines/{eid}").json()["trigger"]
        recorded = load(folder / f"{label}-final.json")["trigger"]
        assert list(trigger) == list(recorded), "trigger key order (Java HashMap)"
        assert trigger["eventId"] == answer["eventId"]
    assert not problems, "\n".join(problems)


def test_webhook_bad_types_and_payloads(h: Harness) -> None:
    webhook_setup(h)
    assert h.gate.post("/webhooks/git/github", json={}).status_code == 501  # not emulated
    resp = h.gate.post("/webhooks/webhook/golden-hook", content=b"",
                       headers={"content-type": "application/json"})
    assert resp.status_code == 200 and resp.json()["eventProcessed"] is True
    assert h.gate.post("/webhooks/webhook/golden-hook", content=b"[1]",
                       headers={"content-type": "application/json"}).status_code == 400


def test_trigger_matching_rules() -> None:
    from mockyard.spinnaker.triggers import constraints_match, webhook_matches

    assert constraints_match({"env": "prod"}, {"env": "preprod"})  # a regex search (Java)
    assert not constraints_match({"env": "^prod$"}, {"env": "preprod"})
    assert not constraints_match({"env": None}, {"env": None})
    assert constraints_match({"n": "1"}, {"n": 1}) and constraints_match({"b": "true"},
                                                                         {"b": True})
    pipe = {"triggers": [{"type": "webhook", "enabled": True, "source": "s",
                          "expectedArtifactIds": ["x"]}],
            "expectedArtifacts": [{"id": "x", "matchArtifact": {"type": "docker/image",
                                                                "name": "a/.*"}}]}
    assert not webhook_matches(pipe, "s", {"artifacts": [{"type": "docker/image",
                                                          "name": "b/c"}]})
    assert webhook_matches(pipe, "s", {"artifacts": [{"type": "docker/image",
                                                      "name": "a/c"}]})
    assert not webhook_matches({**pipe, "disabled": True}, "s", {
        "artifacts": [{"type": "docker/image", "name": "a/c"}]})


# --------------------------------------------------------------- expected artifacts

ARTS = FEATURES / "expected-artifacts"


def artifact_setup(h: Harness, *cases: Path) -> dict[str, Any]:
    """The capture's http/file manifest (``source: http-file``) at every commit URL the
    cases name, and the objects that were in the namespace before each case."""
    import re

    import yaml

    from mockyard.spinnaker.deployer import RecordingDeployer

    setup = load(ARTS / "_setup" / "repository-files.json")
    h.ensure_app("refapp")
    text = setup["manifest"].replace("ARTIFACT_SOURCE", "http-file")
    urls = {setup["artifactsUrl"]}
    for case in cases:
        for path in case.glob("*.json"):
            urls |= set(re.findall(r"http://gitea[^\"]*/raw/commit/[0-9a-f]+/manifests/app\.yaml",
                                   path.read_text()))
        before = sorted(case.glob("before-objects-*.yaml"))
        if before and isinstance(h.emu.deployer, RecordingDeployer):
            for path in before:
                doc = yaml.safe_load(path.read_text()) or {}
                for account in ("target-a", "target-b"):
                    h.emu.deployer.seed(account, list(doc.get("items") or []))
    for url in urls:
        h.serve_manifests(url, text)
    return dict(setup)


@pytest.mark.parametrize("case", ["manual-trigger-bound", "use-default-artifact"])
def test_expected_artifacts(h: Harness, case: str) -> None:
    artifact_setup(h, ARTS / case)
    r = replay(h, ARTS / case)
    problems = check_finals(r)
    assert not problems, "\n".join(problems)


def test_use_prior_artifact(h: Harness) -> None:
    artifact_setup(h, ARTS / "use-prior-artifact" / "run-1-with-artifacts")
    first = replay(h, ARTS / "use-prior-artifact" / "run-1-with-artifacts")
    artifact_setup(h, ARTS / "use-prior-artifact" / "run-2-without-artifacts")
    second = replay(h, ARTS / "use-prior-artifact" / "run-2-without-artifacts")
    problems = check_finals(first) + check_finals(second)
    assert not problems, "\n".join(problems)


def test_unmatched_expected_artifact_fails_at_startup(h: Harness) -> None:
    from .conformance import compare_execution, explain

    artifact_setup(h)
    folder = ARTS / "unmatched-no-default"
    pipeline = load(folder / "pipeline.json")
    h.save_pipeline(pipeline)
    resp = h.gate.post(f"/pipelines/{pipeline['application']}/{pipeline['name']}",
                       json=load(folder / "02-trigger-a.json")["request"]["body"])
    recorded = load(folder / "02-trigger-a.json")["response"]
    assert resp.status_code == 400
    assert {k: v for k, v in resp.json().items() if k != "timestamp"} == \
        {k: v for k, v in recorded["body"].items() if k != "timestamp"}
    listed = list(h.emu.store.executions.values())
    assert len(listed) == 1
    rec = load(folder / "03-executions-of-config.json")["response"]["body"][0]
    c = compare_execution(rec, listed[0].to_json())
    assert not c.diffs, explain(c)
    assert echo_types(h, listed[0].id) == []


EXPRS = FEATURES / "artifact-expressions"


@pytest.mark.parametrize("case", ["default-artifact", "match-artifact", "pipeline-stage",
                                  "template", "webhook", "webhook-template"])
def test_artifact_expressions(h: Harness, case: str) -> None:
    from .conformance import compare_execution, explain

    folder = EXPRS / case
    setup_case(h, folder)

    def child_id(body: Any) -> Any:
        """The parent names the child's config by the id it has here."""
        for stage in body.get("stages") or []:
            if stage["type"] == "pipeline":
                [stage["pipeline"]] = [
                    c["id"] for c in h.gate.get("/applications/artexpr/pipelineConfigs").json()
                    if c["name"] == "tpl-child"]
        return body

    # the listing after a refused trigger names an execution the replay cannot map
    r = replay(h, folder, lists=False, transform=child_id)
    if case == "pipeline-stage":
        parent = h.gate.get(f"/pipelines/{r.labels['a']}").json()
        r.labels["child"] = parent["stages"][0]["context"]["executionId"]
        h.finish(r.labels["child"])
    problems = check_finals(r)
    assert set(r.labels) == {p.name.split("-")[0] for p in folder.glob("*-final.json")}
    # a pipeline stage's capture holds the events of parent and child in one file
    groups = [("a", list(r.labels.values()))] if case == "pipeline-stage" else \
        [(label, [eid]) for label, eid in r.labels.items()]
    for label, eids in groups:
        got = [t for eid in eids for t in echo_types(h, eid)]
        # "manual": Echo's own event about a v2 trigger, not emulated
        want = [t for t in recorded_echo_types(folder, label) if t != "manual"]
        if sorted(got) != sorted(want):
            problems.append(f"echo {label}: {got}, recorded {want}")
    if case == "match-artifact":  # b: refused, the expression is no regex
        rec = load(folder / "04-b-executions.json")["response"]["body"][0]
        [refused] = [e for e in h.emu.store.executions.values() if e.id not in r.labels.values()]
        c = compare_execution(rec, refused.to_json())
        if c.diffs:
            problems.append(f"b: {explain(c)}")
    assert not problems, "\n".join(problems)


def test_plan_of_a_template_with_expected_artifacts(h: Harness) -> None:
    from .normalize import compare

    h.save_template(load(EXPRS / "template-plan" / "template.json"))
    ex = load(EXPRS / "template-plan" / "01-plan.json")
    resp = h.gate.post(ex["request"]["path"], json=ex["request"]["body"])
    c = compare(ex["response"]["body"], resp.json())
    assert not c.diffs, c.diffs


@pytest.mark.parametrize("case", ["bake-input-artifact-by-id",
                                  "bake-input-artifact-by-id-from-trigger"])
def test_bake_input_artifact_by_id(h: Harness, case: str, tmp_path: Path) -> None:
    import json
    import re
    import shutil

    from mockyard.spinnaker.config import ArtifactAccount

    from .ghes_helper import ghes_repo
    from .scenarios import RECORDED_REPO

    if shutil.which("git") is None or not (shutil.which("kustomize") or shutil.which("kubectl")):
        pytest.skip("git and kustomize (or kubectl kustomize) needed")
    setup = artifact_setup(h, ARTS / case)
    with ghes_repo(tmp_path, dict(setup["kustomizeFiles"])) as (_, url, sha):
        h.emu.config.accounts.artifacts.append(ArtifactAccount("gitea", "gitrepo"))
        h.emu.config.git_cache = str(tmp_path / "git-cache")

        def to_ghes(body: Any) -> Any:
            text = json.dumps(body).replace(RECORDED_REPO, url).replace(
                h.rewrite(RECORDED_REPO), url)
            return json.loads(re.sub(r'(?<=")[0-9a-f]{40}(?=")', sha, text))

        r = replay(h, ARTS / case, transform=to_ghes)
        problems = check_finals(r, {r"\.(reference|version)$": "the GHES copy's URL and commit",
                                    r"\.stackTrace$": "frames"})
    assert not problems, "\n".join(problems)


# ------------------------------------------------------------------------- runJob

JOBS = FEATURES / "run-job"
JOB_WAIVERS = {
    r"(jobStatus|job_status\]?(\.value)?)\.(pods|createdTime)":
        "pods and times of the capture's real Job (the recording deployer has no pods)",
    r"(outputs\.manifests|resultObjects\[\d+\]\.manifests)\[[^\]]+\]\.(spec|status|metadata\."
    r"(uid|managedFields|resourceVersion|creationTimestamp|generation|labels\.(controller-uid|"
    r"batch\.kubernetes\.io/.*|job-name)))": "server-populated fields of the live Job",
    r"\.stackTrace$": "frames",
}


def job_outcome(account: str, job: dict[str, Any]) -> dict[str, Any]:
    """What the capture's Job containers did: their ``echo`` lines are the log; ``exit N``
    fails the Job; ``ttlSecondsAfterFinished: 0`` deletes it before Orca looks."""
    import shlex

    spec = job.get("spec") or {}
    if spec.get("ttlSecondsAfterFinished") == 0:
        return {"state": "Deleted"}
    script = " ".join((((spec.get("template") or {}).get("spec") or {}).get(
        "containers") or [{}])[0].get("command") or [])
    lines = []
    for part in script.split(";"):
        part = part.strip()
        if part.startswith(("sh -c echo", "echo")):
            lines.append(" ".join(shlex.split(part[part.index("echo") + 5:])))
    failed = any(p.strip().startswith("exit ") and p.strip() != "exit 0"
                 for p in script.split(";"))
    return {"state": "Failed" if failed else "Succeeded", "logs": "\n".join(lines)}


JOB_CASES = sorted(p.name for p in JOBS.iterdir() if p.is_dir())


@pytest.mark.parametrize("case", JOB_CASES)
def test_run_job(case: str) -> None:
    from mockyard.spinnaker.deployer import RecordingDeployer

    deployer = RecordingDeployer(job_outcome=job_outcome,
                                 generate_suffix=lambda: "c945k")  # the recorded name
    with running(scale=0.01, deployer=deployer) as h:
        folder = JOBS / case
        h.ensure_app("refapp")
        r = replay(h, folder)
        problems = check_finals(r, JOB_WAIVERS)
        got = echo_types(h, r.labels["run"])
        if sorted(got) != sorted(recorded_echo_types(folder, "run")):
            problems.append(f"echo: {got}")
    assert not problems, "\n".join(problems)


# ----------------------------------------------------------------------- timeouts

TIMEOUTS = FEATURES / "timeouts"
NOT_REPLAYED = {
    "deploy-manifest-never-ready": "needs a Deployment that never becomes ready: only the "
    "kubectl deployer reads readiness (the recording deployer's objects are stable at once); "
    "the 5 s poll and the overridable 30-minute timeout are unit-tested below",
    "webhook-wait-for-completion": "webhook waitForCompletion is still refused",
    "execution-window-closed": "execution windows are still refused",
}


@pytest.mark.parametrize("case", sorted(p.name for p in TIMEOUTS.iterdir() if p.is_dir()))
def test_stage_timeout(h: Harness, case: str) -> None:
    if case in NOT_REPLAYED:
        pytest.skip(NOT_REPLAYED[case])
    h.ensure_app("refapp")
    r = replay(h, TIMEOUTS / case)
    problems = check_finals(r)
    got = echo_types(h, r.labels["run"])
    if sorted(got) != sorted(recorded_echo_types(TIMEOUTS / case, "run")):
        problems.append(f"echo: {got}")
    assert not problems, "\n".join(problems)


def test_timeout_is_checked_when_the_task_runs_again(h: Harness) -> None:
    """A judgment polled every 15 s with a 20 s timeout fails after 30 s, not 20 s."""
    h.ensure_app("refapp")
    r = replay(h, TIMEOUTS / "manual-judgment")
    stage = r.actual("run")["stages"][0]
    assert stage["context"]["exception"]["details"]["errors"] == [
        "Stage Approve timed out after 30 seconds"]


def test_deploy_stability_wait_takes_the_stage_timeout() -> None:
    """features/timeouts/deploy-manifest-never-ready (45 s timeout, polled every 5 s): the
    stability wait fails with the stage timeout after 49 s; later tasks never start."""
    from mockyard.spinnaker.deployer import KubectlDeployer, RecordingDeployer

    class NeverReady(KubectlDeployer):
        """A cluster whose Deployments never become available."""

        def __init__(self) -> None:
            super().__init__()
            self.inner = RecordingDeployer()

        async def apply(self, account: Any, manifest: dict[str, Any]) -> Any:
            return await self.inner.apply(account, manifest)

        async def list(self, *a: Any) -> Any:
            return await self.inner.list(*a)

        async def exists(self, *a: Any) -> Any:
            return await self.inner.exists(*a)

        async def delete(self, *a: Any, **kw: Any) -> Any:
            return await self.inner.delete(*a, **kw)

        async def get(self, *a: Any) -> Any:
            live = await self.inner.get(*a)
            if live is not None:
                live["status"] = {"observedGeneration": 1, "availableReplicas": 0}
            return live

    rec = load(TIMEOUTS / "deploy-manifest-never-ready" / "run-final.json")
    with running(scale=0.01, deployer=NeverReady()) as h:
        h.ensure_app("refapp")
        r = replay(h, TIMEOUTS / "deploy-manifest-never-ready")
        actual = r.actual("run")
    stage, want = actual["stages"][0], rec["stages"][0]
    assert [(t["name"], t["status"]) for t in stage["tasks"]] == \
        [(t["name"], t["status"]) for t in want["tasks"]]
    # recorded "... timed out after 49 seconds": the first 5 s poll past 45 s; the exact
    # second depends on the earlier tasks' durations (the emulator's are shorter)
    import re

    text = stage["context"]["exception"]["details"]["errors"][0]
    assert re.fullmatch(r"Stage Deploy never ready timed out after (4[6-9]|50) seconds", text)
    assert want["context"]["exception"]["details"]["errors"][0].startswith(text[:40])
    assert actual["status"] == "TERMINAL"


def _unused(*_: Any) -> None:
    return None
