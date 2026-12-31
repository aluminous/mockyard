"""Session 4: expressions in expectedArtifacts, and a v2 template's own expectedArtifacts.

Writes fixtures/spinnaker/1.25.4/features/artifact-expressions/<case>/ (application artexpr).
Direct triggers (Gate -> Orca), v2 triggers and webhooks (through Echo) and a `pipeline` stage
bind them at different moments, so each is recorded. Needs only Gate, Orca, Echo and Front50:
nothing is deployed.
Run: uv run python pocs/golden/za_artifact_expressions.py [case ...]
"""

from __future__ import annotations

import sys
import time

from cases import run_all, stage
from common import ensure_template
from features import F, Case, config, ensure_app, pipeline, save
from lib import session

D = f"{F}/artifact-expressions"
APP = "artexpr"
# s; v2 triggers and webhooks start pipelines from Echo's cache, refreshed from Front50 every 30 s.
# Before that, Gate answers a v2 trigger with 202 and a ref, and Echo drops it.
ECHO_CACHE_WAIT = 75
DONE = {"SUCCEEDED", "TERMINAL", "CANCELED"}
TAG = [{"name": "tag", "default": "from-default", "required": False}]


def expected(id_: str, **default: str) -> dict:
    """Bound to its default artifact: one expression per field, one of them failing."""
    return {"id": id_, "displayName": id_, "useDefaultArtifact": True, "usePriorArtifact": False,
            "matchArtifact": {"type": "docker/image", "name": "golden/app"},
            "defaultArtifact": {
                "type": "docker/image", "name": "golden/app-${parameters.tag}",
                "reference": "golden/app:${ trigger.parameters['tag'] }",
                "version": "${trigger.nope.x}", "location": "${execution.id}", **default}}


def matching() -> dict:
    return {"id": "by-tag", "displayName": "by-tag", "useDefaultArtifact": False,
            "usePriorArtifact": False, "matchArtifact": {
                "type": "docker/image", "reference": "golden/app:${ trigger.parameters['tag'] }"}}


def readers() -> list[dict]:
    return [stage("1", "evaluateVariables", "Read artifacts", variables=[
        {"key": "artifacts", "value": "${trigger.artifacts}"},
        {"key": "resolved", "value": "${trigger.resolvedExpectedArtifacts}"},
        {"key": "expected_ids", "value": "${trigger.expectedArtifacts.![id]}"}])]


def plain(name: str, artifacts: list[dict], **extra) -> dict:
    return pipeline(APP, name, readers(), parameterConfig=TAG, expectedArtifacts=artifacts, **extra)


def hook(source: str) -> dict:
    return {"type": "webhook", "enabled": True, "source": source}


TEMPLATE = {
    "schema": "v2", "id": "golden-artexpr", "protect": False,
    "metadata": {"name": "Golden artexpr", "description": "expected artifacts in a template",
                 "owner": "golden@example.invalid", "scopes": ["global"]},
    "variables": [{"name": "env", "type": "string", "description": "environment"}],
    "pipeline": {"parameterConfig": TAG, "triggers": [], "notifications": [],
                 "limitConcurrent": False, "keepWaitingPipelines": False, "stages": readers(),
                 "expectedArtifacts": [expected("from-template", version="${templateVariables.env}")]},
}


def instance(name: str, **extra) -> dict:
    return {"schema": "v2", "application": APP, "name": name, "type": "templatedPipeline",
            "template": {"artifactAccount": "front50ArtifactCredentials",
                         "reference": f"spinnaker://{TEMPLATE['id']}", "type": "front50/pipelineTemplate"},
            "variables": {"env": "prod"}, "exclude": [], "triggers": [], "parameterConfig": [],
            "notifications": [], "stages": [], **extra}


def trigger(c: Case, label: str, name: str, *, v2: bool, params: dict | None = None,
            artifacts: list[dict] | None = None) -> None:
    """Trigger and wait; after a refusal, record the executions of the config."""
    body = {"type": "manual", "user": "golden-capture", "parameters": params or {}}
    if artifacts is not None:
        body["artifacts"] = artifacts
    resp = c.cap.call(f"trigger-{label}", "POST", f"/pipelines/{'v2/' if v2 else ''}{APP}/{name}", json_body=body,
                      note=f"trigger execution {label} ({'v2, through Echo' if v2 else 'direct'})")
    if resp.status_code < 300:
        c.adopt(label, resp.json()["ref"].rsplit("/", 1)[-1])
        if c.wait_status(label, DONE, 120):
            return
    time.sleep(5)
    c.cap.call(f"{label}-executions", "GET", "/executions",
               params={"pipelineConfigIds": config(c.cap, APP, name)["id"], "limit": "5"},
               note=f"executions of the config after trigger {label}")


