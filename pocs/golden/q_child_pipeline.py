"""Session 2, scenario 8: the `pipeline` stage (parent runs a child pipeline).

Each case saves the child first (its Front50 id is the stage's `pipeline` field), runs the
parent, and also records the child execution (child-final.json, child-polling.json,
child-echo-events.json) and GET /applications/{app}/pipelines afterwards.
Writes fixtures/spinnaker/1.25.4/stages/pipeline/<case>/.
Run: uv run python pocs/golden/q_child_pipeline.py [case ...]
"""

from __future__ import annotations

import sys
import time

import common
from cases import params, run_all, stage, wait, wait_stage_status, webhook
from common import APP, manual_trigger, plain_pipeline
from lib import session

C = "stages/pipeline"


def child(name: str, fail: bool, seconds: int = 3) -> dict:
    stages = [
        stage("1", "evaluateVariables", "Child reads parameters", variables=[
            {"key": "child_param", "value": "${parameters.release}"},
            {"key": "child_trigger_type", "value": "${trigger.type}"},
            {"key": "child_parent_id", "value": "${trigger.parentExecution.id}"},
            {"key": "child_parent_stage", "value": "${trigger.parentPipelineStageId}"}]),
        wait("2", "Child wait", seconds, ["1"]),
    ]
    if fail:
        stages.append(webhook("3", "Child failing webhook", "/hook/status/404/child", ["2"]))
    return plain_pipeline(name, stages, parameterConfig=params("release", "unused"))


def parent_stage(ref: str, child_id: str, requisite=None, **extra) -> dict:
    fields = {"application": APP, "pipeline": child_id, "pipelineParameters": {"release": "${parameters.release}-child",
                                                                              "unused": "static"},
              "waitForCompletion": True, "failPipeline": True}
    fields.update(extra)
    return stage(ref, "pipeline", "Run child", requisite, **fields)


def run(case: str, child_fail: bool, stage_extra: dict | None = None, cancel: bool = False,
        child_seconds: int = 3) -> None:
    folder = f"{C}/{case}"
    with session(folder) as cap:
        common.ensure_app(cap)
        kid = child(f"child-{case}", child_fail, child_seconds)
        cap.save("child-pipeline.json", kid)
        kid_cfg = common.save_and_wait(cap, kid, record="save-child")
        parent = plain_pipeline(f"parent-{case}", [
            parent_stage("1", kid_cfg["id"], **(stage_extra or {})),
            stage("2", "evaluateVariables", "Parent reads child", ["1"], variables=[
                {"key": "child_execution_id", "value": "${#stage('Run child').context.executionId}"},
                {"key": "child_execution_name", "value": "${#stage('Run child').context.executionName}"},
                {"key": "child_status", "value": "${#stage('Run child').context.status}"},
                {"key": "child_outputs", "value": "${#stage('Run child').outputs}"}]),
        ], parameterConfig=params("release"))
        cap.save("pipeline.json", parent)
        common.save_and_wait(cap, parent, record="save-parent")
        seq = cap.sink_seq()
        ex = cap.trigger(APP, parent["name"], manual_trigger(release=f"r-{case}"), record="trigger")
        if cancel:
            wait_stage_status(cap, ex, "Run child")
            time.sleep(8)
            cap.call("cancel-parent", "PUT", f"/pipelines/{ex}/cancel", params={"reason": "golden capture: cancel parent"})
        final = cap.poll(ex, name="run")
        st = next(s for s in final["stages"] if s["type"] == "pipeline")
        child_id = st["context"].get("executionId")
        if child_id:
            cap.poll(child_id, name="child", timeout=600)
            cap.echo_events(child_id, seq, "child")
        time.sleep(3)
        cap.echo_events(ex, seq, "run")
        cap.hook_requests(seq, "run")
        cap.call("executions-list", "GET", f"/applications/{APP}/pipelines", params={"limit": 2, "expand": "false"},
                 note="parent and child as listed by Gate (2 most recent per pipeline config)")
        cap.finish(extra={"execution": ex, "child": child_id, "status": final.get("status")})


CASES = {
    "child-success-wait": lambda: run("child-success-wait", False),
    "child-success-no-wait": lambda: run("child-success-no-wait", False, {"waitForCompletion": False}, child_seconds=10),
    "child-failure-default": lambda: run("child-failure-default", True),
    "child-failure-failpipeline-false": lambda: run("child-failure-failpipeline-false", True, {"failPipeline": False}),
    "child-failure-continue": lambda: run("child-failure-continue", True, {"failPipeline": False,
                                                                           "continuePipeline": True}),
    "cancel-parent-while-child-runs": lambda: run("cancel-parent-while-child-runs", False, cancel=True,
                                                  child_seconds=60),
}

if __name__ == "__main__":
    run_all(CASES, sys.argv[1:])
