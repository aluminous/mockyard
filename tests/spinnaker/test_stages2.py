"""Unit tests for the session-2 stage support: synthetic stages (checkPreconditions), the
status combinations of preconditions, wait timing and skipping through
``PATCH /pipelines/{id}/stages/{stageId}``, and the compatibility report."""

from __future__ import annotations

from typing import Any

import pytest

from mockyard.spinnaker.compat import check_document
from mockyard.spinnaker.executor import Executor
from mockyard.spinnaker.expressions import Expressions, precondition_result, precondition_source
from mockyard.spinnaker.stages import builtin_registry
from mockyard.spinnaker.timing import Timing

from .harness import Harness, running
from .test_units import run_plain, statuses, wait_stage


@pytest.fixture
def h() -> Any:
    with running(scale=0.01) as harness:
        yield harness


def check(ref: str, name: str, pres: list[dict[str, Any]], after: list[str] | None = None,
          **kw: Any) -> dict[str, Any]:
    return {"refId": ref, "requisiteStageRefIds": after or [], "type": "checkPreconditions",
            "name": name, "preconditions": pres, **kw}


def expr(text: Any, **kw: Any) -> dict[str, Any]:
    return {"type": "expression", "context": {"expression": text, "failureMessage": "no"}, **kw}


# ------------------------------------------------------------------ synthetic stages


def test_children_are_planned_before_the_parent(h: Harness) -> None:
    ex = run_plain(h, "pre", [check("1", "Gate", [expr("true"), expr("1 == 1")],
                                    notifications=[]),
                              wait_stage("2", "After", ["1"])])
    refs = [s["refId"] for s in ex["stages"]]
    assert refs == ["1<1", "1<2", "1", "2"]
    parent = ex["stages"][2]
    for child in ex["stages"][:2]:
        assert child["name"] == "Check precondition (expression)"
        assert child["syntheticStageOwner"] == "STAGE_BEFORE"
        assert child["parentStageId"] == parent["id"]
        assert child["requisiteStageRefIds"] == []
        assert [t["name"] for t in child["tasks"]] == ["checkPrecondition"]
        assert child["context"]["type"] == "checkPreconditions"
        assert child["context"]["notifications"] == []  # copied from the parent
        assert child["startTime"] >= parent["startTime"]
        assert list(child)[-3:] == ["syntheticStageOwner", "parentStageId",
                                    "requisiteStageRefIds"]
    assert parent["tasks"] == [] and "syntheticStageOwner" not in parent
    assert parent["context"] == {"preconditions": [expr("true"), expr("1 == 1")],
                                 "notifications": []}
    assert parent["endTime"] >= max(c["endTime"] for c in ex["stages"][:2])
    assert statuses(ex) == {"1<1": "SUCCEEDED", "1<2": "SUCCEEDED", "1": "SUCCEEDED",
                            "2": "SUCCEEDED"}


def test_children_in_echo_events_and_stage_lookups(h: Harness) -> None:
    ex = run_plain(h, "pre-echo", [
        check("1", "Gate", [expr("true")]),
        {"refId": "2", "requisiteStageRefIds": ["1"], "type": "evaluateVariables",
         "name": "Read", "variables": [
             {"key": "parent", "value": "${#stage('Gate').status.toString()}"},
             {"key": "child", "value": "${#stage('Check precondition (expression)')"
                                       ".context.context.expressionResult}"},
             {"key": "owner", "value": "${#stage('Check precondition (expression)')"
                                       ".parentStageId == #stage('Gate').id}"}]}])
    out = next(s for s in ex["stages"] if s["refId"] == "2")["outputs"]
    assert out == {"parent": "SUCCEEDED", "child": "true", "owner": True}
    events = h.gate.get("/__spinnaker/echo", params={"execution": ex["id"]}).json()
    plain = [(d["type"], d["stage"], d["task"]) for d in events["deliveries"]
             if d["endpoint"].endswith("/echo/plain/")]
    child = "Check precondition (expression)"
    want = [("orca:stage:starting", "Gate", None), ("orca:stage:starting", child, None),
            ("orca:task:starting", child, "checkPrecondition"),
            ("orca:task:complete", child, "checkPrecondition"),
            ("orca:stage:complete", child, None), ("orca:stage:complete", "Gate", None)]
    assert [p for p in plain if p[1] in ("Gate", child)] == want
    bodies = [r["bodyJson"] for r in h.sink.requests if r["path"] == "/echo/plain/"
              and r["bodyJson"]["content"].get("name") == child]
    assert bodies and all(b["content"]["isSynthetic"] is True for b in bodies)


