"""Session 3, item 4: runJobManifest (Kubernetes Job), property-file output, cleanup.

Writes fixtures/spinnaker/1.25.4/features/run-job/<case>/ (application refapp, namespace golden-job).
The job image is the Redis image already loaded into the Kind node (it has /bin/sh).
Run: uv run python pocs/golden/w_run_job.py [case ...]
"""

from __future__ import annotations

import sys
import time

from cases import k8s, run_all, run_case, stage
from common import plain_pipeline
from lib import FIXTURES, dump, kubectl

D = "features/run-job"
NS = "golden-job"
KINDS = "job,pod,configmap"

OUTPUT = ("echo starting; echo SPINNAKER_PROPERTY_RELEASE=r-job-1; echo SPINNAKER_PROPERTY_COLOR=blue; "
          "echo 'SPINNAKER_CONFIG_JSON={\"nested\": {\"a\": 1}, \"list\": [1, 2]}'; echo done")


def job(name: str, script: str, *, generate: bool = False, **spec_extra) -> dict:
    meta = {"namespace": NS, ("generateName" if generate else "name"): name, "labels": {"golden": "run-job"}}
    spec = {"backoffLimit": 0, "template": {"metadata": {"labels": {"golden": "run-job"}}, "spec": {
        "restartPolicy": "Never",
        "containers": [{"name": "main", "image": "docker.io/library/redis:7.2.7-alpine",
                        "imagePullPolicy": "IfNotPresent", "command": ["sh", "-c", script]}]}}}
    spec.update(spec_extra)
    return {"apiVersion": "batch/v1", "kind": "Job", "metadata": meta, "spec": spec}


def run_job(name: str, manifest: dict, requisite=None, **extra) -> dict:
    fields = {"source": "text", "manifest": manifest, "application": "refapp", "credentials": "target-a",
              "alias": "runJob"}
    fields.update(extra)
    return k8s("1", "runJobManifest", name, requisite=requisite, **fields)


def readers() -> dict:
    return stage("2", "evaluateVariables", "Read job output", ["1"], variables=[
        {"key": "pfc", "value": "${#stage('Run job').context.propertyFileContents}"},
        {"key": "release_ctx", "value": "${#stage('Run job').context.RELEASE}"},
        {"key": "release_bare", "value": "${RELEASE}"},
        {"key": "nested", "value": "${#stage('Run job').context.nested}"},
        {"key": "job_status", "value": "${#stage('Run job').context.jobStatus}"}])


def later_objects(folder: str, delay: float = 45) -> None:
    time.sleep(delay)
    dump(FIXTURES / folder / f"after-{int(delay)}s-objects-{NS}.yaml", kubectl("-n", NS, "get", KINDS, "-o", "yaml",
                                                                            check=False))


def case(folder: str, body: dict) -> None:
    run_case(f"{D}/{folder}", body, namespaces=[NS], kinds=KINDS)
    later_objects(f"{D}/{folder}")


CASES = {
    "success": lambda: case("success-property-file", plain_pipeline("job-ok", [
        run_job("Run job", job("golden-job-ok", OUTPUT), consumeArtifactSource="propertyFile",
                propertyFile="main"), readers()])),
    "failure": lambda: case("failure-exit-code", plain_pipeline("job-fail", [
        run_job("Run job", job("golden-job-fail", "echo SPINNAKER_PROPERTY_REASON=boom; echo failing >&2; exit 3"),
                consumeArtifactSource="propertyFile", propertyFile="main")])),
    "plain": lambda: case("no-property-file-generate-name", plain_pipeline("job-plain", [
        run_job("Run job", job("golden-job-gen-", "echo plain; echo SPINNAKER_PROPERTY_IGNORED=yes", generate=True))])),
    "ttl": lambda: case("ttl-seconds-after-finished-0", plain_pipeline("job-ttl", [
        run_job("Run job", job("golden-job-ttl", OUTPUT, ttlSecondsAfterFinished=0),
                consumeArtifactSource="propertyFile", propertyFile="main")])),
    "rerun": lambda: case("same-name-second-run", plain_pipeline("job-ok", [
        run_job("Run job", job("golden-job-ok", OUTPUT), consumeArtifactSource="propertyFile",
                propertyFile="main"), readers()])),
}

if __name__ == "__main__":
    run_all(CASES, sys.argv[1:])
