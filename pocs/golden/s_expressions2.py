"""Session 2, scenario 10: second expression corpus (expressions over the new stage types).

1. Runs one extra pipeline (deploy, then evaluateVariables with #manifestLabelValue,
   #deployedServerGroups and other manifest-related helpers).
2. Builds fixtures/spinnaker/1.25.4/expressions-stages/corpus.json from every session-2 execution:
   - every evaluateVariables variable (input expression taken from the recorded pipeline or
     template input, output exactly as stored in stage.context.variables[].value);
   - every expression precondition (input from the input file; `storedExpression` is the
     synthetic stage's context.expression after Orca's stage-start evaluation, `expressionResult`
     what the task stored, and the synthetic stage status).
Same entry format as expressions/corpus.json plus a `kind` field. Run after j..r scripts:
    uv run python pocs/golden/s_expressions2.py [--rebuild]
"""

from __future__ import annotations

import json
import sys

from cases import run_case, stage
from common import APP, plain_pipeline
from f_expressions import _norm, json_type
from j_preconditions import configmap, deploy_text, deployment
from lib import FIXTURES

OUT = FIXTURES / "expressions-stages"

HELPERS = [
    ("label_value", "${#manifestLabelValue('Deploy labelled', 'Deployment', 'tier')}", "#manifestLabelValue on a deployed Deployment"),
    ("label_value_lower", "${#manifestLabelValue('Deploy labelled', 'deployment', 'tier')}", "#manifestLabelValue, lower-case kind"),
    ("label_value_missing", "${#manifestLabelValue('Deploy labelled', 'Deployment', 'nope')}", "#manifestLabelValue, missing label"),
    ("label_value_bad_stage", "${#manifestLabelValue('No stage', 'Deployment', 'tier')}", "#manifestLabelValue, unknown stage"),
    ("deployed_server_groups", "${#deployedServerGroups()}", "#deployedServerGroups after a deployManifest"),
    ("created_artifacts", "${#stage('Deploy labelled').outputs['outputs.createdArtifacts']}", "deploy createdArtifacts"),
    ("created_names", "${#stage('Deploy labelled').outputs['outputs.createdArtifacts'].![name]}", "projection over createdArtifacts"),
    ("names_by_ns", "${#stage('Deploy labelled').context['outputs.manifestNamesByNamespace']}", "manifestNamesByNamespace"),
    ("first_manifest_name", "${#stage('Deploy labelled').context['outputs.manifests'][0].metadata.name}", "outputs.manifests[0]"),
    ("manifest_generation", "${#stage('Deploy labelled').context['outputs.manifests'][0].metadata.generation}", "number from Kubernetes"),
    ("deploy_account", "${#stage('Deploy labelled').context['deploy.account.name']}", "deploy.account.name"),
    ("stable_manifests", "${#stage('Deploy labelled').context.stableManifests}", "stableManifests"),
    ("trigger_artifact_missing", "${#triggerResolvedArtifact('nope')}", "#triggerResolvedArtifact with no artifact"),
    ("trigger_artifact_by_type_missing", "${#triggerResolvedArtifactByType('docker/image')}", "#triggerResolvedArtifactByType none"),
    ("deploy_stage_by_type", "${execution.stages.?[type == 'deployManifest'][0].context.account}", "selection by stage type"),
    ("cf_service_key_missing", "${#cfServiceKey('Deploy labelled')}", "#cfServiceKey on a non-CF stage"),
]


def helpers_run() -> None:
    ns = "golden-exprs2"
    dep = deployment("golden-labelled", ns)
    dep["metadata"]["labels"] = {"tier": "web", "release": "${parameters.release}"}
    pipe = plain_pipeline("expr-stage-helpers", [
        deploy_text("1", "Deploy labelled", "target-a", [dep, configmap("golden-labelled-cfg", ns, a="b")]),
        stage("2", "evaluateVariables", "Eval helpers", ["1"],
              variables=[{"key": k, "value": e, "description": d} for k, e, d in HELPERS]),
    ], parameterConfig=[{"name": "release", "default": "r0"}])
    run_case("stages/expressions/stage-helpers", pipe, {"release": "r-helpers"}, namespaces=[ns])