def test_parent_completion_waits_for_continue_parent_retry() -> None:
    timing = Timing()
    ex = Executor.__new__(Executor)
    ex.timing = timing
    # children done together: the first check (0.1 s later) finds all complete
    assert ex._continue_parent_time([10.0, 10.0, 10.05]) == pytest.approx(10.1)
    # the first check finds a sibling still running: re-queued 5 s, later checks dropped
    assert ex._continue_parent_time([10.0, 10.0, 10.2]) == pytest.approx(15.1)
    # a sibling still running after the retry: another 5 s
    assert ex._continue_parent_time([10.0, 16.0]) == pytest.approx(20.1)


@pytest.mark.parametrize(("pre_kw", "stage_kw", "want_child", "want_parent", "want_exec",
                          "downstream"), [
    ({}, {}, "TERMINAL", "TERMINAL", "TERMINAL", "NOT_STARTED"),
    ({"failPipeline": True}, {}, "TERMINAL", "TERMINAL", "TERMINAL", "NOT_STARTED"),
    ({"failPipeline": False}, {}, "STOPPED", "STOPPED", "SUCCEEDED", "NOT_STARTED"),
    ({"failPipeline": False, "continuePipeline": True}, {}, "FAILED_CONTINUE",
     "FAILED_CONTINUE", "SUCCEEDED", "SUCCEEDED"),
    ({"failPipeline": False, "completeOtherBranchesThenFail": True}, {}, "STOPPED", "STOPPED",
     "TERMINAL", "NOT_STARTED"),
    ({"failPipeline": True}, {"failPipeline": False, "continuePipeline": True},
     "FAILED_CONTINUE", "FAILED_CONTINUE", "SUCCEEDED", "SUCCEEDED"),
    ({"failPipeline": True}, {"failPipeline": False, "completeOtherBranchesThenFail": True},
     "TERMINAL", "STOPPED", "TERMINAL", "NOT_STARTED"),
])
def test_status_combinations(h: Harness, pre_kw: dict[str, Any], stage_kw: dict[str, Any],
                             want_child: str, want_parent: str, want_exec: str,
                             downstream: str) -> None:
    """check-preconditions: expression-fail-*, precondition-continue-pipeline,
    complete-other-branches-then-fail, stage-level-failure-flags."""
    ex = run_plain(h, "combo", [check("1", "Gate", [expr("parameters.go == 'yes'", **pre_kw)],
                                      **stage_kw),
                                wait_stage("2", "Branch", waitTime=3),
                                wait_stage("3", "After", ["1"])], params={"go": "no"})
    st = statuses(ex)
    assert (st["1<1"], st["1"], ex["status"], st["3"]) == (want_child, want_parent, want_exec,
                                                           downstream)
    # the parallel branch: canceled only when the gate failed the pipeline at once
    assert st["2"] == ("CANCELED" if want_parent == "TERMINAL" else "SUCCEEDED")
    child = ex["stages"][0]
    assert child["context"]["context"]["expressionResult"] == "false"
    assert "exception" not in child["context"]  # a plain false carries no error text


def test_several_preconditions_one_fails(h: Harness) -> None:
    ex = run_plain(h, "several", [check("1", "Gate", [expr("true"), expr("false"),
                                                      expr("'TRUE'")])])
    assert statuses(ex) == {"1<1": "SUCCEEDED", "1<2": "TERMINAL", "1<3": "SUCCEEDED",
                            "1": "TERMINAL"}
    assert ex["status"] == "TERMINAL"


