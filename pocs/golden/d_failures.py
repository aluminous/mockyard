"""Scenario D: failures (webhook 500/404 with the four failure policies, unreachable, slow,
invalid manifest, kind outside the allowlist, artifact 404, stageEnabled false, cancel).

Writes fixtures/spinnaker/1.25.4/failures/<case>/. Run: uv run python pocs/golden/d_failures.py [case...]
"""

from __future__ import annotations

import sys
import time

import common
from common import APP, ensure_namespace, instance, manual_trigger, plain_pipeline
from lib import DOWN_SVC, GITEA_SVC, SINK_SVC, deploy_stage, http_artifact, objects_yaml, session

NS = "golden-fail"


def webhook(ref: str, name: str, url: str, requisite: list[str] | None = None, **extra) -> dict:
    stage = {
        "refId": ref, "requisiteStageRefIds": requisite or [], "type": "webhook", "name": name,
        "url": url, "method": "POST", "payload": {"case": name, "release": "${parameters.releaseId}"},
        "customHeaders": {"X-Golden-Case": name}, "waitForCompletion": False, "statusUrlResolution": "getMethod",
    }
    stage.update(extra)
    return stage


def wait(ref: str, name: str, seconds: int, requisite: list[str] | None = None, **extra) -> dict:
    stage = {"refId": ref, "requisiteStageRefIds": requisite or [], "type": "wait", "name": name,
             "waitTime": seconds}
    stage.update(extra)
    return stage


def run_case(case: str, pipeline: dict, params: dict | None = None, *, during=None,
             objects: bool = False) -> None:
    with session(f"failures/{case}") as cap:
        common.ensure_app(cap)
        cap.save("pipeline.json", pipeline)
        common.save_and_wait(cap, pipeline, record="save-pipeline")
        seq = cap.sink_seq()
        ex = cap.trigger(APP, pipeline["name"], manual_trigger(releaseId=f"r-{case}", **(params or {})),
                         record="trigger")
        if during:
            during(cap, ex)
        final = cap.poll(ex, name="run")
        time.sleep(3)  # let trailing Echo deliveries arrive
        cap.hook_requests(seq, "run")
        cap.echo_events(ex, seq, "run")
        if objects:
            cap.save("run-objects.yaml", objects_yaml(NS, "configmap,serviceaccount,deployment"))
        cap.finish(extra={"execution": ex, "status": final.get("status")})


def templated(case: str, callback: str) -> None:
    with session(f"failures/{case}") as cap:
        common.ensure_app(cap)
        common.ensure_template(cap)
        _, commit = common.ensure_repo(cap, revision="rev-1")
    pipe = instance(f"fail-{case}", commit, callback=callback)
    run_case(case, pipe)


def policy(case: str, **flags) -> None:
    run_case(case, plain_pipeline(f"fail-{case}", [
        webhook("1", "Failing webhook", f"{SINK_SVC}/hook/status/500/{case}", **flags),
        wait("2", "After webhook", 1, ["1"]),
    ]))


