"""Session 2, scenarios 4-6: findArtifactsFromResource, patchManifest, deleteManifest.

Each pipeline first deploys a small Deployment + versioned ConfigMap + Service (stage "Deploy
base"), then exercises the stage. Writes fixtures/spinnaker/1.25.4/stages/{find-artifacts-from-
resource,patch-manifest,delete-manifest}/<case>/.
Run: uv run python pocs/golden/m_manifests.py [case ...]
"""

from __future__ import annotations

import sys

from cases import k8s, run_all, run_case, stage, wait
from common import APP, plain_pipeline
from j_preconditions import configmap, deploy_text, deployment
from lib import GitRepo, http_artifact

F = "stages/find-artifacts-from-resource"
P = "stages/patch-manifest"
D = "stages/delete-manifest"


def base(ns: str, ref: str = "1") -> dict:
    dep = deployment("golden-web", ns)
    pod = dep["spec"]["template"]["spec"]
    pod["containers"][0]["envFrom"] = [{"configMapRef": {"name": "golden-cfg"}}]
    dep["metadata"]["labels"] = {"tier": "web"}
    svc = {"apiVersion": "v1", "kind": "Service", "metadata": {"name": "golden-web", "namespace": ns, "labels": {"tier": "web"}},
           "spec": {"selector": {"app": "golden-web"}, "ports": [{"port": 80, "targetPort": 8080}]}}
    cm = configmap("golden-cfg", ns, greeting="hello")
    cm["metadata"]["labels"] = {"tier": "web"}
    plain = configmap("golden-plain", ns, a="b")
    plain["metadata"]["labels"] = {"tier": "web"}
    plain["metadata"]["annotations"] = {"strategy.spinnaker.io/versioned": "false"}
    return deploy_text(ref, "Deploy base", "target-a", [dep, svc, cm, plain])


def find(ref: str, name: str, ns: str, manifest: str, requisite: list[str], **extra) -> dict:
    return k8s(ref, "findArtifactsFromResource", name, "target-a", requisite, location=ns, manifestName=manifest,
               mode="static", app=APP, **extra)


def patch(ref: str, name: str, ns: str, manifest: str, body, strategy: str, requisite: list[str], record: bool = True,
          **extra) -> dict:
    fields = {"location": ns, "manifestName": manifest, "mode": "static", "app": APP, "moniker": {"app": APP},
              "options": {"mergeStrategy": strategy, "record": record}}
    if body is not None:
        fields.update(source="text", patchBody=body)
    fields.update(extra)
    return k8s(ref, "patchManifest", name, "target-a", requisite, **fields)


def delete(ref: str, name: str, ns: str, requisite: list[str], **fields) -> dict:
    return k8s(ref, "deleteManifest", name, "target-a", requisite, location=ns, app=APP, **fields)


def find_cases() -> dict:
    ns = "golden-find"
    ok = plain_pipeline("find-static", [
        base(ns),
        find("2", "Find web artifacts", ns, "deployment golden-web", ["1"]),
        find("3", "Find configmap artifacts", ns, "configMap golden-cfg-v000", ["1"]),
        k8s("4", "findArtifactsFromResource", "Find dynamic newest configmap", "target-a", ["1"], location=ns,
            mode="dynamic", cluster="configMap golden-cfg", criteria="newest", kind="configMap", app=APP),
        stage("5", "evaluateVariables", "Read found artifacts", ["2", "3", "4"], variables=[
            {"key": "web_artifacts", "value": "${#stage('Find web artifacts').outputs.artifacts}"},
            {"key": "web_artifact_types", "value": "${#stage('Find web artifacts').outputs.artifacts.![type]}"},
            {"key": "web_image", "value": "${#stage('Find web artifacts').outputs.artifacts.?[type == 'docker/image'][0].reference}"},
            {"key": "web_manifest_kind", "value": "${#stage('Find web artifacts').outputs.manifest.kind}"},
            {"key": "cfg_artifacts", "value": "${#stage('Find configmap artifacts').outputs.artifacts}"},
            {"key": "dynamic_artifacts", "value": "${#stage('Find dynamic newest configmap').outputs.artifacts}"},
        ]),
        deploy_text("6", "Deploy using found image", "target-a", [{
            "apiVersion": "v1", "kind": "Pod", "metadata": {"name": "golden-found-image", "namespace": ns},
            "spec": {"containers": [{"name": "c", "image": "${#stage('Find web artifacts').outputs.artifacts.?[type == 'docker/image'][0].reference}",
                                     "command": ["sleep", "3600"], "imagePullPolicy": "IfNotPresent"}]}}], ["5"]),
    ])
    missing = plain_pipeline("find-missing", [find("1", "Find missing resource", ns, "deployment golden-nope", [])])
    return {
        "find-static": lambda: run_case(f"{F}/static-and-dynamic", ok, namespaces=[ns]),
        "find-missing": lambda: run_case(f"{F}/not-found", missing, namespaces=[ns]),
    }