def test_stage_enabled_false_plans_no_children(h: Harness) -> None:
    ex = run_plain(h, "disabled", [check("1", "Gate", [expr("false")], stageEnabled={
        "type": "expression", "expression": "parameters.go == 'run'"}),
        wait_stage("2", "After", ["1"])], params={"go": "no"})
    assert [s["refId"] for s in ex["stages"]] == ["1", "2"]
    assert statuses(ex) == {"1": "SKIPPED", "2": "SUCCEEDED"}
    # text without ${} is evaluated but stays as written
    assert ex["stages"][0]["context"]["stageEnabled"]["expression"] == "parameters.go == 'run'"


def test_expression_results_and_errors(h: Harness) -> None:
    pres = {"a": "${parameters.go == 'yes'}", "b": "undefinedThing.foo", "c": "{'a': 1}",
            "d": "", "e": "null"}
    ex = run_plain(h, "results", [check(str(i + 1), k, [expr(v, failPipeline=False)])
                                  for i, (k, v) in enumerate(pres.items())],
                   params={"go": "yes"})
    child = {s["refId"].split("<")[0]: s for s in ex["stages"] if "<" in s["refId"]}
    assert child["1"]["context"]["context"] == {"expression": True, "failureMessage": "no",
                                                "expressionResult": "true"}
    assert child["1"]["status"] == "SUCCEEDED"
    b = child["2"]["context"]
    assert b["context"]["expressionResult"] == "undefinedThing.foo"
    assert b["exception"]["details"] == {
        "error": "Failed Expression Evaluation",
        "errors": ["Failed to evaluate [expression] EL1007E: Property or field 'foo' cannot "
                   "be found on null"]}
    assert list(b["expressionEvaluationSummary"]) == ["undefinedThing.foo"]
    assert child["3"]["context"]["context"]["expressionResult"] == "{a=1}"
    assert child["4"]["context"]["exception"]["details"]["errors"] == [
        "Failed to evaluate [expression] Expression [{}] @0: No expression defined within "
        "delimiter '{}' at character 0"]
    assert child["5"]["context"]["context"]["expressionResult"] == "null"
    assert all(child[r]["status"] == "STOPPED" for r in "2345")


def test_precondition_helpers() -> None:
    assert precondition_source(True) == "${true}"
    assert precondition_source("a == b") == "${a == b}"
    assert precondition_result("${undefinedThing}") == "undefinedThing"
    assert precondition_result({"a": 1}) == "{a=1}"
    assert precondition_result([True]) == "[true]"
    assert precondition_result(1) == "1"


def test_stage_status_precondition(h: Harness) -> None:
    ex = run_plain(h, "ss", [
        wait_stage("1", "Wait first"),
        check("2", "ok", [{"type": "stageStatus", "context": {
            "stageName": "Wait first", "stageStatus": "SUCCEEDED"}}], ["1"]),
        check("3", "bad", [{"type": "stageStatus", "failPipeline": False, "context": {
            "stageName": "Wait first", "stageStatus": "TERMINAL"}}], ["1"]),
        check("4", "unknown", [{"type": "stageStatus", "failPipeline": False, "context": {
            "stageName": "Nope", "stageStatus": "SUCCEEDED"}}], ["1"])])
    st = statuses(ex)
    assert (st["2"], st["3"], st["4"]) == ("SUCCEEDED", "STOPPED", "STOPPED")
    by = {s["refId"]: s for s in ex["stages"]}
    assert by["2<1"]["name"] == "Check precondition (stageStatus)"
    assert by["2<1"]["tasks"][0]["implementingClass"].endswith("StageStatusPreconditionTask")
    assert by["3<1"]["context"]["exception"]["details"]["errors"] == [
        "The status of stage Wait first was asserted to be TERMINAL, but was actually "
        "SUCCEEDED"]
    assert by["4<1"]["context"]["exception"]["exceptionType"] == "ConfigurationException"


