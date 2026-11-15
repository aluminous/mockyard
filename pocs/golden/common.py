"""Prerequisites shared by the scenario scripts (idempotent)."""

from __future__ import annotations

import copy
import json
import time
from pathlib import Path

from lib import GITEA_SVC, SINK_SVC, Capture, GitRepo, kubectl

INPUTS = Path(__file__).resolve().parent / "inputs"
APP = "refapp"
TEMPLATE_ID = "golden-reference"
REPO = "golden-manifests"


def template() -> dict:
    return json.loads((INPUTS / "template-reference.json").read_text())


def manifest(name: str, namespace: str, **subs: str) -> str:
    text = (INPUTS / "manifests" / name).read_text().replace("NAMESPACE", namespace)
    for key, value in subs.items():
        text = text.replace(key, value)
    return text


def ensure_namespace(*names: str) -> None:
    for name in names:
        kubectl("create", "namespace", name, check=False)


def ensure_app(cap: Capture) -> None:
    if cap.gate.get(f"/applications/{APP}").status_code != 200:
        cap.ensure_application(APP)


def ensure_template(cap: Capture, tpl: dict | None = None) -> None:
    tpl = tpl or template()
    if cap.gate.get(f"/v2/pipelineTemplates/{tpl['id']}").status_code == 200:
        resp = cap.call(None, "POST", f"/v2/pipelineTemplates/update/{tpl['id']}", json_body=tpl)
    else:
        resp = cap.call(None, "POST", "/v2/pipelineTemplates/create", json_body=tpl)
    resp.raise_for_status()


def ensure_repo(cap: Capture, revision: str = "rev-1", namespace: str = "golden-ref") -> tuple[GitRepo, str]:
    repo = GitRepo(cap, REPO)
    commit = repo.put("manifests/rollout.yaml", manifest("rollout.yaml", namespace, REVISION=revision),
                      f"rollout {revision}")
    return repo, commit


def instance(name: str, commit: str, *, callback: str | None = None, template_id: str = TEMPLATE_ID,
             variables: dict | None = None, **extra) -> dict:
    vars_ = {
        "manifestRepoUrl": f"{GITEA_SVC}/harness/{REPO}",
        "manifestRef": commit,
        "callbackUrl": callback or f"{SINK_SVC}/hook/ok",
        "accountA": "target-a",
        "accountB": "target-b",
        "namespace": "golden-ref",
    }
    vars_.update(variables or {})
    body = {
        "schema": "v2",
        "application": APP,
        "name": name,
        "template": {
            "artifactAccount": "front50ArtifactCredentials",
            "reference": f"spinnaker://{template_id}",
            "type": "front50/pipelineTemplate",
        },
        "variables": vars_,
        "exclude": [],
        "triggers": [],
        "parameterConfig": [],
        "notifications": [],
        "stages": [],
        "type": "templatedPipeline",
        "limitConcurrent": False,
        "keepWaitingPipelines": False,
    }
    body.update(extra)
    return body


def plain_pipeline(name: str, stages: list[dict], **extra) -> dict:
    body = {
        "application": APP, "name": name, "keepWaitingPipelines": False, "limitConcurrent": False,
        "parameterConfig": [], "triggers": [], "notifications": [], "stages": stages,
    }
    body.update(extra)
    return body


def save_and_wait(cap: Capture, pipeline: dict, record: str | None = None, predicate=None) -> dict:
    """Save a pipeline and wait until Gate serves the new version (by `updateTs` change)."""
    before = cap.pipeline_config(APP, pipeline["name"])
    before_ts = (before or {}).get("updateTs")
    body = copy.deepcopy(pipeline)
    if before and "id" not in body:
        # Front50 rejects a save of an existing name without its id (400 "already exists").
        body["id"] = before["id"]
    resp = cap.save_pipeline(body, name=record)
    if resp.status_code >= 300:
        raise RuntimeError(f"save failed {resp.status_code}: {resp.text}")
    cfg, _ = cap.wait_config(APP, pipeline["name"],
                             predicate or (lambda c: c.get("updateTs") != before_ts))
    return cfg


def manual_trigger(**parameters) -> dict:
    return {"type": "manual", "user": "golden-capture", "parameters": parameters}


def wait_running(cap: Capture, execution_id: str, timeout: float = 300) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        body = cap.gate.get(f"/pipelines/{execution_id}").json()
        if body.get("status") == "RUNNING":
            return body
        time.sleep(1)
    raise RuntimeError("execution never RUNNING")
