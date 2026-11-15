"""Session 2, scenario 9: composite legacy-shaped pipeline as a v2 template.

checkPreconditions -> bakeManifest (Kustomize) -> deployManifest x2 (parallel) ->
findArtifactsFromResource -> patchManifest -> webhook -> wait -> pipeline (child) -> deleteManifest.
Two runs: success, and a mid-pipeline failure (webhook 404 via a template variable).
Writes fixtures/spinnaker/1.25.4/stages/composite/<case>/.
Run: uv run python pocs/golden/r_composite.py [case ...]
"""

from __future__ import annotations

import sys

import common
import p_bake
from cases import check, k8s, run_all, run_case, stage, wait
from common import APP
from lib import GITEA_SVC, SINK_SVC, session

C = "stages/composite"
NS = "golden-legacy"


def template() -> dict:
    tv = "${ templateVariables.%s }"
    return {
        "schema": "v2", "id": "golden-legacy", "protect": False,
        "metadata": {"name": "Golden legacy composite", "description": "several stage types in sequence",
                     "owner": "golden@example.invalid", "scopes": ["global"]},
        "variables": [
            {"name": "repoUrl", "type": "string"}, {"name": "commit", "type": "string"},
            {"name": "kustomizePath", "type": "string", "defaultValue": "kustomize/overlays/test/kustomization.yaml"},
            {"name": "accountA", "type": "string", "defaultValue": "target-a"},
            {"name": "accountB", "type": "string", "defaultValue": "target-b"},
            {"name": "namespace", "type": "string", "defaultValue": NS},
            {"name": "callbackUrl", "type": "string"},
            {"name": "childPipelineId", "type": "string"},
            {"name": "waitSeconds", "type": "int", "defaultValue": 2},
        ],
        "pipeline": {
            "keepWaitingPipelines": False, "limitConcurrent": False, "triggers": [], "notifications": [],
            "parameterConfig": [{"name": "release", "default": "", "required": True}],
            "stages": [
                check("check", "Check inputs", [
                    {"type": "expression", "failPipeline": True,
                     "context": {"expression": "parameters.release != null && parameters.release != ''",
                                 "failureMessage": "release parameter is required"}},
                    {"type": "expression", "failPipeline": True,
                     "context": {"expression": "'" + tv % "namespace" + "'.startsWith('golden')",
                                 "failureMessage": "namespace must start with golden"}}]),
                stage("bake", "bakeManifest", "Bake manifests", ["check"], templateRenderer="KUSTOMIZE",
                      inputArtifact={"account": "gitea", "artifact": {
                          "type": "git/repo", "name": tv % "repoUrl", "reference": tv % "repoUrl",
                          "version": tv % "commit", "artifactAccount": "gitea"}},
                      kustomizeFilePath=tv % "kustomizePath", outputName="legacy-baked",
                      expectedArtifacts=[{"id": "legacy-baked-id", "displayName": "legacy-baked",
                                          "useDefaultArtifact": False, "usePriorArtifact": False, "defaultArtifact": {},
                                          "matchArtifact": {"type": "embedded/base64", "name": "legacy-baked",
                                                            "customKind": False, "artifactAccount": "embedded-artifact"}}]),
                *[k8s(f"deploy{x}", "deployManifest", f"Deploy to account {x}", tv % f"account{x}", ["bake"],
                      moniker={"app": APP}, source="artifact", manifestArtifactId="legacy-baked-id",
                      manifestArtifactAccount="embedded-artifact", skipExpressionEvaluation=True,
                      namespaceOverride=(tv % "namespace") + ("" if x == "A" else "-b"),
                      trafficManagement={"enabled": False, "options": {"enableTraffic": False, "services": []}})
                  for x in ("A", "B")],
                k8s("find", "findArtifactsFromResource", "Find deployed", tv % "accountA", ["deployA", "deployB"],
                    location=tv % "namespace", manifestName="deployment golden-baked", mode="static", app=APP),
                k8s("patch", "patchManifest", "Patch deployed", tv % "accountA", ["find"], location=tv % "namespace",
                    manifestName="deployment golden-baked", mode="static", app=APP, moniker={"app": APP},
                    source="text", options={"mergeStrategy": "strategic", "record": True},
                    patchBody=[{"metadata": {"labels": {"golden.example/release": "${ parameters.release }"}}}]),
                stage("notify", "webhook", "Notify", ["patch"], url=tv % "callbackUrl", method="POST",
                      waitForCompletion=False, statusUrlResolution="getMethod",
                      payload={"release": "${ parameters.release }",
                               "image": "${ #stage('Find deployed').outputs.artifacts.?[type == 'docker/image'][0].reference }",
                               "patched": "${ #stage('Patch deployed').context['outputs.manifestNamesByNamespace'] }",
                               "baked": "${ #stage('Bake manifests').outputs.artifacts[0].type }"}),
                wait("wait", "Settle", tv % "waitSeconds", ["notify"]),
                stage("child", "pipeline", "Run child", ["wait"], application=APP, pipeline=tv % "childPipelineId",
                      pipelineParameters={"release": "${ parameters.release }-child"}, waitForCompletion=True,
                      failPipeline=True),
                k8s("cleanup", "deleteManifest", "Clean up config", tv % "accountB", ["child"],
                    location=(tv % "namespace") + "-b", manifestName="configMap golden-baked-cfg-v000", mode="static",
                    app=APP, options={"cascading": True}),
            ],
        },
    }


def run(case: str, callback_path: str) -> None:
    with session(f"{C}/_setup") as cap:
        common.ensure_app(cap)
        p_bake.setup(cap)
        kid = common.plain_pipeline("legacy-child", [wait("1", "Child wait", 2)],
                                    parameterConfig=[{"name": "release", "default": ""}])
        kid_cfg = common.save_and_wait(cap, kid)
    inst = {
        "schema": "v2", "application": APP, "name": f"legacy-{case}",
        "template": {"artifactAccount": "front50ArtifactCredentials", "reference": "spinnaker://golden-legacy",
                     "type": "front50/pipelineTemplate"},
        "variables": {"repoUrl": f"{GITEA_SVC}/harness/{p_bake.REPO}.git", "commit": p_bake.STATE["commit"],
                      "callbackUrl": f"{SINK_SVC}{callback_path}", "childPipelineId": kid_cfg["id"]},
        "exclude": [], "triggers": [], "parameterConfig": [], "notifications": [], "stages": [],
        "type": "templatedPipeline", "limitConcurrent": False, "keepWaitingPipelines": False,
    }

    def plan(c) -> None:
        c.call("plan", "POST", "/v2/pipelineTemplates/plan", json_body=inst)

    since = p_bake.proxy_seqs()
    run_case(f"{C}/{case}", inst, {"release": f"r-{case}"}, template=template(), setup=plan,
             namespaces=[NS, NS + "-b"], kinds="configmap,deployment,replicaset")
    p_bake.proxy_journals(f"{C}/{case}", since)


CASES = {
    "success": lambda: run("success", "/hook/composite"),
    "mid-pipeline-failure": lambda: run("mid-pipeline-failure", "/hook/status/404/composite"),
}

if __name__ == "__main__":
    run_all(CASES, sys.argv[1:])