def test_cancel_while_children_run(h: Harness) -> None:
    h.ensure_app()
    h.save_pipeline({"application": "refapp", "name": "cc", "stages": [
        check("1", "Gate", [expr("true")]), wait_stage("2", "Long", waitTime=600)]})
    h.clock.limit = h.clock.now() + 50
    eid = h.trigger("refapp", "cc", {"type": "manual", "user": "u", "parameters": {}})
    h.wait(lambda: any(s["refId"] == "2" and s["status"] == "RUNNING"
                       for s in h.gate.get(f"/pipelines/{eid}").json()["stages"]), "running")
    assert h.gate.put(f"/pipelines/{eid}/cancel").status_code == 200
    h.clock.limit = None
    ex = h.finish(eid)
    st = statuses(ex)
    assert (ex["status"], st["1"], st["2"]) == ("CANCELED", "CANCELED", "CANCELED")
    assert st["1<1"] in ("NOT_STARTED", "CANCELED")


# ------------------------------------------------------------------ wait and PATCH


def test_wait_polls_and_missing_wait_time(h: Harness) -> None:
    ex = run_plain(h, "w", [wait_stage("1", "none", waitTime=None),
                            wait_stage("2", "zero", ["1"], waitTime=0),
                            wait_stage("3", "expr", ["2"], waitTime="${parameters.s}")],
                   params={"s": "2"})
    assert ex["status"] == "SUCCEEDED"
    by = {s["refId"]: s for s in ex["stages"]}
    assert by["3"]["context"] == {"waitTime": "2"} and by["3"]["outputs"] == {}


def test_patch_skips_remaining_wait(h: Harness) -> None:
    h.ensure_app()
    h.save_pipeline({"application": "refapp", "name": "skip", "stages": [
        wait_stage("1", "Long", waitTime=300, skipWaitText="ok"),
        wait_stage("2", "After", ["1"])]})
    start = h.clock.now()
    h.clock.limit = start + 10
    eid = h.trigger("refapp", "skip", {"type": "manual", "user": "u", "parameters": {}})
    h.wait(lambda: h.clock.now() >= start + 9, "ten seconds into the wait")
    sid = h.gate.get(f"/pipelines/{eid}").json()["stages"][0]["id"]
    resp = h.gate.patch(f"/pipelines/{eid}/stages/{sid}", json={"skipRemainingWait": True},
                        headers={"X-SPINNAKER-USER": "someone"})
    assert resp.status_code == 200
    stage = resp.json()["stages"][0]
    assert stage["status"] == "RUNNING"
    assert list(stage["context"])[-2:] == ["skipRemainingWait", "lastModifiedBy"]
    assert stage["context"]["lastModifiedBy"] == "anonymous"
    assert set(stage["lastModified"]) == {"user", "allowedAccounts", "lastModifiedTime"}
    assert list(stage)[-1] == "lastModified"
    h.clock.limit = None
    ex = h.finish(eid)
    assert ex["status"] == "SUCCEEDED"
    assert h.clock.now() < start + 30  # not the 300 s
    # unknown stage: the execution unchanged; unknown execution: 404
    assert h.gate.patch(f"/pipelines/{eid}/stages/nope", json={"a": 1}).status_code == 200
    assert h.gate.patch("/pipelines/nope/stages/x", json={"a": 1}).status_code == 404
    assert h.gate.patch(f"/pipelines/{eid}/stages/{sid}", content=b"[").status_code == 400


# ------------------------------------------------------------------ compatibility report


def _report(stages: list[dict[str, Any]]) -> Any:
    doc = {"schema": "v2", "id": "t", "metadata": {"name": "t"}, "variables": [],
           "pipeline": {"stages": stages}}
    return check_document(doc, builtin_registry(), Expressions())


def test_check_preconditions_supported() -> None:
    report = _report([check("1", "Gate", [expr("parameters.x == 'y'"),
                                          {"type": "stageStatus", "context": {
                                              "stageName": "a", "stageStatus": "SUCCEEDED"}}]),
                      wait_stage("2", "W", ["1"], skipWaitText="x")])
    assert report.supported, report.text()
    assert {e["expression"] for e in report.expressions} == {"${parameters.x == 'y'}"}


