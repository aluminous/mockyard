"""Scenario C: variants (sequential template, ConfigMap/Secret versioning, namespaceOverride,
skipExpressionEvaluation, re-runs of the reference pipeline).

Writes fixtures/spinnaker/1.25.4/variants/<variant>/. Run: uv run python pocs/golden/c_variants.py [variant...]
"""

from __future__ import annotations

import copy
import sys

import common
from b_reference import capture_run
from common import APP, ensure_namespace, instance, manual_trigger, plain_pipeline
from lib import SINK_SVC, GitRepo, deploy_stage, http_artifact, objects_yaml, session


def sequential() -> None:
    ensure_namespace("golden-seq", "golden-seq-b")
    with session("variants/sequential") as cap:
        common.ensure_app(cap)
        tpl = common.template()
        tpl["id"] = "golden-reference-seq"
        tpl["metadata"]["name"] = "Golden reference sequential"
        stages = tpl["pipeline"]["stages"]
        stages[2]["requisiteStageRefIds"] = ["deployA"]
        common.ensure_template(cap, tpl)
        cap.save("template.json", tpl)
        _, commit = common.ensure_repo(cap, revision="seq-1", namespace="golden-seq")
        pipe = instance("ref-sequential", commit, template_id="golden-reference-seq",
                        callback=f"{SINK_SVC}/hook/sequential", variables={"namespace": "golden-seq"})
        cap.save("pipeline-instance.json", pipe)
        common.save_and_wait(cap, pipe, record="save-pipeline")
        capture_run(cap, "run1", "ref-sequential", {"releaseId": "r-seq"}, ["golden-seq", "golden-seq-b"], "/hook/sequential",
                    full=False)


def configmap_versioning() -> None:
    ns = "golden-cm"
    ensure_namespace(ns)
    with session("variants/configmap-versioning") as cap:
        common.ensure_app(cap)
        repo = GitRepo(cap, "golden-cm")
        runs = [("run1-initial", "hello"), ("run2-unchanged", "hello"), ("run3-changed", "bonjour")]
        for run_name, greeting in runs:
            text = common.manifest("configmap-deployment.yaml", ns, GREETING=greeting)
            commit = repo.put("manifests/app.yaml", text, f"{run_name}")
            cap.save(f"{run_name}-manifest.yaml", text)
            art = http_artifact(repo.raw_url(commit, "manifests/app.yaml"), commit, "manifests/app.yaml")
            pipe = plain_pipeline("cm-versioning", [deploy_stage("1", "Deploy app with config", "target-a", art,
                                                                skipExpressionEvaluation=True)])
            common.save_and_wait(cap, pipe, record=f"{run_name}-save")
            seq = cap.sink_seq()
            ex = cap.trigger(APP, "cm-versioning", manual_trigger(), record=f"{run_name}-trigger")
            cap.poll(ex, name=run_name)
            cap.echo_events(ex, seq, run_name)
            cap.save(f"{run_name}-objects.yaml", objects_yaml(ns, "configmap,secret,deployment,replicaset"))


def namespace_override() -> None:
    ensure_namespace("golden-ovr")
    with session("variants/namespace-override") as cap:
        common.ensure_app(cap)
        _, commit = common.ensure_repo(cap, revision="ovr-1", namespace="golden-ref")
        art = http_artifact(f"{common.GITEA_SVC}/harness/{common.REPO}/raw/commit/{commit}/manifests/rollout.yaml",
                            commit, "manifests/rollout.yaml")
        pipe = plain_pipeline("ns-override", [deploy_stage("1", "Deploy with override", "target-b", art,
                                                           namespaceOverride="golden-ovr",
                                                           skipExpressionEvaluation=True)])
        cap.save("pipeline.json", pipe)
        common.save_and_wait(cap, pipe, record="save-pipeline")
        seq = cap.sink_seq()
        ex = cap.trigger(APP, "ns-override", manual_trigger(), record="trigger")
        cap.poll(ex, name="run1")
        cap.echo_events(ex, seq, "run1")
        cap.save("run1-objects-golden-ovr.yaml", objects_yaml("golden-ovr"))


SPEL_MANIFEST = """apiVersion: v1
kind: ConfigMap
metadata:
  name: NAME
  namespace: golden-expr
  annotations:
    golden.example/release: "${parameters.releaseId}"
data:
  release: "${parameters.releaseId}"
  mixed: "release-${parameters.releaseId}-${execution.application}"
  number: "${#toInt('7') + 1}"
  undefined: "${parameters.nope.missing}"
"""