def cases() -> dict:
    return {
        "webhook-500-default": lambda: templated("webhook-500-default", f"{SINK_SVC}/hook/status/500/default"),
        "webhook-404-default": lambda: templated("webhook-404-default", f"{SINK_SVC}/hook/status/404/default"),
        "webhook-500-halt-branch": lambda: policy("webhook-500-halt-branch", failPipeline=False,
                                                  continuePipeline=False),
        "webhook-500-continue": lambda: policy("webhook-500-continue", failPipeline=False, continuePipeline=True),
        "webhook-404-continue": lambda: run_case("webhook-404-continue", plain_pipeline("fail-webhook-404-continue", [
            webhook("1", "Failing webhook", f"{SINK_SVC}/hook/status/404/continue", failPipeline=False,
                    continuePipeline=True),
            wait("2", "After webhook", 1, ["1"])])),
        "webhook-500-complete-other-branches": lambda: run_case(
            "webhook-500-complete-other-branches",
            plain_pipeline("fail-webhook-500-complete-other-branches", [
                webhook("1", "Failing webhook", f"{SINK_SVC}/hook/status/500/cob", failPipeline=False,
                        continuePipeline=False, completeOtherBranchesThenFail=True),
                wait("2", "Parallel branch", 15),
                wait("3", "Join", 1, ["1", "2"]),
            ])),
        "webhook-500-parallel-default": lambda: run_case(
            "webhook-500-parallel-default",
            plain_pipeline("fail-webhook-500-parallel-default", [
                webhook("1", "Failing webhook", f"{SINK_SVC}/hook/status/500/pdefault"),
                wait("2", "Parallel branch", 15),
                wait("3", "Join", 1, ["1", "2"]),
            ])),
        "webhook-connection-refused": lambda: run_case("webhook-connection-refused", plain_pipeline(
            "fail-webhook-connection-refused", [webhook("1", "Unreachable webhook", f"{DOWN_SVC}/hook/ok"),
                                                wait("2", "After", 1, ["1"])])),
        "webhook-unknown-host": lambda: run_case("webhook-unknown-host", plain_pipeline(
            "fail-webhook-unknown-host", [webhook("1", "Unknown host webhook", "http://golden-nonexistent.invalid/hook"),
                                          wait("2", "After", 1, ["1"])])),
        "webhook-slow-20s": lambda: run_case("webhook-slow-20s", plain_pipeline(
            "fail-webhook-slow-20s", [webhook("1", "Slow webhook", f"{SINK_SVC}/hook/slow/20"),
                                      wait("2", "After", 1, ["1"])])),
        "webhook-slow-10s": lambda: run_case("webhook-slow-10s", plain_pipeline(
            "fail-webhook-slow-10s", [webhook("1", "Slow webhook", f"{SINK_SVC}/hook/slow/10"),
                                      wait("2", "After", 1, ["1"])])),
        "webhook-slow-150s": lambda: run_case("webhook-slow-150s", plain_pipeline(
            "fail-webhook-slow-150s", [webhook("1", "Very slow webhook", f"{SINK_SVC}/hook/slow/150"),
                                       wait("2", "After", 1, ["1"])])),
        "webhook-drop-connection": lambda: run_case("webhook-drop-connection", plain_pipeline(
            "fail-webhook-drop-connection", [webhook("1", "Dropped webhook", f"{SINK_SVC}/hook/drop"),
                                             wait("2", "After", 1, ["1"])])),
        "deploy-invalid-manifest": lambda: run_case("deploy-invalid-manifest", plain_pipeline(
            "fail-deploy-invalid-manifest", [deploy_stage("1", "Deploy invalid", "target-a", manifests=[{
                "apiVersion": "apps/v1", "kind": "Deployment",
                "metadata": {"name": "golden-invalid", "namespace": NS},
                "spec": {"replicas": "two", "template": {"spec": {"containers": []}}}}])]), objects=True),
        "deploy-kind-not-allowed": lambda: run_case("deploy-kind-not-allowed", plain_pipeline(
            "fail-deploy-kind-not-allowed", [deploy_stage("1", "Deploy ServiceAccount", "target-a", manifests=[{
                "apiVersion": "v1", "kind": "ServiceAccount",
                "metadata": {"name": "golden-sa", "namespace": NS}}])]), objects=True),
        "deploy-artifact-404": lambda: run_case("deploy-artifact-404", plain_pipeline(
            "fail-deploy-artifact-404", [deploy_stage("1", "Deploy missing artifact", "target-a", http_artifact(
                f"{GITEA_SVC}/harness/{common.REPO}/raw/commit/0000000000000000000000000000000000000000/nope.yaml",
                "0000000000000000000000000000000000000000", "nope.yaml"))])),
        "deploy-unknown-account": lambda: run_case("deploy-unknown-account", plain_pipeline(
            "fail-deploy-unknown-account", [deploy_stage("1", "Deploy to unknown account", "no-such-account",
                                                         manifests=[{"apiVersion": "v1", "kind": "ConfigMap",
                                                                     "metadata": {"name": "x", "namespace": NS},
                                                                     "data": {"a": "b"}}])])),
        "stage-disabled-expression": lambda: run_case("stage-disabled-expression", plain_pipeline(
            "fail-stage-disabled-expression", [
                webhook("1", "Conditional webhook", f"{SINK_SVC}/hook/conditional",
                        stageEnabled={"type": "expression", "expression": "${parameters.enableIt == 'true'}"}),
                wait("2", "After conditional", 1, ["1"]),
            ], parameterConfig=[{"name": "enableIt", "default": "false"}]), {"enableIt": "false"}),
        "cancel-mid-run": lambda: run_case("cancel-mid-run", plain_pipeline("fail-cancel-mid-run", [
            webhook("1", "Slow webhook", f"{SINK_SVC}/hook/slow/60"),
            wait("2", "Parallel wait", 120),
            wait("3", "Never reached", 1, ["1", "2"]),
        ]), during=_cancel_after_running),
    }


def _cancel_after_running(cap, ex: str) -> None:
    common.wait_running(cap, ex)
    time.sleep(8)
    cap.call("cancel", "PUT", f"/pipelines/{ex}/cancel", params={"reason": "golden capture: cancel mid-run"})


if __name__ == "__main__":
    ensure_namespace(NS)
    table = cases()
    for name in sys.argv[1:] or list(table):
        print("== case", name, flush=True)
        try:
            table[name]()
        except Exception as exc:  # record and keep going
            print(f"!! case {name} failed: {exc!r}", flush=True)
