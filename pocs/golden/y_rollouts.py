"""Session 3, item 6: deployManifest of an Argo Rollouts Rollout with the controller running.

`install` loads the checksum-verified Argo Rollouts v1.8.3 image archive into the Kind node and
applies the vendored install manifest (namespace argo-rollouts). Each case deploys a Rollout
(canary: setWeight 50, pause {}; no traffic routing) and records, besides the usual case files,
rollout-timeline.json: the Rollout's status sampled every 2 s by kubectl during the run, with
the execution's deploy-stage status at the same moment, plus the Rollout object and Gate's
/manifests view at the moment the deploy stage first became final.
Writes fixtures/spinnaker/1.25.4/features/rollouts-controller/<case>/ (application refapp).
Run: uv run python pocs/golden/y_rollouts.py install | [case ...]
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx

from cases import run_all, run_case
from common import ensure_namespace, plain_pipeline
from lib import FIXTURES, TERMINAL, dump, kubectl, now_iso
from lib import deploy_stage as deploy

D = "features/rollouts-controller"
NS = "golden-ro"
KINDS = "rollouts.argoproj.io,replicaset,pod"
WORKTREE = Path(os.environ.get("GOLDEN_WORKTREE", ""))
ARCHIVE = Path(os.environ.get("ROLLOUTS_ARCHIVE", "")) if os.environ.get("ROLLOUTS_ARCHIVE") else None


def install() -> None:
    assert ARCHIVE and ARCHIVE.exists(), "set ROLLOUTS_ARCHIVE to quay.io-argoproj-argo-rollouts-v1.8.3--arm64.tar"
    print("sha256", hashlib.sha256(ARCHIVE.read_bytes()).hexdigest(), ARCHIVE.name, flush=True)
    subprocess.run([str(WORKTREE / ".tools/bin/kind-v0.31.0"), "load", "image-archive", str(ARCHIVE), "--name",
                    "golden-capture"], check=True, env={**os.environ, "KIND_EXPERIMENTAL_PROVIDER": "podman"})
    ensure_namespace("argo-rollouts")
    out = subprocess.run(["kubectl", "--context", "kind-golden-capture", "-n", "argo-rollouts", "apply",
                          "--server-side", "--force-conflicts", "-f",
                          str(WORKTREE / "vendor/argo-rollouts/1.8.3/install.yaml")],
                         capture_output=True, text=True)
    print(out.stdout[-2000:], out.stderr[-2000:], flush=True)
    kubectl("-n", "argo-rollouts", "rollout", "status", "deployment/argo-rollouts", "--timeout=300s")


def rollout(name: str, revision: str, ready: bool = True, progress_deadline: int | None = None) -> dict:
    spec = {
        "replicas": 2, "revisionHistoryLimit": 3,
        "selector": {"matchLabels": {"app": name}},
        "template": {"metadata": {"labels": {"app": name}}, "spec": {"containers": [{
            "name": "app", "image": "docker.io/library/redis:7.2.7-alpine", "imagePullPolicy": "IfNotPresent",
            "env": [{"name": "REVISION", "value": revision}],
            "readinessProbe": {"exec": {"command": ["true" if ready else "false"]}, "periodSeconds": 2}}]}},
        "strategy": {"canary": {"steps": [{"setWeight": 50}, {"pause": {}}]}},
    }
    if progress_deadline:
        spec["progressDeadlineSeconds"] = progress_deadline
    return {"apiVersion": "argoproj.io/v1alpha1", "kind": "Rollout",
            "metadata": {"name": name, "namespace": NS, "annotations": {"golden.example/revision": revision}},
            "spec": spec}


def rollout_status(name: str) -> dict:
    raw = kubectl("-n", NS, "get", "rollout", name, "-o", "json", check=False)
    try:
        obj = json.loads(raw)
    except ValueError:
        return {"error": raw[:300]}
    st = obj.get("status", {})
    keep = ("phase", "message", "currentStepIndex", "currentPodHash", "stableRS", "replicas", "updatedReplicas",
            "readyReplicas", "availableReplicas", "pauseConditions", "controllerPause", "observedGeneration",
            "conditions", "canary", "abort")
    return {"generation": obj["metadata"].get("generation"), **{k: st.get(k) for k in keep if k in st}}


class Sampler:
    def __init__(self, folder: str, name: str) -> None:
        self.folder, self.name = folder, name
        self.samples: list[dict] = []
        self.stop = False
        self.ex: str | None = None
        self.gate: str | None = None
        self.final_seen = False
        self.thread = threading.Thread(target=self.run, daemon=True)

    def during(self, cap, ex: str) -> None:
        self.ex, self.gate = ex, str(cap.gate.base_url)
        self.cap = cap
        self.thread.start()

    def run(self) -> None:
        client = httpx.Client(base_url=self.gate, timeout=60)
        start = time.time()
        while not self.stop:
            try:
                body = client.get(f"/pipelines/{self.ex}").json()
            except (httpx.HTTPError, ValueError):
                time.sleep(2)
                continue
            deploy_st = next((s for s in body.get("stages", []) if s.get("type") == "deployManifest"), {})
            entry = {"t": round(time.time() - start, 2), "at": now_iso(), "execution": body.get("status"),
                     "deployStage": deploy_st.get("status"),
                     "tasks": [[t.get("name"), t.get("status")] for t in deploy_st.get("tasks", [])],
                     "rollout": rollout_status(self.name)}
            self.samples.append(entry)
            if deploy_st.get("status") in TERMINAL and not self.final_seen:
                self.final_seen = True
                dump(FIXTURES / self.folder / "at-stage-final-rollout.yaml",
                     kubectl("-n", NS, "get", "rollout", self.name, "-o", "yaml", check=False))
                self.cap.call("at-stage-final-clouddriver-manifest", "GET",
                              f"/manifests/target-a/{NS}/rollout {self.name}",
                              note="Clouddriver's view of the Rollout when the deploy stage became final")
            if body.get("status") in TERMINAL:
                # a few more samples after the execution ended
                for _ in range(5):
                    time.sleep(2)
                    self.samples.append({"t": round(time.time() - start, 2), "at": now_iso(), "after": True,
                                         "rollout": rollout_status(self.name)})
                break
            time.sleep(2)

    def save(self) -> None:
        self.stop = True
        self.thread.join(30)
        dump(FIXTURES / self.folder / "rollout-timeline.json", {
            "generated": "derived: Rollout status (kubectl) and deploy stage status sampled every 2 s",
            "rollout": self.name, "samples": self.samples})


def case(folder: str, name: str, revision: str, **kw) -> None:
    folder = f"{D}/{folder}"
    stage_extra = kw.pop("stage_extra", {})
    s = Sampler(folder, name)
    body = plain_pipeline(f"ro-{folder.rsplit('/', 1)[-1]}", [
        deploy("1", "Deploy rollout", "target-a", None, manifests=[rollout(name, revision, **kw)], **stage_extra)])
    try:
        run_case(folder, body, namespaces=[NS], kinds=KINDS, full_snapshots=True, during=s.during, timeout=600)
    finally:
        s.save()


CASES = {
    "initial": lambda: case("initial-create", "golden-ro", "rev-1"),
    "canary": lambda: case("update-canary-pauses", "golden-ro", "rev-2"),
    "second": lambda: case("second-deploy-while-paused", "golden-ro", "rev-3"),
    "never-ready": lambda: case("never-ready-initial", "golden-ro-bad", "bad-1", ready=False, progress_deadline=60,
                                stage_extra={"overrideTimeout": True, "stageTimeoutMs": 240000}),
    "never-ready-update": lambda: case("never-ready-update", "golden-ro-upd", "upd-2", ready=False,
                                       progress_deadline=60,
                                       stage_extra={"overrideTimeout": True, "stageTimeoutMs": 240000}),
}


def never_ready_update_setup() -> None:
    case("never-ready-update-setup-rev-1", "golden-ro-upd", "upd-1")


if __name__ == "__main__":
    if sys.argv[1:] == ["install"]:
        install()
    else:
        names = sys.argv[1:] or list(CASES)
        if "never-ready-update" in names:
            CASES["never-ready-update-setup"] = never_ready_update_setup
            names.insert(names.index("never-ready-update"), "never-ready-update-setup")
        run_all(CASES, names)