def test_check_precondition_expression_checked() -> None:
    report = _report([check("1", "Gate", [expr("T(java.util.UUID).randomUUID() != null")])])
    assert not report.supported
    assert any("UUID" in u for u in report.to_json()["unsupported"])


def test_check_cluster_size_unsupported() -> None:
    report = _report([check("1", "Gate", [{"type": "clusterSize", "context": {}}])])
    assert not report.supported
    assert any("clusterSize" in u and "Clouddriver" in u for u in report.to_json()["unsupported"])


def test_bake_refusals() -> None:
    report = _report([{"refId": "1", "type": "bakeManifest", "name": "b",
                       "templateRenderer": "HELM3", "inputArtifact": {"artifact": {
                           "type": "http/file"}}}])
    text = "\n".join(report.to_json()["unsupported"])
    assert "HELM3" in text and "git/repo" in text and "kustomizeFilePath" in text


def test_manifest_operations_supported_and_refusals() -> None:
    ok = _report([
        {"refId": "1", "type": "patchManifest", "name": "p", "account": "a",
         "manifestName": "deployment x", "location": "n", "mode": "static",
         "source": "text", "patchBody": [{}], "options": {"mergeStrategy": "json"}},
        {"refId": "2", "type": "deleteManifest", "name": "d", "account": "a", "mode": "label",
         "kinds": ["configMap"], "labelSelectors": {"selectors": []}, "location": "n",
         "options": {"cascading": True}},
        {"refId": "3", "type": "findArtifactsFromResource", "name": "f", "account": "a",
         "mode": "dynamic", "cluster": "configMap c", "criteria": "newest",
         "kind": "configMap", "location": "n"}])
    assert ok.supported, ok.text()
    bad = _report([
        {"refId": "1", "type": "patchManifest", "name": "p", "options": {
            "mergeStrategy": "apply"}},
        {"refId": "2", "type": "deleteManifest", "name": "d", "mode": "dynamic",
         "criteria": "largest"}])
    text = "\n".join(bad.to_json()["unsupported"])
    for needle in ("mergeStrategy 'apply'", "criteria 'largest'"):
        assert needle in text, needle


def test_facade_skip_wait(h: Harness) -> None:
    from mockyard.testing.facades import Spinnaker

    spin = Spinnaker(h.url)
    h.ensure_app()
    h.save_pipeline({"application": "refapp", "name": "fskip", "stages": [
        wait_stage("1", "Long", waitTime=300)]})
    h.clock.limit = h.clock.now() + 5
    eid = h.trigger("refapp", "fskip", {"type": "manual", "user": "u", "parameters": {}})
    h.wait(lambda: spin.execution(eid).stage("Long")["status"] == "RUNNING", "running")
    ex = spin.skip_wait(eid, "Long")
    assert ex.stage("Long")["context"]["skipRemainingWait"] is True
    h.clock.limit = None
    assert spin.execution(eid).wait(timeout=30).status == "SUCCEEDED"


# ------------------------------------------------------------------ manualJudgment


def judgment_pipeline(h: Harness, name: str, **kw: Any) -> None:
    h.ensure_app()
    h.save_pipeline({"application": "refapp", "name": name, "parameterConfig": [
        {"name": "release", "default": "r0"}], "stages": [
        {"refId": "1", "requisiteStageRefIds": [], "type": "manualJudgment",
         "name": "Approve", "instructions": "Release ${parameters.release}?",
         "judgmentInputs": [{"value": "approve"}, {"value": "reject"}], **kw},
        {"refId": "2", "requisiteStageRefIds": ["1"], "type": "evaluateVariables",
         "name": "Read", "variables": [{"key": "j", "value": "${#judgment('Approve')}"}]}]})


