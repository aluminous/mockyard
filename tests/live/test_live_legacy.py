"""Legacy smoke: three clusters on Kubernetes 1.21 and Argo Rollouts 1.4.1, env `m1b-legacy`."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from live_support import (
    EXAMPLES,
    REPO,
    canary_scenario,
    deploy_sink,
    kubectl_with_secret,
    leftovers,
    parallel,
    resolve_in_fresh_pod,
    undeclared_by_cluster,
    vm_memory_mib,
    wait_for_notifications,
)

from mockyard.cluster import Environment

pytestmark = [pytest.mark.live, pytest.mark.timeout(1500)]


@pytest.fixture(scope="module")
def env() -> Iterator[Environment]:
    e = Environment.load(EXAMPLES / "legacy-three-cluster.yaml", workspace=REPO, name="m1b-legacy")
    e.down(purge=True)
    try:
        before = vm_memory_mib()
        result = e.up()
        print(
            f"\nlegacy up: {result.seconds:.1f}s; VM memory before {before}, "
            f"after {vm_memory_mib()}"
        )
        assert result.created
        yield e
    finally:
        e.down(purge=True)


def test_legacy_end_to_end(env: Environment) -> None:
    targets = [env.cluster("target-a"), env.cluster("target-b")]
    assert all(h.profile.name == "legacy" and h.components == ("argo-rollouts",) for h in targets)
    version = env.hub.kubectl.run("version", "-o", "json").json()["serverVersion"]["gitVersion"]
    assert version.startswith("v1.21.")

    names = ["rollouts-sink.corp.test", env.hub.node_name]
    for res in parallel(lambda h: resolve_in_fresh_pod(h.kubectl, names), targets):
        assert res[names[0]] and res[names[0]] == res[names[1]], res

    for ctx in ("target-a", "target-b"):
        assert "namespace/kube-system" in kubectl_with_secret(env, ctx, "get", "ns", "-o", "name")

    deploy_sink(env.hub.kubectl)
    assert [e.state for e in env.wire().exposes] == ["pending", "ready"]
    for paused, final in parallel(lambda h: canary_scenario(h, istio=False), targets):
        assert paused.stable and paused.canary and paused.weights == {}
        assert final.phase == "Healthy" and final.canary is None
    wait_for_notifications(env, ["target-a", "target-b"], ["step-completed", "completed"])

    print(f"\nlegacy VM memory with workloads: {vm_memory_mib()}")
    assert undeclared_by_cluster(env) == {"hub": [], "target-a": [], "target-b": []}
    st = env.status()
    assert st.healthy, st.problems()

    result = env.down(purge=True)
    assert result.deleted == [
        "my-m1b-legacy-hub",
        "my-m1b-legacy-target-a",
        "my-m1b-legacy-target-b",
    ]
    containers, network = leftovers("my-m1b-legacy-", "mockyard-m1b-legacy")
    assert containers == [] and not network
