"""M8: the reference scenario in single-cluster mode, plus the KubectlDeployer on a real cluster.

Environment `m8-solo` from `examples/reference/mockyard-single.yaml`: one cluster is hub and
target; both Spinnaker accounts (and both of the application's contexts) point at it, and each
account deploys into its own namespace (`release-app-a`, `release-app-b`; the template's
`namespaceA`/`namespaceB`, offered by the stand-in from `kube.targets[].namespace`).

The KubectlDeployer tests drive Gate directly (a plain pipeline with a text manifest) and check
what the emulator's own kubectl did in the cluster against the recordings
(`variants/configmap-versioning`, `failures/deploy-namespace-missing`).
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from typing import Any

import pytest
import test_live_reference as ref
from live_support import leftovers, undeclared_by_cluster

from mockyard.testing import Yard

pytestmark = [pytest.mark.live, pytest.mark.timeout(2400)]

SOLO = (
    ref.Target("target-a", "main", "release-app-a", "release-app-a"),
    ref.Target("target-b", "main", "release-app-b", "release-app-b"),
)
DEPLOYER_APP = "deployer"
NS = "deployer-a"


@pytest.fixture(scope="module")
def stack() -> Iterator[ref.Stack]:
    yield from ref.start_stack(ref.REFERENCE / "mockyard-single.yaml",
                               os.environ.get("MOCKYARD_M8_SOLO_ENV", "m8-solo"))


def new_yard(stack: ref.Stack, name: str) -> Yard:
    y = Yard(stack.session, f"tests/live/test_live_reference_single.py::{name}")
    y.begin()
    return y


def test_single_cluster_healthy(stack: ref.Stack) -> None:
    st = stack.env.status()
    assert st.healthy, st.problems()
    wiring = {c.name: c.level for c in st.wiring}
    assert wiring["spinnaker account target-a"] == wiring["spinnaker account target-b"] == "ok"
    stack.numbers.put("vm_after_up", stack.sampler.sample())


def test_first_release_single_cluster_three_times(stack: ref.Stack) -> None:
    runs = []
    previous = 0
    for i in (1, 2, 3):
        t0 = time.monotonic()
        y = new_yard(stack, f"first-release-{i}")
        reset_s = round(time.monotonic() - t0, 1)
        ref.assert_baseline(y, stack, SOLO, previous)
        m, release, timing = ref.first_release(y, stack, SOLO, f"solo{i}")
        runs.append({"run": i, "reset_seconds": reset_s, **timing, "sha": m.sha[:12]})
        previous = y.epoch
    stack.numbers.put("first_release_runs", runs)


# -- KubectlDeployer on a real cluster -------------------------------------------------------------
def deploy_pipeline(name: str, manifests: list[dict[str, Any]], *,
                    namespace: str = NS) -> dict[str, Any]:
    return {
        "application": DEPLOYER_APP,
        "name": name,
        "keepWaitingPipelines": False,
        "limitConcurrent": False,
        "stages": [{
            "refId": "deploy",
            "requisiteStageRefIds": [],
            "type": "deployManifest",
            "name": "Deploy",
            "account": "target-a",
            "cloudProvider": "kubernetes",
            "moniker": {"app": DEPLOYER_APP},
            "source": "text",
            "manifests": manifests,
            "skipExpressionEvaluation": False,
            "trafficManagement": {"enabled": False,
                                  "options": {"enableTraffic": False, "services": []}},
            "namespaceOverride": namespace,
        }],
        "triggers": [],
        "notifications": [],
        "parameterConfig": [],
    }


def config_manifests(value: str) -> list[dict[str, Any]]:
    """A versioned ConfigMap used by a Deployment (envFrom + volume), and an unversioned one."""
    return [
        {"apiVersion": "v1", "kind": "ConfigMap",
         "metadata": {"name": "app-config", "namespace": "ignored"},
         "data": {"GREETING": value}},
        {"apiVersion": "v1", "kind": "ConfigMap",
         "metadata": {"name": "plain-config", "namespace": "ignored",
                      "annotations": {"strategy.spinnaker.io/versioned": "false"}},
         "data": {"x": value}},
        {"apiVersion": "apps/v1", "kind": "Deployment",
         "metadata": {"name": "cfg-user", "namespace": "ignored"},
         "spec": {
             "replicas": 1,
             "selector": {"matchLabels": {"app": "cfg-user"}},
             "template": {
                 "metadata": {"labels": {"app": "cfg-user"}},
                 "spec": {
                     "terminationGracePeriodSeconds": 1,
                     "containers": [{
                         "name": "c", "image": "docker.io/library/python:3.12-alpine",
                         "imagePullPolicy": "IfNotPresent",
                         "command": ["sleep", "3600"],
                         "envFrom": [{"configMapRef": {"name": "app-config"}}],
                         "volumeMounts": [{"name": "cfg", "mountPath": "/cfg"}],
                     }],
                     "volumes": [{"name": "cfg", "configMap": {"name": "app-config"}}],
                 },
             },
         }},
    ]


def run_deploy(y: Yard, name: str, manifests: list[dict[str, Any]], *, namespace: str = NS,
               expected: str = "SUCCEEDED") -> Any:
    spin = y.spinnaker
    spin.ensure_application(DEPLOYER_APP)
    spin.save_pipeline(deploy_pipeline(name, manifests, namespace=namespace))
    ex = spin.trigger(DEPLOYER_APP, name)
    return ex.wait(timeout=180, expected_status=expected)


def test_kubectl_deployer_versioning_override_failure_and_reset(stack: ref.Stack) -> None:
    y = new_yard(stack, "kubectl-deployer")
    c = y.cluster("main")
    c.apply({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": NS}})
    try:
        _deployer_scenario(y, stack)
    finally:
        c.kubectl("delete", "namespace", NS, "--ignore-not-found", "--wait=false")


def _cm_names(y: Yard) -> list[str]:
    out = y.cluster("main").kubectl("get", "configmaps", "-n", NS, "-o",
                                    "jsonpath={.items[*].metadata.name}")
    return sorted(n for n in out.split() if n.startswith(("app-config", "plain-config")))


def _deployment_refs(y: Yard) -> tuple[str, str]:
    d = y.cluster("main").get("deployment", "cfg-user", namespace=NS)
    assert d is not None
    pod = d["spec"]["template"]["spec"]
    return (pod["containers"][0]["envFrom"][0]["configMapRef"]["name"],
            pod["volumes"][0]["configMap"]["name"])


def _deployer_scenario(y: Yard, stack: ref.Stack) -> None:
    findings: dict[str, Any] = {}
    # 1. multi-document apply with versioning, namespaceOverride and read-back
    ex = run_deploy(y, "versioning", config_manifests("hello"))
    assert _cm_names(y) == ["app-config-v000", "plain-config"]
    assert _deployment_refs(y) == ("app-config-v000", "app-config-v000")
    cm = y.cluster("main").get("configmap", "app-config-v000", namespace=NS)
    assert cm is not None
    assert cm["metadata"]["labels"]["moniker.spinnaker.io/sequence"] == "0"
    assert cm["metadata"]["annotations"]["artifact.spinnaker.io/version"] == "v000"
    assert cm["metadata"]["annotations"]["artifact.spinnaker.io/location"] == NS
    plain = y.cluster("main").get("configmap", "plain-config", namespace=NS)
    assert plain is not None and "moniker.spinnaker.io/sequence" not in (
        plain["metadata"].get("labels") or {})
    ctx = ex.stage("deploy")["context"]
    live = ctx["outputs.manifests"]
    assert {(o["kind"], o["metadata"]["name"]) for o in live} == {
        ("ConfigMap", "app-config-v000"), ("ConfigMap", "plain-config"),
        ("Deployment", "cfg-user")}
    assert all(o["metadata"]["namespace"] == NS for o in live)
    assert all(o["metadata"].get("uid") for o in live)  # read back from the API server
    findings["created_artifacts"] = sorted(
        (a["type"], a["name"], a.get("version", "")) for a in ctx["outputs.createdArtifacts"])
    y.cluster("main").wait_deployment("cfg-user", namespace=NS, timeout=120)
    # 2. unchanged redeploy reuses v000
    run_deploy(y, "versioning", config_manifests("hello"))
    assert _cm_names(y) == ["app-config-v000", "plain-config"]
    # 3. changed redeploy creates v001, keeps v000, rewrites the references
    ex3 = run_deploy(y, "versioning", config_manifests("bonjour"))
    assert _cm_names(y) == ["app-config-v000", "app-config-v001", "plain-config"]
    assert _deployment_refs(y) == ("app-config-v001", "app-config-v001")
    v1 = y.cluster("main").get("configmap", "app-config-v001", namespace=NS)
    assert v1 is not None and v1["metadata"]["labels"]["moniker.spinnaker.io/sequence"] == "1"
    findings["v001_artifacts"] = sorted(
        (a["type"], a["name"], a.get("version", ""))
        for a in ex3.stage("deploy")["context"]["outputs.createdArtifacts"])
    ledger = sorted((r["kind"], r["name"]) for r in y.spinnaker.applied("target-a"))
    assert ledger == [("ConfigMap", "app-config-v000"), ("ConfigMap", "app-config-v001"),
                      ("ConfigMap", "plain-config"), ("Deployment", "cfg-user")], ledger
    # 4. the recorded failure shape for a missing namespace
    bad = run_deploy(y, "missing-ns", config_manifests("x")[:1], namespace="does-not-exist",
                     expected="TERMINAL")
    exc = bad.stage("deploy")["context"]["kato.tasks"][0]["exception"]
    findings["missing_namespace_exception"] = exc
    assert exc == ref.recorded_namespace_missing("golden-ref-b", "does-not-exist"), exc
    # 5. reset deletes every ledger object (not the namespace it did not create)
    t0 = time.monotonic()
    y.reset()
    findings["reset_seconds"] = round(time.monotonic() - t0, 1)
    assert _cm_names(y) == []
    assert y.cluster("main").get("deployment", "cfg-user", namespace=NS) is None
    assert y.cluster("main").get("namespace", NS) is not None
    assert y.spinnaker.applied() == []
    stack.numbers.put("kubectl_deployer", findings)


PY = "docker.io/library/python:3.12-alpine"


def test_run_job_and_expected_artifacts_on_a_real_cluster(stack: ref.Stack) -> None:
    """runJobManifest (kubectl create of a generateName Job, wait for it, property file from
    the pod log) and a pipeline expected artifact bound from the trigger and swapped into a
    Deployment's image (golden capture 3 semantics, here with the KubectlDeployer)."""
    y = new_yard(stack, "run-job-artifacts")
    c = y.cluster("main")
    ns = "deployer-job"  # not NS: the previous test's namespace may still be terminating
    c.apply({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns}})
    try:
        spin = y.spinnaker
        spin.ensure_application(DEPLOYER_APP)
        job = {"apiVersion": "batch/v1", "kind": "Job",
               "metadata": {"generateName": "live-job-", "namespace": ns},
               "spec": {"backoffLimit": 0, "template": {"spec": {
                   "restartPolicy": "Never",
                   "containers": [{"name": "main", "image": PY, "imagePullPolicy": "IfNotPresent",
                                   "command": ["sh", "-c",
                                               "echo SPINNAKER_PROPERTY_RELEASE=r-live"]}]}}}}
        dep = {"apiVersion": "apps/v1", "kind": "Deployment",
               "metadata": {"name": "art-user", "namespace": ns},
               "spec": {"replicas": 1, "selector": {"matchLabels": {"app": "art-user"}},
                        "template": {"metadata": {"labels": {"app": "art-user"}}, "spec": {
                            "terminationGracePeriodSeconds": 1,
                            "containers": [{"name": "c", "image": "golden/app",
                                            "imagePullPolicy": "IfNotPresent",
                                            "command": ["sleep", "3600"]}]}}}}
        pipeline = deploy_pipeline("job-and-artifact", [dep], namespace=ns)
        pipeline["stages"][0]["requiredArtifactIds"] = ["img"]
        pipeline["expectedArtifacts"] = [{"id": "img", "matchArtifact": {
            "type": "docker/image", "name": "golden/app"}}]
        pipeline["stages"].append({
            "refId": "job", "requisiteStageRefIds": ["deploy"], "type": "runJobManifest",
            "name": "job", "alias": "runJob", "account": "target-a",
            "cloudProvider": "kubernetes", "source": "text", "manifest": job,
            "application": DEPLOYER_APP, "consumeArtifactSource": "propertyFile",
            "propertyFile": "main"})
        spin.save_pipeline(pipeline)
        ex = spin.trigger(DEPLOYER_APP, "job-and-artifact", artifacts=[
            {"type": "docker/image", "name": "golden/app", "reference": PY}])
        ex = ex.wait(timeout=300)
        assert ex.status == "SUCCEEDED", [
            (s["name"], s["status"], s["context"].get("exception"),
             [k.get("exception") for k in s["context"].get("kato.tasks") or []])
            for s in ex.stages()]
        d = c.get("deployment", "art-user", namespace=ns)
        assert d is not None
        assert d["spec"]["template"]["spec"]["containers"][0]["image"] == PY
        ctx = ex.stage("job")["context"]
        assert ctx["jobStatus"]["jobState"] == "Succeeded"
        assert ctx["propertyFileContents"] == {"release": "r-live"} and ctx["release"] == "r-live"
        name = ctx["jobStatus"]["name"]
        assert name.startswith("live-job-") and c.get("job", name, namespace=ns) is not None
        y.reset()
        assert c.get("job", name, namespace=ns) is None  # the ledger had it
    finally:
        c.kubectl("delete", "namespace", ns, "--ignore-not-found", "--wait=false")


def test_no_undeclared_image_and_teardown(stack: ref.Stack) -> None:
    env = stack.env
    assert undeclared_by_cluster(env) == {k: [] for k in env.clusters}
    if ref.KEEP:
        return
    t0 = time.monotonic()
    stack.backend.stop()
    stack.numbers.put("down_seconds", round(time.monotonic() - t0, 1))
    containers, network = leftovers(f"my-{env.name}-", f"mockyard-{env.name}")
    assert containers == [] and not network
