"""Session 2, scenarios 2-3: wait and manualJudgment.

Writes fixtures/spinnaker/1.25.4/stages/wait/<case>/ and stages/manual-judgment/<case>/.
Interactions go through Gate's PATCH /pipelines/{id}/stages/{stageId} (what Deck uses).
Run: uv run python pocs/golden/k_wait_judgment.py [case ...]
"""

from __future__ import annotations

import sys
import time

from cases import params, run_all, run_case, stage, wait, wait_stage_status, webhook
from common import plain_pipeline

W = "stages/wait"
J = "stages/manual-judgment"


def skip_wait(cap, ex: str) -> None:
    st = wait_stage_status(cap, ex, "Long wait")
    time.sleep(3)
    cap.call("stage-before-skip", "GET", f"/pipelines/{ex}", note="execution just before the skip")
    cap.call("skip-remaining-wait", "PATCH", f"/pipelines/{ex}/stages/{st['id']}",
             json_body={"skipRemainingWait": True}, note="what Deck sends for 'Skip remaining wait'")


def judgment(ref: str, name: str, requisite=None, **extra) -> dict:
    fields = {"instructions": "Approve the release of ${parameters.release}?",
              "judgmentInputs": [{"value": "approve"}, {"value": "reject"}],
              "failPipeline": True, "propagateAuthenticationContext": True, "notifications": []}
    fields.update(extra)
    return stage(ref, "manualJudgment", name, requisite, **fields)


def answer(status: str, choice: str | None, stage_name: str = "Approve release", observe: float = 5) -> callable:
    def during(cap, ex: str) -> None:
        st = wait_stage_status(cap, ex, stage_name)
        time.sleep(observe)
        cap.call("while-waiting", "GET", f"/pipelines/{ex}", note="execution while the judgment waits")
        body = {"judgmentStatus": status}
        if choice is not None:
            body["judgmentInput"] = choice
        cap.call(f"judgment-{status}", "PATCH", f"/pipelines/{ex}/stages/{st['id']}", json_body=body,
                 headers={"X-SPINNAKER-USER": "judge@example.invalid"},
                 note="Gate stage update used by Deck's judgment buttons")
    return during


def judged_pipeline(name: str, **extra) -> dict:
    return plain_pipeline(name, [
        judgment("1", "Approve release", **extra),
        stage("2", "evaluateVariables", "Read judgment", ["1"], variables=[
            {"key": "judgment", "value": "${#judgment('Approve release')}"},
            {"key": "judgment_alias", "value": "${#judgement('Approve release')}"},
            {"key": "judgment_stage_status", "value": "${#stage('Approve release').status.toString()}"},
            {"key": "judgment_input_ctx", "value": "${#stage('Approve release').context.judgmentInput}"},
            {"key": "judged_by", "value": "${#stage('Approve release').context.lastModifiedBy}"},
        ]),
        webhook("3", "Notify approved", "/hook/judgment", ["2"],
                payload={"judgment": "${#judgment('Approve release')}"}),
    ], parameterConfig=params("release"))


CASES = {
    "wait-short": lambda: run_case(f"{W}/short", plain_pipeline("wait-short", [wait("1", "Short wait", 3)])),
    "wait-expression": lambda: run_case(f"{W}/expression-wait-time", plain_pipeline("wait-expression", [
        wait("1", "Wait from parameter", "${#toInt(parameters.seconds)}"),
        wait("2", "Wait from string parameter", "${parameters.seconds}", ["1"])],
        parameterConfig=params("seconds")), {"seconds": "2"}),
    "wait-skip": lambda: run_case(f"{W}/skip-remaining-wait", plain_pipeline("wait-skip", [
        wait("1", "Long wait", 300, skipWaitText="Skipping is allowed for the golden capture"),
        wait("2", "After", 1, ["1"])]), during=skip_wait),
    "wait-zero": lambda: run_case(f"{W}/zero-and-missing", plain_pipeline("wait-zero", [
        wait("1", "Zero wait", 0), stage("2", "wait", "No waitTime", ["1"])])),
    "judgment-continue": lambda: run_case(f"{J}/continue", judged_pipeline("mj-continue"),
                                          {"release": "r-mj-1"}, during=answer("continue", "approve")),
    "judgment-stop": lambda: run_case(f"{J}/stop", judged_pipeline("mj-stop"),
                                      {"release": "r-mj-2"}, during=answer("stop", "reject")),
    "judgment-stop-failpipeline-false": lambda: run_case(
        f"{J}/stop-failpipeline-false", judged_pipeline("mj-stop-nofail", failPipeline=False),
        {"release": "r-mj-3"}, during=answer("stop", "reject")),
    "judgment-continue-no-input": lambda: run_case(
        f"{J}/continue-no-inputs", plain_pipeline("mj-no-inputs", [
            stage("1", "manualJudgment", "Approve release", instructions="Plain approval", judgmentInputs=[],
                  failPipeline=True),
            stage("2", "evaluateVariables", "Read judgment", ["1"], variables=[
                {"key": "judgment", "value": "${#judgment('Approve release')}"}])]),
        during=answer("continue", None)),
    "judgment-cancel-while-waiting": lambda: run_case(
        f"{J}/cancel-while-waiting", judged_pipeline("mj-cancel"), {"release": "r-mj-4"},
        during=_cancel_waiting),
}


def _cancel_waiting(cap, ex: str) -> None:
    wait_stage_status(cap, ex, "Approve release")
    time.sleep(5)
    cap.call("cancel", "PUT", f"/pipelines/{ex}/cancel", params={"reason": "golden capture: cancel judgment"})


if __name__ == "__main__":
    run_all(CASES, sys.argv[1:])
