"""M10: mixed Kubernetes/Istio/Rollouts versions in one environment.

1. `m10-mixed` (`examples/reference/mockyard-mixed.yaml`): a modern hub (Kubernetes 1.31)
   with the emulators and the stand-in, a modern target (`target-a`: 1.31, Rollouts 1.8.3,
   Istio 1.25.5) and a legacy target (`target-b`: 1.21, Rollouts 1.4.1, Istio 1.10.6). The
   reference scenario's tests run unchanged (imported), so every release goes to both
   versions at once; added here: the per-cluster versions, cross-cluster wiring in both
   directions, the emulator's kubectl against both API servers, the egress report.
2. `m10-mixed-lh` (`mockyard-mixed-legacy-hub.yaml`): a legacy hub (1.21) with two modern
   targets: bring-up, wiring, one first release and one canary release. Created only after
   the first environment is gone (one environment at a time).
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator

import pytest
import test_live_legacy_reference as legacy
import test_live_reference as ref
from live_support import leftovers, undeclared_by_cluster
from test_live_reference import (  # noqa: F401 - collected here, against the mixed stack
    test_environment_healthy_with_spinnaker_accounts,
    test_first_release_three_times_with_reset,
    test_partial_failure_one_target_missing_namespace,
    test_second_release_shows_a_canary_in_both_targets,
    test_webhook_stage_failure_deploys_nothing,
)

from mockyard.cluster.components.istio import plan
from mockyard.testing import Yard

pytestmark = [pytest.mark.live, pytest.mark.timeout(4800)]


@pytest.fixture(scope="module")
def stack() -> Iterator[ref.Stack]:
    yield from ref.start_stack(ref.REFERENCE / "mockyard-mixed.yaml",
                               os.environ.get("MOCKYARD_M10_MIXED_ENV", "m10-mixed"))


def wiring_both_ways(stack: ref.Stack) -> dict[str, str]:
    """hub -> targets: the emulator's Spinnaker accounts and the stand-in's contexts reach
    both API servers; targets -> hub: the expose alias (CoreDNS rewrite in each target, the
    legacy one with the regex syntax) resolves and connects."""
    st = stack.env.status()
    assert st.healthy, st.problems()
    wiring = {c.name: f"{c.level}: {c.detail}" for c in st.wiring}
    for account in ("target-a", "target-b"):
        assert wiring[f"spinnaker account {account}"].startswith("ok"), wiring
    health = stack.session.app.json("GET", "/healthz")  # type: ignore[union-attr]
    assert health["kube_contexts"] == {"target-a": "ok", "target-b": "ok"}, health
    probes = {f"{c.key}: {ch.name}": ch.level for c in st.clusters for ch in c.checks}
    assert all(level != "fail" for level in probes.values()), probes
    return wiring


def test_mixed_versions_and_wiring(stack: ref.Stack) -> None:
    env = stack.env
    versions = legacy.server_versions(env)
    assert versions["hub"].startswith("v1.31.") and versions["target-a"].startswith("v1.31.")
    assert versions["target-b"].startswith("v1.21."), versions
    assert legacy.rollouts_versions(env) == {
        "target-a": "quay.io/argoproj/argo-rollouts:v1.8.3",
        "target-b": "quay.io/argoproj/argo-rollouts:v1.4.1"}
    lanes = {k: plan(env.cluster(k).profile, env.node_platform()).describe()
             for k in ("target-a", "target-b")}
    assert "1.25.5" in lanes["target-a"] and "1.10.6" in lanes["target-b"]
    wiring = wiring_both_ways(stack)
    stack.numbers.put("mixed", {"versions": versions, "istio": lanes,
                                "wiring": {k: v for k, v in wiring.items()
                                           if k.startswith(("spinnaker account", "expose"))}})


def test_emulator_kubectl_against_both_versions(stack: ref.Stack) -> None:
    found = {t.account: legacy.kubectl_skew_probe(stack, t.account, t.namespace)
             for t in ref.THREE}
    assert found["target-a"]["server"].startswith("v1.31.")
    assert found["target-b"]["server"].startswith("v1.21.")
    assert all(f["applied"] == ["ConfigMap", "VirtualService"] for f in found.values()), found
    stack.numbers.put("kubectl_skew", found)


def test_mixed_no_egress_and_teardown(stack: ref.Stack) -> None:
    attempts = legacy.egress_report(stack.env)
    stack.numbers.put("egress", {k: [str(a) for a in v] for k, v in attempts.items()})
    assert attempts == {k: [] for k in stack.env.clusters}, attempts
    ref.test_no_undeclared_image_and_teardown(stack)


def test_legacy_hub_with_modern_targets(stack: ref.Stack) -> None:
    """Runs after the first environment was deleted (the test above)."""
    if ref.KEEP:
        pytest.skip("MOCKYARD_M8_KEEP keeps the first environment")
    gen = ref.start_stack(ref.REFERENCE / "mockyard-mixed-legacy-hub.yaml",
                          os.environ.get("MOCKYARD_M10_MIXED_LH_ENV", "m10-mixed-lh"))
    lh = next(gen)
    try:
        versions = legacy.server_versions(lh.env)
        assert versions["hub"].startswith("v1.21.") and versions["target-a"].startswith(
            "v1.31.") and versions["target-b"].startswith("v1.31."), versions
        wiring_both_ways(lh)
        y = Yard(lh.session, "mixed-legacy-hub::first-release")
        y.begin()
        _, _, timing = ref.first_release(y, lh, ref.THREE, "lh")
        second = legacy.second_release(lh, ref.THREE, "mixed-legacy-hub::second-release")
        attempts = legacy.egress_report(lh.env)
        assert attempts == {k: [] for k in lh.env.clusters}, attempts
        assert undeclared_by_cluster(lh.env) == {k: [] for k in lh.env.clusters}
        lh.numbers.put("legacy_hub", {"versions": versions, "first_release": timing,
                                      "second_release": second})
    finally:
        t0 = time.monotonic()
        try:
            next(gen)
        except StopIteration:
            pass
        lh.numbers.put("down_seconds", round(time.monotonic() - t0, 1))
    containers, network = leftovers(f"my-{lh.env.name}-", f"mockyard-{lh.env.name}")
    assert containers == [] and not network
