"""Session 3, item 2: declared triggers/notifications and webhook triggers through Gate/Echo.

Application `trigapp`. Writes fixtures/spinnaker/1.25.4/features/triggers/<case>/.
The webhook cases save all their pipelines first, wait for Echo's pipeline cache to pick them
up, then POST /webhooks/webhook/{source} and look for new executions of the application.
Run: uv run python pocs/golden/u_triggers.py
"""

from __future__ import annotations

import base64
import time

from cases import stage, wait
from features import F, Case, ensure_app, pipeline, save
from lib import GITEA_SVC, GitRepo, session

D = f"{F}/triggers"
APP = "trigapp"
ECHO_CACHE_WAIT = 75  # s; Echo refreshes its pipeline cache from Front50 periodically

CM = """apiVersion: v1
kind: ConfigMap
metadata:
  name: golden-hook-cm
  namespace: golden-trig
data:
  source: webhook-artifact
"""

DECLARED_TRIGGERS = [
    {"type": "webhook", "enabled": True, "source": "golden-declared", "payloadConstraints": {"env": "prod"}},
    {"type": "docker", "enabled": True, "account": "no-such-registry", "organization": "golden",
     "registry": "index.docker.io", "repository": "golden/app", "tag": ""},
    {"type": "git", "enabled": True, "source": "github", "project": "golden", "slug": "app", "branch": "main"},
]
NOTIFICATIONS = [{"type": "email", "address": "golden@example.invalid", "level": "pipeline",
                  "when": ["pipeline.starting", "pipeline.complete", "pipeline.failed"]}]


def simple(name: str, **extra) -> dict:
    return pipeline(APP, name, [wait("1", "Short", 1)], **extra)


def manual(folder: str, body: dict) -> None:
    with session(f"{D}/{folder}") as cap:
        ensure_app(cap, APP)
        cap.save("pipeline.json", body)
        save(cap, body)
        cap.call("stored-config", "GET", f"/applications/{APP}/pipelineConfigs/{body['name']}")
        c = Case(cap, APP)
        c.trigger("a", body["name"])
        c.wait_status("a", {"SUCCEEDED", "TERMINAL", "CANCELED"}, 300)
        c.done()


def hook_pipeline() -> dict:
    trig = {"type": "webhook", "enabled": True, "source": "golden-hook", "payloadConstraints": {"env": "prod"},
            "expectedArtifactIds": ["hook-cm"]}
    expected = [{"id": "hook-cm", "displayName": "hook-cm", "useDefaultArtifact": False, "usePriorArtifact": False,
                 "matchArtifact": {"type": "http/file", "name": "manifests/hook-cm.yaml",
                                   "artifactAccount": "no-auth-http-account"}}]
    stages = [
        stage("1", "evaluateVariables", "Read trigger", variables=[
            {"key": "trigger_type", "value": "${trigger.type}"},
            {"key": "trigger_source", "value": "${trigger.source}"},
            {"key": "trigger_payload_env", "value": "${trigger.payload.env}"},
            {"key": "release", "value": "${parameters.release}"},
            {"key": "artifact_names", "value": "${trigger.artifacts.![name]}"}]),
        {"refId": "2", "requisiteStageRefIds": ["1"], "type": "deployManifest", "name": "Deploy hook artifact",
         "account": "target-a", "cloudProvider": "kubernetes", "moniker": {"app": APP}, "source": "artifact",
         "manifestArtifactId": "hook-cm", "skipExpressionEvaluation": False,
         "trafficManagement": {"enabled": False, "options": {"enableTraffic": False, "services": []}}},
    ]
    return pipeline(APP, "hook-target", stages, triggers=[trig], expectedArtifacts=expected,
                    parameterConfig=[{"name": "release", "default": "none", "required": False}])


def executions(cap) -> list[dict]:
    resp = cap.gate.get(f"/applications/{APP}/pipelines", params={"limit": "20"})
    return resp.json() if resp.status_code == 200 else []


def webhooks() -> None:
    with session(f"{D}/_webhook-setup") as cap:
        ensure_app(cap, APP)
        repo = GitRepo(cap, "golden-hooks")
        commit = repo.put("manifests/hook-cm.yaml", CM, "hook configmap")
        url = repo.raw_url(commit, "manifests/hook-cm.yaml")
        target = hook_pipeline()
        off = simple("hook-disabled", triggers=[{"type": "webhook", "enabled": False, "source": "golden-hook-off"}])
        anyp = simple("hook-any", triggers=[{"type": "webhook", "enabled": True, "source": "golden-hook-any"}])
        for body in (target, off, anyp):
            cap.save(f"pipeline-{body['name']}.json", body)
            save(cap, body, record=f"save-{body['name']}")
        cap.save("artifact-source.json", {"commit": commit, "url": url, "content": CM})
        saved_at = time.time()
    art = {"type": "http/file", "name": "manifests/hook-cm.yaml", "reference": url, "version": commit,
           "artifactAccount": "no-auth-http-account"}
    cases = [
        ("webhook-matching-with-artifacts", "golden-hook",
         {"env": "prod", "parameters": {"release": "r-hook-1"}, "artifacts": [art], "note": "golden"}, True),
        ("webhook-constraint-mismatch", "golden-hook", {"env": "dev", "artifacts": [art]}, False),
        ("webhook-matching-missing-artifact", "golden-hook", {"env": "prod", "parameters": {"release": "r-2"}}, None),
        ("webhook-disabled-trigger", "golden-hook-off", {"env": "prod"}, False),
        ("webhook-unknown-source", "no-such-source", {"env": "prod"}, False),
        ("webhook-no-constraints-embedded-artifact", "golden-hook-any",
         {"anything": True, "artifacts": [{"type": "embedded/base64", "name": "inline.txt",
                                           "reference": base64.b64encode(b"hello").decode()}]}, True),
    ]
    time.sleep(max(0.0, ECHO_CACHE_WAIT - (time.time() - saved_at)))
    for folder, source, payload, _expect in cases:
        print("== webhook case", folder, flush=True)
        with session(f"{D}/{folder}") as cap:
            before = {e["id"] for e in executions(cap)}
            cap.call("executions-before", "GET", f"/applications/{APP}/pipelines", params={"limit": "20"},
                     note="execution list before the webhook POST")
            c = Case(cap, APP)
            cap.call("webhook", "POST", f"/webhooks/webhook/{source}", json_body=payload,
                     note="Gate -> Echo webhook event")
            found: list[str] = []
            deadline = time.time() + 60
            while time.time() < deadline:
                found = [e["id"] for e in executions(cap) if e["id"] not in before]
                if found:
                    break
                time.sleep(2)
            for i, ex in enumerate(found):
                c.adopt("abcdef"[i], ex)
            cap.call("executions-after", "GET", f"/applications/{APP}/pipelines", params={"limit": "20"},
                     note="execution list 60 s after the POST (or once a new execution appeared)")
            for lb in list(c.ids):
                c.wait_status(lb, {"SUCCEEDED", "TERMINAL", "CANCELED"}, 300)
            c.done(extra={"newExecutions": found, "waitedSeconds": 60})


def main() -> None:
    from common import ensure_namespace
    ensure_namespace("golden-trig")
    manual("manual-no-triggers", simple("plain-manual"))
    manual("manual-declared-triggers-and-notifications",
           simple("declared-manual", triggers=DECLARED_TRIGGERS, notifications=NOTIFICATIONS))
    webhooks()


_ = GITEA_SVC

if __name__ == "__main__":
    main()
