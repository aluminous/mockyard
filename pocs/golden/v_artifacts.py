"""Session 3, item 3: pipeline-level expectedArtifacts.

Writes fixtures/spinnaker/1.25.4/features/expected-artifacts/<case>/ (application refapp).
Run: uv run python pocs/golden/v_artifacts.py [case ...]
"""

from __future__ import annotations

import base64
import sys
import time

from cases import run_all, run_case, stage
from common import plain_pipeline
from features import F, Case, config, ensure_app, save
from lib import GITEA_SVC, GitRepo, deploy_stage, kubectl, session
from p_bake import FILES as BAKE_FILES

D = f"{F}/expected-artifacts"
NS = "golden-art"
STATE: dict = {}

MANIFEST = f"""apiVersion: v1
kind: ConfigMap
metadata:
  name: golden-art-cm
  namespace: {NS}
data:
  source: ARTIFACT_SOURCE
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: golden-art-app
  namespace: {NS}
spec:
  replicas: 1
  selector:
    matchLabels: {{app: golden-art-app}}
  template:
    metadata:
      labels: {{app: golden-art-app}}
    spec:
      containers:
        - name: app
          image: golden/app
          imagePullPolicy: IfNotPresent
"""
IMAGE = "docker.io/library/redis:7.2.7-alpine"


def setup() -> None:
    if STATE:
        return
    with session(f"{D}/_setup") as cap:
        repo = GitRepo(cap, "golden-artifacts")
        commit = repo.put("manifests/app.yaml", MANIFEST.replace("ARTIFACT_SOURCE", "http-file"), "app manifests")
        STATE["commit"] = commit
        STATE["url"] = repo.raw_url(commit, "manifests/app.yaml")
        krepo = GitRepo(cap, "golden-kustomize")
        kcommit = None
        for path, text in BAKE_FILES.items():
            if path.startswith("kustomize/base/"):
                kcommit = krepo.put(path, text, f"add {path}")
        STATE["kcommit"] = kcommit
        cap.save("repository-files.json", {"artifactsCommit": commit, "artifactsUrl": STATE["url"],
                                           "manifest": MANIFEST, "kustomizeCommit": kcommit,
                                           "kustomizeFiles": {k: v for k, v in BAKE_FILES.items()
                                                              if k.startswith("kustomize/base/")}})


def http_art() -> dict:
    return {"type": "http/file", "name": "manifests/app.yaml", "reference": STATE["url"],
            "version": STATE["commit"], "artifactAccount": "no-auth-http-account"}


def image_art() -> dict:
    return {"type": "docker/image", "name": "golden/app", "reference": IMAGE, "version": "7.2.7-alpine"}


def expected(id_: str, match: dict, **extra) -> dict:
    body = {"id": id_, "displayName": id_, "matchArtifact": match, "useDefaultArtifact": False,
            "usePriorArtifact": False}
    body.update(extra)
    return body


HTTP_MATCH = {"type": "http/file", "name": "manifests/app.yaml", "artifactAccount": "no-auth-http-account"}
IMAGE_MATCH = {"type": "docker/image", "name": "golden/app"}


def readers(requisite: list[str]) -> dict:
    return stage("9", "evaluateVariables", "Read artifacts", requisite, variables=[
        {"key": "trigger_artifacts", "value": "${trigger.artifacts}"},
        {"key": "resolved_expected", "value": "${trigger.resolvedExpectedArtifacts}"},
        {"key": "expected_ids", "value": "${trigger.expectedArtifacts.![id]}"}])


def deploy_by_id(id_: str, required: list[str] | None = None) -> dict:
    extra = {"requiredArtifactIds": required} if required else {}
    return deploy_stage("1", "Deploy by id", "target-a", None, source="artifact", manifestArtifactId=id_,
                        **extra)


def manual_bound() -> None:
    body = plain_pipeline("art-manual", [deploy_by_id("app-manifest", ["app-image"]), readers(["1"])],
                          expectedArtifacts=[expected("app-manifest", HTTP_MATCH), expected("app-image", IMAGE_MATCH)])
    run_case(f"{D}/manual-trigger-bound", body, namespaces=[NS], kinds="configmap,deployment",
             extra_trigger={"artifacts": [http_art(), image_art()]})


def default_used() -> None:
    cm = MANIFEST.replace("ARTIFACT_SOURCE", "default-artifact").split("---")[0]
    default = {"type": "embedded/base64", "name": "default.yaml", "reference": base64.b64encode(cm.encode()).decode(),
               "artifactAccount": "embedded-artifact"}
    body = plain_pipeline("art-default", [deploy_by_id("app-default"), readers(["1"])],
                          expectedArtifacts=[expected("app-default", HTTP_MATCH, useDefaultArtifact=True,
                                                      defaultArtifact=default)])
    run_case(f"{D}/use-default-artifact", body, namespaces=[NS], kinds="configmap")


