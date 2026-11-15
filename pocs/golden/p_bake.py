"""Session 2, scenario 7: bakeManifest with KUSTOMIZE (git/repo artifact from Gitea).

Orca reaches Rosco through golden/rosco-proxy and Rosco reaches Clouddriver through
golden/clouddriver-proxy; both journals are saved per case (rosco-requests.json,
rosco-clouddriver-requests.json). Writes fixtures/spinnaker/1.25.4/stages/bake-manifest/<case>/.
Run: uv run python pocs/golden/p_bake.py [case ...]
"""

from __future__ import annotations

import json
import sys

import httpx

from cases import run_all, run_case, stage
from common import APP, plain_pipeline
from lib import FIXTURES, GITEA_SVC, GitRepo, deploy_stage, dump, port_forward, session

B = "stages/bake-manifest"
REPO = "golden-kustomize"
STATE: dict = {}

FILES = {
    "kustomize/base/kustomization.yaml": "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\n"
                                         "resources:\n  - deployment.yaml\n  - configmap.yaml\n",
    "kustomize/base/deployment.yaml": """apiVersion: apps/v1
kind: Deployment
metadata:
  name: golden-baked
spec:
  replicas: 1
  selector:
    matchLabels: {app: golden-baked}
  template:
    metadata:
      labels: {app: golden-baked}
    spec:
      containers:
        - name: web
          image: docker.io/library/python:3.12-alpine
          imagePullPolicy: IfNotPresent
          command: ["python", "-m", "http.server", "8080"]
          envFrom:
            - configMapRef: {name: golden-baked-cfg}
""",
    "kustomize/base/configmap.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: golden-baked-cfg\ndata:\n  greeting: base\n",
    "kustomize/overlays/test/kustomization.yaml": """apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
namespace: golden-bake
resources:
  - ../../base
commonLabels:
  golden.example/baked-by: rosco
commonAnnotations:
  golden.example/overlay: test
""",
    # Not used by the recorded cases after the first run: with patchesStrategicMerge, kustomize
    # under QEMU took 21-37 s, beyond Orca's 20 s read timeout to Rosco
    # (see overlay-first-bake-timeout/, recorded with this patch in overlays/test).
    "kustomize/overlays/patched/kustomization.yaml": """apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
namespace: golden-bake
resources:
  - ../../base
patchesStrategicMerge:
  - greeting.yaml
""",
    "kustomize/overlays/patched/greeting.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: golden-baked-cfg\ndata:\n  greeting: overlay\n",
    "kustomize/broken/kustomization.yaml": "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\n"
                                           "resources:\n  - does-not-exist.yaml\n",
}


def setup(cap) -> None:
    if "commit" in STATE:
        return
    repo = GitRepo(cap, REPO)
    commit = None
    for path, text in FILES.items():
        commit = repo.put(path, text, f"add {path}")
    STATE["commit"] = commit
    cap.save("../repository-files.json", {"note": "files pushed to Gitea harness/golden-kustomize", "commit": commit,
                                          "files": FILES})


def repo_artifact() -> dict:
    return {"type": "git/repo", "name": f"{GITEA_SVC}/harness/{REPO}.git", "reference": f"{GITEA_SVC}/harness/{REPO}.git",
            "version": STATE["commit"], "artifactAccount": "gitea"}


def bake(ref: str, name: str, path: str, output: str, requisite=None, **extra) -> dict:
    return stage(ref, "bakeManifest", name, requisite, templateRenderer="KUSTOMIZE",
                 inputArtifact={"account": "gitea", "artifact": repo_artifact()}, kustomizeFilePath=path,
                 outputName=output, expectedArtifacts=[{
                     "id": f"{output}-id", "displayName": output, "useDefaultArtifact": False, "usePriorArtifact": False,
                     "defaultArtifact": {}, "matchArtifact": {"type": "embedded/base64", "name": output, "customKind": False,
                                                              "artifactAccount": "embedded-artifact"}}], **extra)


def proxy_journals(folder: str, since: dict) -> None:
    for svc, fname in (("rosco-proxy", "rosco-requests.json"), ("clouddriver-proxy", "rosco-clouddriver-requests.json")):
        with port_forward("golden", f"service/{svc}", 8080) as url:
            lines = httpx.get(f"{url}/_requests", params={"since": since.get(svc, 0)}, timeout=60).text.splitlines()
        dump(FIXTURES / folder / fname, {"note": f"exchanges recorded by golden/{svc} (recording reverse proxy)",
                                         "requests": [json.loads(x) for x in lines[1:]]})


def proxy_seqs() -> dict:
    out = {}
    for svc in ("rosco-proxy", "clouddriver-proxy"):
        with port_forward("golden", f"service/{svc}", 8080) as url:
            out[svc] = json.loads(httpx.get(f"{url}/_requests", params={"since": 10**9}).text.splitlines()[0])["lastSeq"]
    return out


def case(folder: str, build) -> None:
    with session(f"{B}/_setup") as cap:
        setup(cap)
    since = proxy_seqs()
    run_case(f"{B}/{folder}", build(), namespaces=["golden-bake"], kinds="configmap,deployment")
    proxy_journals(f"{B}/{folder}", since)


CASES = {
    "bake-overlay-deploy": lambda: case("overlay-then-deploy", lambda: plain_pipeline("bake-overlay", [
        bake("1", "Bake overlay", "kustomize/overlays/test/kustomization.yaml", "golden-baked",
             overrides={"ignored": "kustomize ignores overrides"}),
        deploy_stage("2", "Deploy baked manifest", "target-a", None, requisite=["1"], source="artifact",
                     manifestArtifactId="golden-baked-id", manifestArtifactAccount="embedded-artifact",
                     skipExpressionEvaluation=True),
        stage("3", "evaluateVariables", "Read bake outputs", ["2"], variables=[
            {"key": "baked_artifacts", "value": "${#stage('Bake overlay').outputs.artifacts}"},
            {"key": "baked_reference_prefix", "value": "${#stage('Bake overlay').outputs.artifacts[0].reference.substring(0, 20)}"},
            {"key": "deployed", "value": "${#stage('Deploy baked manifest').context['outputs.manifestNamesByNamespace']}"}]),
    ])),
    "bake-base": lambda: case("base-only", lambda: plain_pipeline("bake-base", [
        bake("1", "Bake base", "kustomize/base/kustomization.yaml", "golden-baked-base")])),
    "bake-broken": lambda: case("broken-kustomization", lambda: plain_pipeline("bake-broken", [
        bake("1", "Bake broken", "kustomize/broken/kustomization.yaml", "golden-baked-broken"),
        deploy_stage("2", "Deploy never", "target-a", None, requisite=["1"], source="artifact",
                     manifestArtifactId="golden-baked-broken-id", manifestArtifactAccount="embedded-artifact")])),
    "bake-missing-path": lambda: case("missing-kustomization-path", lambda: plain_pipeline("bake-missing", [
        bake("1", "Bake missing path", "kustomize/nope/kustomization.yaml", "golden-baked-missing")])),
}

_ = APP

if __name__ == "__main__":
    run_all(CASES, sys.argv[1:])