def run(folder: str, bodies: list[dict], script, template: dict | None = None) -> None:
    with session(f"{D}/{folder}") as cap:
        ensure_app(cap, APP)
        if template is not None:
            cap.save("template.json", template)
            ensure_template(cap, template)
        for i, body in enumerate(bodies):
            n = "" if i == 0 else i + 1
            cap.save(f"pipeline{n}.json", body)
            save(cap, body, record=f"save-pipeline{n}")
        time.sleep(ECHO_CACHE_WAIT)
        c = Case(cap, APP)
        try:
            script(c)
        finally:
            c.done(extra={"newExecutions": list(c.ids.values())} if folder.startswith("webhook") else None)


def defaults() -> None:
    def script(c: Case) -> None:
        trigger(c, "a", "plain", v2=False, params={"tag": "v7"})
        trigger(c, "b", "plain", v2=False)
        trigger(c, "c", "plain", v2=True, params={"tag": "v7"})
        trigger(c, "d", "plain", v2=True)
    run("default-artifact", [plain("plain", [expected("from-config")])], script)


def matches() -> None:
    def images(*tags: str) -> list[dict]:
        return [{"type": "docker/image", "name": "golden/app", "reference": f"golden/app:{t}"} for t in tags]

    def script(c: Case) -> None:
        trigger(c, "a", "match", v2=True, params={"tag": "v7"}, artifacts=images("v6", "v7"))
        trigger(c, "b", "match", v2=False, params={"tag": "v7"}, artifacts=images("v6", "v7"))
        trigger(c, "c", "match", v2=True, artifacts=images("from-default"))
    run("match-artifact", [plain("match", [matching()])], script)


def templated() -> None:
    def script(c: Case) -> None:
        for label, name, v2 in (("a", "tpl", True), ("b", "tpl", False),
                                ("c", "tpl-own", True), ("d", "tpl-own", False)):
            trigger(c, label, name, v2=v2, params={"tag": "v7"})
    run("template", [instance("tpl"), instance("tpl-own", expectedArtifacts=[expected("from-instance")])],
        script, TEMPLATE)


def planned() -> None:
    with session(f"{D}/template-plan") as cap:
        ensure_template(cap, TEMPLATE)
        cap.save("template.json", TEMPLATE)
        cap.call("plan", "POST", "/v2/pipelineTemplates/plan", json_body=instance("tpl"))


def child() -> None:
    kid = instance("tpl-child")

    def script(c: Case) -> None:
        parent = pipeline(APP, "parent", [stage(
            "1", "pipeline", "Run child", application=APP, pipeline=config(c.cap, APP, kid["name"])["id"],
            pipelineParameters={"tag": "v7"}, waitForCompletion=True, failPipeline=True)])
        c.cap.save("parent.json", parent)
        save(c.cap, parent, record="save-parent")
        trigger(c, "a", "parent", v2=False)
        started = (c.w.stage("a", "Run child") or {}).get("context", {}).get("executionId")
        if started:
            c.adopt("child", started)
            c.wait_status("child", DONE, 120)
    run("pipeline-stage", [kid], script, TEMPLATE)


def webhook(folder: str, body: dict, source: str, template: dict | None = None) -> None:
    def script(c: Case) -> None:
        query = {"pipelineConfigIds": config(c.cap, APP, body["name"])["id"], "limit": "5"}
        before = {e["id"] for e in c.cap.gate.get("/executions", params=query).json()}
        c.cap.call("webhook", "POST", f"/webhooks/webhook/{source}", json_body={"parameters": {"tag": "v7"}},
                   note="Gate -> Echo webhook event")

        def started() -> bool:
            new = [e["id"] for e in c.cap.gate.get("/executions", params=query).json() if e["id"] not in before]
            for ex in new[:1]:
                c.adopt("a", ex)
            return bool(new)
        c.w.wait(started, 60, "the webhook's execution")
        c.wait_status("a", DONE, 120)
    run(folder, [body], script, template)


def webhooks() -> None:
    webhook("webhook", plain("hook", [expected("from-config")], triggers=[hook("artexpr-plain")]), "artexpr-plain")
    webhook("webhook-template", instance("tpl-hook", triggers=[hook("artexpr-template")]), "artexpr-template",
            TEMPLATE)


CASES = {"default": defaults, "match": matches, "template": templated, "plan": planned, "child": child,
         "webhook": webhooks}

if __name__ == "__main__":
    run_all(CASES, sys.argv[1:])