def prior() -> None:
    body = plain_pipeline("art-prior", [deploy_by_id("app-prior", ["app-image"]), readers(["1"])],
                          expectedArtifacts=[expected("app-prior", HTTP_MATCH, usePriorArtifact=True),
                                             expected("app-image", IMAGE_MATCH, usePriorArtifact=True)])
    run_case(f"{D}/use-prior-artifact/run-1-with-artifacts", body, namespaces=[NS], kinds="configmap,deployment",
             extra_trigger={"artifacts": [http_art(), image_art()]})
    run_case(f"{D}/use-prior-artifact/run-2-without-artifacts", body, namespaces=[NS], kinds="configmap,deployment")


def unmatched() -> None:
    body = plain_pipeline("art-unmatched", [deploy_by_id("app-missing"), readers(["1"])],
                          expectedArtifacts=[expected("app-missing", HTTP_MATCH)])
    with session(f"{D}/unmatched-no-default") as cap:
        ensure_app(cap, "refapp")
        cap.save("pipeline.json", body)
        save(cap, body)
        c = Case(cap, "refapp")
        ex = c.trigger("a", body["name"])
        if ex:
            c.wait_status("a", {"SUCCEEDED", "TERMINAL", "CANCELED"}, 300)
        else:
            # Gate answered 4xx: is an execution stored anyway, and where is the message?
            time.sleep(5)
            cfg = config(cap, "refapp", body["name"])
            cap.call("executions-of-config", "GET", "/executions",
                     params={"pipelineConfigIds": cfg["id"], "limit": "5"},
                     note="executions of this config after the rejected trigger")
            log = kubectl("-n", "spinnaker", "logs", "deploy/spin-orca", "--since=2m", check=False)
            gate_log = kubectl("-n", "spinnaker", "logs", "deploy/spin-gate", "--since=2m", check=False)
            cap.save("service-log-excerpt.json", {
                "note": "Orca and Gate log lines mentioning the expected artifact around the rejected trigger",
                "orca": [ln for ln in log.splitlines() if "app-missing" in ln or "rtifact" in ln][-30:],
                "gate": [ln for ln in gate_log.splitlines() if "app-missing" in ln or "rtifact" in ln
                         or "400" in ln][-30:]})
        c.done()


def bake_by_id() -> None:
    repo_url = f"{GITEA_SVC}/harness/golden-kustomize.git"
    default = {"type": "git/repo", "name": repo_url, "reference": repo_url, "version": STATE["kcommit"],
               "artifactAccount": "gitea"}
    bake = stage("1", "bakeManifest", "Bake by id", templateRenderer="KUSTOMIZE",
                 inputArtifact={"account": "gitea", "id": "kustomize-repo"},
                 kustomizeFilePath="kustomize/base/kustomization.yaml", outputName="golden-baked-id",
                 expectedArtifacts=[expected("baked-id", {"type": "embedded/base64", "name": "golden-baked-id",
                                                          "artifactAccount": "embedded-artifact"})])
    body = plain_pipeline("art-bake-id", [bake, readers(["1"])], expectedArtifacts=[
        expected("kustomize-repo", {"type": "git/repo", "name": repo_url, "artifactAccount": "gitea"},
                 useDefaultArtifact=True, defaultArtifact=default)])
    run_case(f"{D}/bake-input-artifact-by-id", body)


def bake_by_id_from_trigger() -> None:
    repo_url = f"{GITEA_SVC}/harness/golden-kustomize.git"
    art = {"type": "git/repo", "name": repo_url, "reference": repo_url, "version": STATE["kcommit"],
           "artifactAccount": "gitea"}
    bake = stage("1", "bakeManifest", "Bake by id", templateRenderer="KUSTOMIZE",
                 inputArtifact={"account": "gitea", "id": "kustomize-repo-t"},
                 kustomizeFilePath="kustomize/base/kustomization.yaml", outputName="golden-baked-t",
                 expectedArtifacts=[expected("baked-t", {"type": "embedded/base64", "name": "golden-baked-t",
                                                         "artifactAccount": "embedded-artifact"})])
    body = plain_pipeline("art-bake-trigger", [bake], expectedArtifacts=[
        expected("kustomize-repo-t", {"type": "git/repo", "name": repo_url})])
    run_case(f"{D}/bake-input-artifact-by-id-from-trigger", body, extra_trigger={"artifacts": [art]})


CASES = {
    "manual-bound": manual_bound, "default": default_used, "prior": prior, "unmatched": unmatched,
    "bake-id": bake_by_id, "bake-id-trigger": bake_by_id_from_trigger,
}

if __name__ == "__main__":
    setup()
    run_all(CASES, sys.argv[1:])