def skip_expression() -> None:
    ensure_namespace("golden-expr")
    with session("variants/skip-expression-evaluation") as cap:
        common.ensure_app(cap)
        repo = GitRepo(cap, "golden-expr")
        commits = {}
        for name in ("cm-artifact-skip-true", "cm-artifact-skip-false"):
            commits[name] = repo.put(f"manifests/{name}.yaml", SPEL_MANIFEST.replace("NAME", name), name)
        stages = []
        for i, (name, skip) in enumerate([("cm-artifact-skip-true", True), ("cm-artifact-skip-false", False)]):
            art = http_artifact(repo.raw_url(commits[name], f"manifests/{name}.yaml"), commits[name],
                                f"manifests/{name}.yaml")
            stages.append(deploy_stage(str(i + 1), f"Artifact skip={skip}", "target-a", art,
                                       skipExpressionEvaluation=skip))
        text_manifest = {
            "apiVersion": "v1", "kind": "ConfigMap",
            "metadata": {"name": "NAME", "namespace": "golden-expr",
                         "annotations": {"golden.example/release": "${parameters.releaseId}"}},
            "data": {"release": "${parameters.releaseId}",
                     "mixed": "release-${parameters.releaseId}-${execution.application}",
                     "number": "${#toInt('7') + 1}", "undefined": "${parameters.nope.missing}"},
        }
        for i, (name, skip) in enumerate([("cm-text-skip-true", True), ("cm-text-skip-false", False)]):
            m = copy.deepcopy(text_manifest)
            m["metadata"]["name"] = name
            stages.append(deploy_stage(str(i + 3), f"Text skip={skip}", "target-a", manifests=[m],
                                       skipExpressionEvaluation=skip))
        pipe = plain_pipeline("skip-expr", stages, parameterConfig=[{"name": "releaseId", "default": "r-default"}])
        cap.save("pipeline.json", pipe)
        cap.save("artifact-manifest-template.yaml", SPEL_MANIFEST)
        common.save_and_wait(cap, pipe, record="save-pipeline")
        cap.call("pipeline-config", "GET", f"/applications/{APP}/pipelineConfigs/skip-expr")
        seq = cap.sink_seq()
        ex = cap.trigger(APP, "skip-expr", manual_trigger(releaseId="r-expr-1"), record="trigger")
        cap.poll(ex, name="run1")
        cap.echo_events(ex, seq, "run1")
        cap.save("run1-objects-golden-expr.yaml", objects_yaml("golden-expr", "configmap"))


SAFE_MANIFEST = SPEL_MANIFEST.replace('  number: "${#toInt(\'7\') + 1}"\n', "")


def skip_expression_safe() -> None:
    """Same as skip_expression without the int-producing expression, so every stage can deploy."""
    ensure_namespace("golden-expr2")
    with session("variants/skip-expression-evaluation-safe") as cap:
        common.ensure_app(cap)
        repo = GitRepo(cap, "golden-expr")
        stages = []
        for i, (name, skip) in enumerate([("cm2-artifact-skip-true", True), ("cm2-artifact-skip-false", False)]):
            text = SAFE_MANIFEST.replace("NAME", name).replace("golden-expr", "golden-expr2")
            commit = repo.put(f"manifests/{name}.yaml", text, name)
            art = http_artifact(repo.raw_url(commit, f"manifests/{name}.yaml"), commit, f"manifests/{name}.yaml")
            stages.append(deploy_stage(str(i + 1), f"Artifact skip={skip}", "target-a", art,
                                       skipExpressionEvaluation=skip))
        for i, (name, skip) in enumerate([("cm2-text-skip-true", True), ("cm2-text-skip-false", False)]):
            m = {"apiVersion": "v1", "kind": "ConfigMap",
                 "metadata": {"name": name, "namespace": "golden-expr2",
                              "annotations": {"golden.example/release": "${parameters.releaseId}"}},
                 "data": {"release": "${parameters.releaseId}",
                          "mixed": "release-${parameters.releaseId}-${execution.application}",
                          "undefined": "${parameters.nope.missing}"}}
            stages.append(deploy_stage(str(i + 3), f"Text skip={skip}", "target-a", manifests=[m],
                                       skipExpressionEvaluation=skip))
        pipe = plain_pipeline("skip-expr-safe", stages, parameterConfig=[{"name": "releaseId", "default": "r-default"}])
        cap.save("pipeline.json", pipe)
        cap.save("artifact-manifest-template.yaml", SAFE_MANIFEST)
        common.save_and_wait(cap, pipe, record="save-pipeline")
        seq = cap.sink_seq()
        ex = cap.trigger(APP, "skip-expr-safe", manual_trigger(releaseId="r-expr-2"), record="trigger")
        cap.poll(ex, name="run1")
        cap.echo_events(ex, seq, "run1")
        cap.save("run1-objects-golden-expr2.yaml", objects_yaml("golden-expr2", "configmap"))


def rerun() -> None:
    ns = "golden-ref"
    with session("variants/rerun") as cap:
        common.ensure_app(cap)
        common.ensure_template(cap)
        repo, commit1 = common.ensure_repo(cap, revision="rev-1", namespace=ns)
        pipe = instance("ref-parallel", commit1, callback=f"{SINK_SVC}/hook/rerun")
        common.save_and_wait(cap, pipe, record="save-pipeline-rev1")
        cap.save("before-objects.yaml", objects_yaml(ns))
        capture_run(cap, "run2-unchanged", "ref-parallel", {"releaseId": "r-002"}, [ns, ns + "-b"], "/hook/rerun", full=False)
        commit2 = repo.put("manifests/rollout.yaml", common.manifest("rollout.yaml", ns, REVISION="rev-2"), "rev-2")
        cap.save("manifest-rev2.yaml", common.manifest("rollout.yaml", ns, REVISION="rev-2"))
        pipe2 = instance("ref-parallel", commit2, callback=f"{SINK_SVC}/hook/rerun")
        common.save_and_wait(cap, pipe2, record="save-pipeline-rev2")
        capture_run(cap, "run3-changed", "ref-parallel", {"releaseId": "r-003"}, [ns, ns + "-b"], "/hook/rerun", full=False)


VARIANTS = {"sequential": sequential, "configmap": configmap_versioning, "namespace": namespace_override,
            "skipexpr": skip_expression, "skipexpr-safe": skip_expression_safe, "rerun": rerun}

if __name__ == "__main__":
    for name in sys.argv[1:] or list(VARIANTS):
        print("== variant", name, flush=True)
        VARIANTS[name]()
