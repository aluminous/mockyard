"""Session 2, scenario 1: checkPreconditions (expression, stageStatus, clusterSize).

Writes fixtures/spinnaker/1.25.4/stages/check-preconditions/<case>/.
Run: uv run python pocs/golden/j_preconditions.py [case ...]
"""

from __future__ import annotations

import sys

from cases import check, expr, k8s, params, run_all, run_case, stage, wait, webhook
from common import APP, plain_pipeline

ROOT = "stages/check-preconditions"


def deployment(name: str, ns: str, app_label: str = "golden-web") -> dict:
    return {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": name, "namespace": ns},
            "spec": {"replicas": 1, "selector": {"matchLabels": {"app": app_label}},
                     "template": {"metadata": {"labels": {"app": app_label}},
                                  "spec": {"containers": [{"name": "web", "image": "docker.io/library/python:3.12-alpine",
                                                           "imagePullPolicy": "IfNotPresent",
                                                           "command": ["python", "-m", "http.server", "8080"]}]}}}}


def configmap(name: str, ns: str, **data: str) -> dict:
    return {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": name, "namespace": ns}, "data": data}


def deploy_text(ref: str, name: str, account: str, manifests: list, requisite=None, **extra) -> dict:
    return k8s(ref, "deployManifest", name, account, requisite, moniker={"app": APP}, source="text",
               manifests=manifests, skipExpressionEvaluation=False,
               trafficManagement={"enabled": False, "options": {"enableTraffic": False, "services": []}}, **extra)


def simple(case: str, preconditions: list[dict], trigger: dict | None = None, **stage_extra) -> None:
    pipe = plain_pipeline(f"pre-{case}", [
        check("1", "Check gate", preconditions, **stage_extra),
        wait("2", "After gate", 1, ["1"]),
    ], parameterConfig=params("go", "x"))
    run_case(f"{ROOT}/{case}", pipe, trigger or {"go": "yes", "x": "42"})


def result_types() -> None:
    """Parallel stages, one expression precondition each (failPipeline false), to see how each
    result is interpreted. Literal expression text is given without ${} unless the key says so."""
    items = {
        "bool-true": "true", "bool-false": "false", "string-true": "'true'", "string-TRUE": "'TRUE'",
        "string-false": "'false'", "string-yes": "'yes'", "int-1": "1", "int-0": "0", "null": "null",
        "map": "{'a': 1}", "list": "{true}", "comparison": "parameters.x == '42'",
        "toBoolean": "#toBoolean('true')", "delims-true": "${true}", "delims-string-true": "${'true'}",
        "delims-comparison": "${parameters.x == '42'}", "delims-false": "${false}",
        "undefined": "undefinedThing.foo", "undefined-root": "undefinedThing", "syntax-error": "parameters.x ==",
        "empty": "", "missing-param": "parameters.nope == 'x'",
    }
    stages = [check(str(i + 1), f"Check {key}", [expr(value, f"failed: {key}", fail_pipeline=False)])
              for i, (key, value) in enumerate(items.items())]
    stages.append(stage("99", "checkPreconditions", "Check no expression key",
                        preconditions=[{"type": "expression", "context": {}, "failPipeline": False}]))
    pipe = plain_pipeline("pre-result-types", stages, parameterConfig=params("x"))
    run_case(f"{ROOT}/expression-result-types", pipe, {"x": "42"})


def contexts() -> None:
    pipe = plain_pipeline("pre-contexts", [
        wait("1", "Wait first", 1),
        webhook("2", "Notify sink", "/hook/pre/contexts", ["1"]),
        check("3", "Check contexts", [
            expr("parameters.go == 'yes'", "param"),
            expr("trigger.user == 'golden-capture'", "trigger user"),
            expr("trigger.type == 'manual'", "trigger type"),
            expr("execution.application == 'refapp'", "execution"),
            expr("#stage('Wait first').status.toString() == 'SUCCEEDED'", "stage status"),
            expr("#stage('Notify sink').context.webhook.statusCode == 'OK'", "webhook result"),
            expr("#stage('Notify sink').context.webhook.body.accepted == true", "webhook body"),
        ], ["2"]),
        wait("4", "After", 1, ["3"]),
    ], parameterConfig=params("go"))
    run_case(f"{ROOT}/expression-contexts", pipe, {"go": "yes"})


def stage_status() -> None:
    pipe = plain_pipeline("pre-stage-status", [
        wait("1", "Wait first", 1),
        check("2", "Check stage status pass", [
            {"type": "stageStatus", "context": {"stageName": "Wait first", "stageStatus": "SUCCEEDED"}}], ["1"]),
        check("3", "Check stage status fail", [
            {"type": "stageStatus", "context": {"stageName": "Wait first", "stageStatus": "TERMINAL"},
             "failPipeline": False}], ["1"]),
        check("4", "Check stage status unknown stage", [
            {"type": "stageStatus", "context": {"stageName": "No such stage", "stageStatus": "SUCCEEDED"},
             "failPipeline": False}], ["1"]),
        wait("5", "After", 1, ["2", "3", "4"]),
    ])
    run_case(f"{ROOT}/stage-status", pipe)


def cluster_size() -> None:
    ns = "golden-pre"
    pipe = plain_pipeline("pre-cluster-size", [
        deploy_text("1", "Deploy web", "target-a", [deployment("golden-web", ns)]),
        check("2", "Check cluster size", [
            {"type": "clusterSize", "context": {"credentials": "target-a", "regions": [ns],
                                                 "cluster": "deployment golden-web", "comparison": "==",
                                                 "expected": 1}, "failPipeline": False}], ["1"]),
        check("3", "Check cluster size with moniker", [
            {"type": "clusterSize", "context": {"credentials": "target-a", "regions": [ns],
                                                 "cluster": "deployment golden-web", "moniker": {"app": APP},
                                                 "comparison": ">=", "expected": 1}, "failPipeline": False}], ["1"]),
        wait("4", "After", 1, ["2", "3"]),
    ])
    run_case(f"{ROOT}/cluster-size", pipe, namespaces=[ns])


def parallel_default() -> None:
    pipe = plain_pipeline("pre-parallel-default", [
        check("1", "Failing gate", [expr("parameters.go == 'yes'", "gate closed")]),
        wait("2", "Parallel branch", 10),
        wait("3", "Join", 1, ["1", "2"]),
    ], parameterConfig=params("go"))
    run_case(f"{ROOT}/parallel-branch-fail-default", pipe, {"go": "no"})


def complete_other() -> None:
    pipe = plain_pipeline("pre-complete-other", [
        check("1", "Failing gate", [{**expr("parameters.go == 'yes'", "gate closed", fail_pipeline=False),
                                     "completeOtherBranchesThenFail": True}]),
        wait("2", "Parallel branch", 10),
        wait("3", "Join", 1, ["1", "2"]),
    ], parameterConfig=params("go"))
    run_case(f"{ROOT}/complete-other-branches-then-fail", pipe, {"go": "no"})


def stage_level_flags() -> None:
    pipe = plain_pipeline("pre-stage-level-flags", [
        check("1", "Gate with stage-level continuePipeline", [expr("parameters.go == 'yes'", "gate closed")],
              failPipeline=False, continuePipeline=True),
        check("2", "Gate with stage-level completeOtherBranches", [expr("parameters.go == 'yes'", "gate closed")],
              failPipeline=False, completeOtherBranchesThenFail=True),
        wait("3", "After 1", 1, ["1"]),
        wait("4", "After 2", 1, ["2"]),
    ], parameterConfig=params("go"))
    run_case(f"{ROOT}/stage-level-failure-flags", pipe, {"go": "no"})


def template_gate(run: str, allow: str) -> None:
    ns = "golden-pre-t"
    tpl = {
        "schema": "v2", "id": "golden-gated", "protect": False,
        "metadata": {"name": "Golden gated deploy", "description": "checkPreconditions gating two deploys",
                     "owner": "golden@example.invalid", "scopes": ["global"]},
        "variables": [
            {"name": "gateExpression", "type": "string", "defaultValue": "parameters.allow == 'true'"},
            {"name": "gateMessage", "type": "string", "defaultValue": "deploys are not allowed"},
            {"name": "accountA", "type": "string", "defaultValue": "target-a"},
            {"name": "accountB", "type": "string", "defaultValue": "target-b"},
            {"name": "namespace", "type": "string", "defaultValue": ns},
            {"name": "expectedStatus", "type": "string", "defaultValue": "SUCCEEDED"},
        ],
        "pipeline": {
            "keepWaitingPipelines": False, "limitConcurrent": False, "triggers": [], "notifications": [],
            "parameterConfig": [{"name": "allow", "default": "false"}],
            "stages": [
                check("gate", "Gate deploys", [{"type": "expression", "failPipeline": True, "context": {
                    "expression": "${ templateVariables.gateExpression }",
                    "failureMessage": "${ templateVariables.gateMessage }"}}]),
                deploy_text("deployA", "Deploy to account A", "${ templateVariables.accountA }",
                            [configmap("golden-gated", "${ templateVariables.namespace }", allowed="${ parameters.allow }")],
                            ["gate"]),
                deploy_text("deployB", "Deploy to account B", "${ templateVariables.accountB }",
                            [configmap("golden-gated", "${ templateVariables.namespace }-b", allowed="${ parameters.allow }")],
                            ["gate"]),
                check("verify", "Verify deploys", [
                    {"type": "expression", "failPipeline": True, "context": {
                        "expression": "#stage('Deploy to account A').status.toString() == '${ templateVariables.expectedStatus }'"
                                      " && #stage('Deploy to account B').status.toString() == '${ templateVariables.expectedStatus }'",
                        "failureMessage": "a deploy did not succeed"}}], ["deployA", "deployB"]),
            ],
        },
    }
    inst = {
        "schema": "v2", "application": APP, "name": "pre-template-gated",
        "template": {"artifactAccount": "front50ArtifactCredentials", "reference": "spinnaker://golden-gated",
                     "type": "front50/pipelineTemplate"},
        "variables": {"namespace": ns}, "exclude": [], "triggers": [], "parameterConfig": [], "notifications": [],
        "stages": [], "type": "templatedPipeline", "limitConcurrent": False, "keepWaitingPipelines": False,
    }

    def plan(cap) -> None:
        cap.call("plan", "POST", "/v2/pipelineTemplates/plan", json_body=inst)

    run_case(f"{ROOT}/template-gated-{run}", inst, {"allow": allow}, template=tpl, setup=plan,
             namespaces=[ns, ns + "-b"], kinds="configmap")


CASES = {
    "expression-pass-single": lambda: simple("expression-pass-single", [expr("parameters.go == 'yes'", "gate closed")]),
    "expression-pass-several": lambda: simple("expression-pass-several", [
        expr("parameters.go == 'yes'", "go"), expr("parameters.x == '42'", "x"),
        expr("${trigger.user == 'golden-capture'}", "user (with delimiters)")]),
    "expression-fail-default": lambda: simple("expression-fail-default",
                                              [expr("parameters.go == 'yes'", "gate closed: go must be yes", None)],
                                              {"go": "no"}),
    "expression-fail-failpipeline-true": lambda: simple("expression-fail-failpipeline-true",
                                                        [expr("parameters.go == 'yes'", "gate closed", True)], {"go": "no"}),
    "expression-fail-failpipeline-false": lambda: simple("expression-fail-failpipeline-false",
                                                         [expr("parameters.go == 'yes'", "gate closed", False)], {"go": "no"}),
    "expression-fail-no-message": lambda: simple("expression-fail-no-message",
                                                 [expr("parameters.go == 'yes'", None, True)], {"go": "no"}),
    "expression-several-one-fails": lambda: simple("expression-several-one-fails", [
        expr("parameters.x == '42'", "x"), expr("parameters.go == 'yes'", "go must be yes"),
        expr("true", "always")], {"go": "no", "x": "42"}),
    "expression-delimiters-pass": lambda: simple("expression-delimiters-pass",
                                                 [expr("${parameters.go == 'yes'}", "gate closed")]),
    "expression-delimiters-fail": lambda: simple("expression-delimiters-fail",
                                                 [expr("${parameters.go == 'yes'}", "gate closed")], {"go": "no"}),
    "expression-result-types": result_types,
    "expression-contexts": contexts,
    "stage-enabled-false": lambda: simple("stage-enabled-false", [expr("false", "never evaluated")],
                                          stageEnabled={"type": "expression", "expression": "parameters.go == 'run'"}),
    "precondition-continue-pipeline": lambda: simple("precondition-continue-pipeline", [
        {**expr("parameters.go == 'yes'", "gate closed", False), "continuePipeline": True}], {"go": "no"}),
    "stage-level-failure-flags": stage_level_flags,
    "complete-other-branches-then-fail": complete_other,
    "parallel-branch-fail-default": parallel_default,
    "stage-status": stage_status,
    "cluster-size": cluster_size,
    "template-gated-pass": lambda: template_gate("pass", "true"),
    "template-gated-fail": lambda: template_gate("fail", "false"),
}

if __name__ == "__main__":
    run_all(CASES, sys.argv[1:])