def patch_cases() -> dict:
    ns = "golden-patch"

    def with_artifact_setup(cap) -> None:
        repo = GitRepo(cap, "golden-patch")
        commit = repo.put("patches/labels.yaml", "metadata:\n  labels:\n    patched-from-artifact: \"yes\"\n", "patch body")
        art = http_artifact(repo.raw_url(commit, "patches/labels.yaml"), commit, "patches/labels.yaml")
        PATCH_ART["artifact"] = art

    def ok() -> None:
        with_art = patch("6", "Patch from artifact", ns, "deployment golden-web", None, "strategic", ["5"],
                         record=False, source="artifact", manifestArtifact=PATCH_ART["artifact"],
                         manifestArtifactAccount="no-auth-http-account")
        pipe = plain_pipeline("patch-strategies", [
            base(ns),
            patch("2", "Patch strategic", ns, "deployment golden-web",
                  [{"metadata": {"labels": {"patched-strategic": "yes"}},
                    "spec": {"template": {"metadata": {"labels": {"rev": "${parameters.rev}"}}}}}], "strategic", ["1"]),
            patch("3", "Patch merge", ns, "deployment golden-web",
                  [{"metadata": {"annotations": {"golden.example/merge": "yes"}}}], "merge", ["2"]),
            patch("4", "Patch json", ns, "deployment golden-web",
                  [{"op": "add", "path": "/metadata/labels/patched-json", "value": "yes"},
                   {"op": "replace", "path": "/spec/replicas", "value": 2}], "json", ["3"]),
            patch("5", "Patch legacy map body", ns, "service golden-web",
                  {"metadata": {"labels": {"patched-map": "yes"}}}, "strategic", ["4"]),
            with_art,
            stage("7", "evaluateVariables", "Read patch outputs", ["6"], variables=[
                {"key": "strategic_outputs", "value": "${#stage('Patch strategic').outputs}"},
                {"key": "json_manifests", "value": "${#stage('Patch json').outputs['outputs.manifests'].size()}"},
            ]),
        ], parameterConfig=[{"name": "rev", "default": "r1"}])
        # template body references the artifact, so the pipeline is built after setup
        run_case(f"{P}/strategies", pipe, {"rev": "r-patch-1"}, namespaces=[ns])

    PATCH_ART: dict = {}

    def ok_with_setup() -> None:
        from lib import session
        with session(f"{P}/strategies") as cap:
            with_artifact_setup(cap)
        ok()

    missing = plain_pipeline("patch-missing", [patch("1", "Patch missing object", ns, "deployment golden-nope",
                                                     [{"metadata": {"labels": {"x": "y"}}}], "strategic", [])])
    bad_json = plain_pipeline("patch-bad-json", [base(ns), patch("2", "Patch json bad path", ns, "deployment golden-web",
                                                                 [{"op": "replace", "path": "/spec/nope/deep", "value": 1}],
                                                                 "json", ["1"])])
    return {
        "patch-strategies": ok_with_setup,
        "patch-missing": lambda: run_case(f"{P}/missing-object", missing, namespaces=[ns]),
        "patch-bad-json": lambda: run_case(f"{P}/invalid-json-patch", bad_json, namespaces=[ns]),
    }


def delete_cases() -> dict:
    ns = "golden-del"
    static = plain_pipeline("delete-static", [
        base(ns),
        wait("2", "Pause", 2, ["1"]),
        delete("3", "Delete deployment", ns, ["2"], manifestName="deployment golden-web", mode="static",
               options={"cascading": True, "gracePeriodSeconds": 0}),
        delete("4", "Delete versioned configmap", ns, ["3"], manifestName="configMap golden-cfg-v000", mode="static",
               options={"cascading": True}),
        delete("5", "Delete absent", ns, ["4"], manifestName="configMap golden-never-existed", mode="static",
               options={"cascading": True}),
    ])
    dynamic = plain_pipeline("delete-dynamic", [
        base(ns),
        delete("2", "Delete by label", ns, ["1"], mode="label", kinds=["configMap", "service"],
               labelSelectors={"selectors": [{"kind": "EQUALS", "key": "tier", "values": ["web"]}]},
               options={"cascading": False, "gracePeriodSeconds": 5}),
        delete("3", "Delete dynamic newest", ns, ["2"], mode="dynamic", cluster="deployment golden-web",
               criteria="newest", kind="deployment", options={"cascading": True}),
    ])
    return {
        "delete-static": lambda: run_case(f"{D}/static", static, namespaces=[ns]),
        "delete-dynamic": lambda: run_case(f"{D}/label-and-dynamic", dynamic, namespaces=[ns]),
    }


CASES = {**find_cases(), **patch_cases(), **delete_cases()}

if __name__ == "__main__":
    run_all(CASES, sys.argv[1:])
