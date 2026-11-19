"""Session 3, item 5: stage timeouts (overrideTimeout + stageTimeoutMs) and an execution window.

Writes fixtures/spinnaker/1.25.4/features/timeouts/<case>/ (application refapp).
Run: uv run python pocs/golden/x_timeouts.py [case ...]
"""

from __future__ import annotations

import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from cases import run_all, run_case, stage, wait, webhook
from common import plain_pipeline
from lib import deploy_stage

D = "features/timeouts"
NS = "golden-to"
TO = {"overrideTimeout": True, "stageTimeoutMs": 20000}

NEVER_READY = {
    "apiVersion": "apps/v1", "kind": "Deployment",
    "metadata": {"name": "golden-never-ready", "namespace": NS},
    "spec": {"replicas": 1, "selector": {"matchLabels": {"app": "golden-never-ready"}},
             "template": {"metadata": {"labels": {"app": "golden-never-ready"}}, "spec": {"containers": [{
                 "name": "app", "image": "docker.io/library/redis:7.2.7-alpine", "imagePullPolicy": "IfNotPresent",
                 "readinessProbe": {"exec": {"command": ["false"]}, "periodSeconds": 2}}]}}},
}


def window_stage() -> dict:
    # Orca's default execution-window time zone is America/Los_Angeles; pick a one-hour window
    # six hours from now there so the stage has to wait.
    hour = (datetime.now(ZoneInfo("America/Los_Angeles")).hour + 6) % 24
    return wait("1", "Windowed wait", 1, restrictExecutionDuringTimeWindow=True,
                restrictedExecutionWindow={"whitelist": [{"startHour": hour, "startMin": 0,
                                                          "endHour": (hour + 1) % 24, "endMin": 0}],
                                           "days": [1, 2, 3, 4, 5, 6, 7], "jitter": {"enabled": False}})


def cancel_window(cap, ex: str) -> None:
    time.sleep(25)
    cap.call("while-waiting-for-window", "GET", f"/pipelines/{ex}", note="execution while the window is closed")
    cap.call("cancel", "PUT", f"/pipelines/{ex}/cancel", params={"reason": "golden capture: window closed"})


CASES = {
    "wait": lambda: run_case(f"{D}/wait", plain_pipeline("to-wait", [wait("1", "Long wait", 120, **TO)])),
    "judgment": lambda: run_case(f"{D}/manual-judgment", plain_pipeline("to-judgment", [
        stage("1", "manualJudgment", "Approve", instructions="never answered", judgmentInputs=[],
              failPipeline=True, **TO)])),
    "deploy": lambda: run_case(f"{D}/deploy-manifest-never-ready", plain_pipeline("to-deploy", [
        deploy_stage("1", "Deploy never ready", "target-a", None, manifests=[NEVER_READY],
                     overrideTimeout=True, stageTimeoutMs=45000)]), namespaces=[NS], kinds="deployment"),
    "webhook": lambda: run_case(f"{D}/webhook-wait-for-completion", plain_pipeline("to-webhook", [
        webhook("1", "Webhook never done", "/hook/to-running", waitForCompletion=True,
                statusUrlResolution="getMethod", statusJsonPath="$.path", successStatuses="DONE",
                canceledStatuses="", terminalStatuses="", **TO)])),
    "wait-continue": lambda: run_case(f"{D}/wait-fail-pipeline-false", plain_pipeline("to-wait-continue", [
        wait("1", "Long wait", 120, failPipeline=False, continuePipeline=True, **TO),
        wait("2", "After", 1, ["1"])])),
    "window": lambda: run_case(f"{D}/execution-window-closed", plain_pipeline("to-window", [window_stage()]),
                               during=cancel_window),
}

if __name__ == "__main__":
    run_all(CASES, sys.argv[1:])
