"""M10: the reference scenario on the legacy profile in single-cluster mode, env `m10-solo`.

`examples/reference/mockyard-legacy-single.yaml`: one Kubernetes 1.21.14 cluster with Argo
Rollouts 1.4.1 and Istio 1.10.6 is hub and target; both accounts deploy into their own
namespace (`release-app-a`, `release-app-b`). The modern single-cluster module's tests run
unchanged (imported); the second release (canary), the partial failure and the emulator's
kubectl against 1.21 use the generic helpers of test_live_legacy_reference.py.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
import test_live_legacy_reference as legacy
import test_live_reference as ref
import test_live_reference_single as solo
from test_live_reference_single import (  # noqa: F401 - collected here, legacy stack
    test_first_release_single_cluster_three_times,
    test_kubectl_deployer_versioning_override_failure_and_reset,
    test_single_cluster_healthy,
)

pytestmark = [pytest.mark.live, pytest.mark.timeout(3600)]


@pytest.fixture(scope="module")
def stack() -> Iterator[ref.Stack]:
    yield from ref.start_stack(ref.REFERENCE / "mockyard-legacy-single.yaml",
                               os.environ.get("MOCKYARD_M10_SOLO_ENV", "m10-solo"))


def test_legacy_single_versions(stack: ref.Stack) -> None:
    versions = legacy.server_versions(stack.env)
    assert versions["main"].startswith("v1.21."), versions
    assert legacy.rollouts_versions(stack.env) == {
        "main": "quay.io/argoproj/argo-rollouts:v1.4.1"}


def test_second_release_canary_in_both_namespaces(stack: ref.Stack) -> None:
    result = legacy.second_release(stack, solo.SOLO, "legacy-solo::second-release")
    stack.numbers.put("second_release", result)


def test_partial_failure_one_namespace_missing(stack: ref.Stack) -> None:
    ok, failing = solo.SOLO
    result = legacy.partial_failure(stack, ok, failing, "legacy-solo::partial-failure")
    stack.numbers.put("partial_failure", result)


def test_emulator_kubectl_against_kubernetes_1_21(stack: ref.Stack) -> None:
    found = legacy.kubectl_skew_probe(stack, "target-a", "release-app-a")
    assert found["server"].startswith("v1.21.") and found["applied"] == ["ConfigMap",
                                                                         "VirtualService"]
    stack.numbers.put("kubectl_skew", found)


def test_legacy_single_no_egress_and_teardown(stack: ref.Stack) -> None:
    attempts = legacy.egress_report(stack.env)
    stack.numbers.put("egress", {k: [str(a) for a in v] for k, v in attempts.items()})
    assert attempts == {"main": []}, attempts
    solo.test_no_undeclared_image_and_teardown(stack)