def inputs_for(folder) -> dict:
    """Map stage name -> input stage dict from pipeline.json / child-pipeline.json / template.json."""
    out: dict[str, dict] = {}
    for name in ("pipeline.json", "child-pipeline.json", "template.json"):
        f = folder / name
        if not f.exists():
            continue
        data = json.loads(f.read_text())
        stages = data.get("stages") or (data.get("pipeline") or {}).get("stages") or []
        for st in stages:
            out.setdefault(st["name"], st)
    return out


def entries_for(folder, final_name: str) -> list[dict]:
    final = json.loads((folder / final_name).read_text())
    rel = folder.relative_to(FIXTURES).as_posix()
    inputs = inputs_for(folder)
    by_id = {s["id"]: s for s in final.get("stages", [])}
    out = []
    for st in final.get("stages", []):
        ctx = st.get("context") or {}
        summary = ctx.get("expressionEvaluationSummary") or {}
        norm_summary = {_norm(k): (k, v) for k, v in summary.items()}
        if st.get("type") == "evaluateVariables" and st.get("status") not in ("NOT_STARTED", "CANCELED", "SKIPPED"):
            src = {v["key"]: v.get("value") for v in (inputs.get(st["name"], {}).get("variables") or [])}
            for var in ctx.get("variables") or []:
                expr = src.get(var["key"])
                value = var.get("value")
                match = norm_summary.get(_norm(expr)) if isinstance(expr, str) and value == expr else None
                out.append({"id": f"{rel}:{st['name']}.{var['key']}", "kind": "evaluateVariables",
                            "expression": expr, "context": var.get("description") or st["name"],
                            "stage": st["name"], "executionId": final["id"], "source": f"{rel}/{final_name}",
                            "output": value, "outputJsonType": json_type(value), "unchanged": value == expr,
                            "sourceValue": var.get("sourceValue"), "errors": match[1] if match else [],
                            "summaryKey": match[0] if match else None})
        if st.get("type") == "checkPreconditions" and st.get("parentStageId") and ctx.get("preconditionType") == "expression":
            parent = by_id.get(st["parentStageId"], {})
            siblings = [s for s in final["stages"] if s.get("parentStageId") == st["parentStageId"]]
            index = siblings.index(st)
            pres = (inputs.get(parent.get("name"), {}).get("preconditions") or [])
            given = (pres[index].get("context") or {}).get("expression") if index < len(pres) else None
            inner = ctx.get("context") or {}
            result = inner.get("expressionResult")
            out.append({"id": f"{rel}:{parent.get('name')}#{index}", "kind": "precondition",
                        "expression": given, "storedExpression": inner.get("expression"),
                        "context": inner.get("failureMessage") or parent.get("name"), "stage": st["name"],
                        "parentStage": parent.get("name"), "executionId": final["id"], "source": f"{rel}/{final_name}",
                        "output": result, "outputJsonType": json_type(result), "stageStatus": st.get("status"),
                        "passed": st.get("status") == "SUCCEEDED",
                        "exception": ctx.get("exception"), "expressionEvaluationSummary": summary or None})
    return out


def build() -> None:
    entries = []
    for final in sorted((FIXTURES / "stages").rglob("*-final.json")):
        if final.parent.name.endswith("-snapshots"):
            continue
        entries += entries_for(final.parent, final.name)
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "corpus.json").write_text(json.dumps({
        "generated": "built by pocs/golden/s_expressions2.py from the session-2 executions under stages/; "
                     "'output' is exactly what Orca stored (evaluateVariables value, or the precondition's "
                     "context.expressionResult)",
        "spinnaker": "1.25.4 (orca 2.19.0-20210209140018)", "count": len(entries),
        "byKind": {k: sum(1 for e in entries if e["kind"] == k) for k in ("evaluateVariables", "precondition")},
        "entries": entries,
    }, indent=2, ensure_ascii=False) + "\n")
    print(f"{len(entries)} entries")


if __name__ == "__main__":
    if "--rebuild" not in sys.argv:
        helpers_run()
    build()
    _ = APP
