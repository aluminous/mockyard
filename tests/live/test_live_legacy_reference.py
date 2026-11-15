"""M10: the reference scenario on the legacy profile, three clusters, environment `m10-ref`.

`examples/reference/mockyard-legacy.yaml`: the same files as the modern reference scenario
(docs/reference-scenario.md) on Kubernetes 1.21.14, Argo Rollouts 1.4.1 and Istio 1.10.6 in
every cluster (on arm64: the published pilot image and the placeholder gateway,
docs/legacy.md). The modern module's tests run unchanged against this stack (imported below);
the legacy checks here add the versions, the Spinnaker emulator's kubectl against a 1.21 API
server, and the egress report. The generic scenario helpers at the bottom (second release,
partial failure) take the targets as a parameter and are shared with the single-cluster and
mixed modules.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Iterator, Sequence
from typing import Any

import pytest
import test_live_reference as ref
from test_live_reference import (  # noqa: F401 - collected here, against the legacy stack
    test_environment_healthy_with_spinnaker_accounts,
    test_first_release_three_times_with_reset,
    test_partial_failure_one_target_missing_namespace,
    test_second_release_shows_a_canary_in_both_targets,
    test_unexpected_kube_context_name_fails_clearly,
    test_webhook_stage_failure_deploys_nothing,
)

from mockyard.cluster import Environment
from mockyard.cluster.components.istio import plan
from mockyard.testing import Yard

pytestmark = [pytest.mark.live, pytest.mark.timeout(3600)]


@pytest.fixture(scope="module")
def stack() -> Iterator[ref.Stack]:
    yield from ref.start_stack(ref.REFERENCE / "mockyard-legacy.yaml",
                               os.environ.get("MOCKYARD_M10_ENV", "m10-ref"))


# -- shared legacy checks --
def server_versions(env: Environment) -> dict[str, str]:
    return {k: h.kubectl.run("version", "-o", "json").json()["serverVersion"]["gitVersion"]
            for k, h in env.clusters.items()}


def rollouts_versions(env: Environment) -> dict[str, str]:
    out = {}
    for k, h in env.clusters.items():
        if "argo-rollouts" in h.components:
            d = h.kubectl.get_json("deployment", "argo-rollouts", namespace="argo-rollouts")
            out[k] = d["spec"]["template"]["spec"]["containers"][0]["image"]
    return out


def emulator_kubectl(stack: ref.Stack, *args: str, input: str | None = None) -> Any:
    """Run the Spinnaker emulator's own kubectl (v1.31 in the emulator image) in its
    container, with its accounts kubeconfig. Returns the CommandResult."""
    hub = stack.env.hub.kubectl
    return hub.run("exec", *(["-i"] if input is not None else []), "-n", "mockyard-system",
                   "deploy/emulators", "-c", "spinnaker", "--", "kubectl", "--kubeconfig",
                   "/mockyard/spinnaker-kube/config", *args, input=input, timeout=120)


def kubectl_skew_probe(stack: ref.Stack, account: str, namespace: str) -> dict[str, Any]:
    """What the release uses, done by the emulator's kubectl against `account`'s cluster:
    apply (client-side, -o json) of the kinds the scenario deploys, read back, delete.
    Returns the client/server versions and any warnings kubectl printed."""
    ctx = ["--context", account]
    ver = emulator_kubectl(stack, *ctx, "version", "-o", "json")
    version = json.loads(ver.stdout)
    objs = {"apiVersion": "v1", "kind": "List", "items": [
        {"apiVersion": "v1", "kind": "ConfigMap",
         "metadata": {"name": "skew-probe", "namespace": namespace}, "data": {"a": "1"}},
        {"apiVersion": "networking.istio.io/v1beta1", "kind": "VirtualService",
         "metadata": {"name": "skew-probe", "namespace": namespace},
         "spec": {"hosts": ["skew.corp.test"],
                  "http": [{"route": [{"destination": {"host": "skew"}, "weight": 100}]}]}},
    ]}
    applied = emulator_kubectl(stack, *ctx, "apply", "-f", "-", "-o", "json",
                               input=json.dumps(objs))
    live = json.loads(applied.stdout)
    items = live.get("items") or [live]
    got = emulator_kubectl(stack, *ctx, "get", "virtualservice.networking.istio.io",
                           "skew-probe", "-n", namespace, "-o", "json")
    read_back = json.loads(got.stdout)["metadata"]["uid"]
    deleted = emulator_kubectl(stack, *ctx, "delete", "configmap/skew-probe",
                               "virtualservice.networking.istio.io/skew-probe", "-n", namespace,
                               "--ignore-not-found", "--wait=false")
    return {"client": version["clientVersion"]["gitVersion"],
            "server": version["serverVersion"]["gitVersion"],
            "applied": sorted(i["kind"] for i in items), "read_back_uid": bool(read_back),
            "deleted": deleted.stdout.strip().splitlines(),
            "warnings": sorted({line for r in (ver, applied, got, deleted)
                                for line in r.stderr.strip().splitlines() if line})}


def egress_report(env: Environment) -> dict[str, list[Any]]:
    return {k: env.cluster(k).egress_attempts() for k in env.clusters}


# -- legacy-specific tests (run after the imported ones) --
def test_legacy_versions_and_istio_lane(stack: ref.Stack) -> None:
    env = stack.env
    versions = server_versions(env)
    assert all(v.startswith("v1.21.") for v in versions.values()), versions
    assert set(rollouts_versions(env).values()) == {"quay.io/argoproj/argo-rollouts:v1.4.1"}
    lanes = {k: plan(h.profile, env.node_platform()).describe()
             for k, h in env.clusters.items() if "istio" in h.components}
    stack.numbers.put("legacy_lanes", {"versions": versions, "istio": lanes})


def test_emulator_kubectl_against_kubernetes_1_21(stack: ref.Stack) -> None:
    found = {t.account: kubectl_skew_probe(stack, t.account, t.namespace) for t in ref.THREE}
    for f in found.values():
        assert f["server"].startswith("v1.21.") and f["client"].startswith("v1.31."), f
        assert f["applied"] == ["ConfigMap", "VirtualService"] and f["read_back_uid"], f
        assert len(f["deleted"]) == 2, f
    stack.numbers.put("kubectl_skew", found)


def test_legacy_no_egress_and_teardown(stack: ref.Stack) -> None:
    attempts = egress_report(stack.env)
    stack.numbers.put("egress", {k: [str(a) for a in v] for k, v in attempts.items()})
    assert attempts == {k: [] for k in stack.env.clusters}, attempts
    ref.test_no_undeclared_image_and_teardown(stack)


# -- generic scenario helpers (targets as a parameter) --
def watch_canary(y: Yard, t: ref.Target, timeout: float = 240) -> dict[str, Any]:
    """Poll the probe every 0.3 s until a canary with weight > 0 was seen and the Rollout is
    Healthy at 100/0 again."""
    probe = y.cluster(t.cluster).rollout(ref.ROLLOUT, namespace=t.namespace)
    canary_seen: dict[str, Any] | None = None
    deadline = time.monotonic() + timeout
    s = None
    while time.monotonic() < deadline:
        try:
            s = probe.state()
        except Exception:  # noqa: BLE001 - mid-update reads
            time.sleep(0.3)
            continue
        w = s.weights.get(f"{ref.ROLLOUT}/primary", {})
        if canary_seen is None and s.canary is not None and w.get("canary", 0) > 0:
            canary_seen = {"weights": w, "canary_rs": s.canary.name, "phase": s.phase}
        if (canary_seen and s.phase == "Healthy" and s.canary is None
                and w == {"stable": 100, "canary": 0}):
            return {"canary": canary_seen, "final_stable": s.stable_hash}
        time.sleep(0.3)
    raise AssertionError(f"{t.cluster}/{t.namespace}: canary seen {canary_seen}, last {s}")


def second_release(stack: ref.Stack, targets: Sequence[ref.Target], name: str
                   ) -> dict[str, Any]:
    """A pod-template change: a canary (50/50) in every target, then Healthy at 100/0."""
    y = Yard(stack.session, name)
    y.begin()
    ref.first_release(y, stack, targets, "base")
    results: dict[str, Any] = {}
    threads = [threading.Thread(
        target=lambda t=t: results.__setitem__(t.account, watch_canary(y, t)))
        for t in targets]
    for th in threads:
        th.start()
    m = ref.merge_pr(y, {"manifests/rollout.yaml": ref.manifest("2")}, branch="rev-2",
                     title="Roll out revision 2")
    for th in threads:
        th.join(300)
    assert set(results) == {t.account for t in targets}, results
    release = ref.wait_release(y, m.sha)
    timing = ref.assert_release_chain(y, stack.env, m, release, targets, revision="2")
    for t in targets:
        r = results[t.account]
        assert r["canary"]["weights"] == {"stable": 50, "canary": 50}, r
        assert r["final_stable"] == timing["stable_hashes"][t.account]["stable_hash"]
        assert release["clusters"][t.notify_as]["steps_completed"], release["clusters"]
    return {**timing, "canary": results}


def partial_failure(stack: ref.Stack, ok: ref.Target, failing: ref.Target, name: str
                    ) -> dict[str, Any]:
    """`failing`'s namespace is deleted: its deploy stage fails exactly like the recording
    (failures/deploy-namespace-missing); `ok` gets all four objects."""
    y = Yard(stack.session, name)
    y.begin()
    c = y.cluster(failing.cluster)
    ns = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": failing.namespace}}
    c.delete(ns, wait=True)
    stage_of = {"target-a": "deployA", "target-b": "deployB"}
    try:
        m = ref.merge_pr(y, {"README.md": "partial\n"}, branch="partial", title="Partial")
        release = ref.wait_release(y, m.sha, timeout=180)
        assert release["state"] == "failed", release
        ex = y.spinnaker.wait_for_execution(ref.APPLICATION, pipeline=ref.PIPELINE,
                                            timeout=120, expected_status="TERMINAL")
        ex.wait(timeout=30)
        stages = {s["refId"]: s for s in ex.stages()}
        bad, good = stages[stage_of[failing.account]], stages[stage_of[ok.account]]
        assert stages["webhook"]["status"] == "SUCCEEDED"
        assert bad["status"] == "TERMINAL" and good["status"] in ("SUCCEEDED", "CANCELED")
        exc = bad["context"]["kato.tasks"][0]["exception"]
        assert exc == ref.recorded_namespace_missing("golden-ref-b", failing.namespace), exc
        ledger = y.wait_until(
            y.spinnaker.applied, lambda rs: len([r for r in rs if r["account"] == ok.account])
            == 4, timeout=60, description="the healthy account's operation to finish")
        assert [r for r in ledger if r["account"] == failing.account] == []
        state = y.cluster(ok.cluster).wait_rollout(ref.ROLLOUT, namespace=ok.namespace,
                                                    timeout=180)
        assert state.weights == {f"{ref.ROLLOUT}/primary": {"stable": 100, "canary": 0}}
        assert c.get("namespace", failing.namespace) is None
        return {"stages": {k: v["status"] for k, v in stages.items()},
                "error": exc["message"], "reason": release["reason"]}
    finally:
        c.apply(ns)
        c.kubectl("wait", "--for=jsonpath={.status.phase}=Active",
                  f"namespace/{failing.namespace}", "--timeout=60s")