@pytest.mark.parametrize(("status", "kw", "want"), [
    ("continue", {}, ("SUCCEEDED", "SUCCEEDED", "SUCCEEDED")),
    ("stop", {}, ("TERMINAL", "TERMINAL", "NOT_STARTED")),
    ("stop", {"failPipeline": False}, ("SUCCEEDED", "STOPPED", "NOT_STARTED")),
])
def test_judgment_through_facade(h: Harness, status: str, kw: dict[str, Any],
                                 want: tuple[str, str, str]) -> None:
    from mockyard.testing.facades import Spinnaker

    spin = Spinnaker(h.url)
    judgment_pipeline(h, f"mj-{status}-{len(kw)}", **kw)
    eid = h.trigger("refapp", f"mj-{status}-{len(kw)}", {"type": "manual", "user": "u",
                                                        "parameters": {"release": "r9"}})
    waiting = spin.wait_for_judgment(eid, "Approve")
    assert waiting["context"]["instructions"] == "Release r9?"
    assert waiting["tasks"][0]["name"] == "waitForJudgment"
    # the state entity says who waits for what
    state = h.emu.store.executions[eid].summary()
    assert state["waitingForJudgment"][0]["stage"] == "Approve"
    assert state["waitingForJudgment"][0]["judgmentInputs"] == ["approve", "reject"]
    ex = spin.judge(eid, "Approve", status, input="approve" if status == "continue"
                    else "reject")
    assert ex.stage("Approve")["context"]["judgmentStatus"] == status
    ex = h.finish(eid)
    st = statuses(ex)
    assert (ex["status"], st["1"], st["2"]) == want
    assert h.emu.store.executions[eid].summary()["waitingForJudgment"] == []
    if status == "continue":
        assert ex["stages"][1]["outputs"] == {"j": "approve"}
    with pytest.raises(ValueError):
        spin.judge(eid, "Approve", "maybe")


def test_judgment_compat_supported() -> None:
    report = _report([{"refId": "1", "type": "manualJudgment", "name": "J",
                       "instructions": "ok?", "judgmentInputs": [{"value": "a"}],
                       "propagateAuthenticationContext": True}])
    assert report.supported, report.text()


def test_pipeline_and_bake_supported() -> None:
    report = _report([
        {"refId": "1", "type": "bakeManifest", "name": "b", "templateRenderer": "KUSTOMIZE",
         "kustomizeFilePath": "k/kustomization.yaml", "outputName": "o",
         "inputArtifact": {"account": "g", "artifact": {"type": "git/repo", "reference": "u",
                                                        "version": "v"}},
         "expectedArtifacts": [{"id": "o-id", "matchArtifact": {"type": "embedded/base64",
                                                                 "name": "o"}}]},
        {"refId": "2", "type": "deployManifest", "name": "d", "requisiteStageRefIds": ["1"],
         "source": "artifact", "manifestArtifactId": "o-id",
         "manifestArtifactAccount": "embedded-artifact", "account": "a"},
        {"refId": "3", "type": "pipeline", "name": "p", "application": "app",
         "pipeline": "id", "pipelineParameters": {"a": "b"}, "waitForCompletion": True}])
    assert report.supported, report.text()
    assert not _report([{"refId": "1", "type": "pipeline", "name": "p"}]).supported


def test_reset_cancels_parent_and_child(h: Harness) -> None:
    h.ensure_app()
    child = h.save_pipeline({"application": "refapp", "name": "kid", "stages": [
        wait_stage("1", "Long", waitTime=600)]})
    h.save_pipeline({"application": "refapp", "name": "parent", "stages": [
        {"refId": "1", "requisiteStageRefIds": [], "type": "pipeline", "name": "Run child",
         "application": "refapp", "pipeline": child["id"], "pipelineParameters": {},
         "waitForCompletion": True}]})
    h.clock.limit = h.clock.now() + 30
    eid = h.trigger("refapp", "parent", {"type": "manual", "user": "u", "parameters": {}})
    h.wait(lambda: h.gate.get(f"/pipelines/{eid}").json()["stages"][0]["context"].get(
        "executionId"), "child started")
    cid = h.gate.get(f"/pipelines/{eid}").json()["stages"][0]["context"]["executionId"]
    child_ex = h.emu.store.executions[cid]
    parent_ex = h.emu.store.executions[eid]
    h.clock.limit = None
    h.reset()
    assert parent_ex.status == "CANCELED" and child_ex.status == "CANCELED"
    assert h.emu.executor.runs == {}
