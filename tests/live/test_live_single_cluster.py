"""Single-cluster mode: one cluster is hub and target; same code paths. Environment `m1b-solo`."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from live_support import (
    EXAMPLES,
    RELEASE_API_BODY,
    REPO,
    deploy_release_api,
    http_get_in_fresh_pod,
    kubectl_with_secret,
    leftovers,
    pvc_write_read,
    resolve_in_fresh_pod,
    undeclared_by_cluster,
)

from mockyard.cluster import Environment

pytestmark = [pytest.mark.live, pytest.mark.timeout(900)]


@pytest.fixture(scope="module")
def env() -> Iterator[Environment]:
    e = Environment.load(EXAMPLES / "single-cluster.yaml", workspace=REPO, name="m1b-solo")
    e.down(purge=True)
    try:
        result = e.up()
        print(f"\nsingle-cluster up: {result.seconds:.1f}s")
        assert result.created
        yield e
    finally:
        e.down(purge=True)


def test_single_cluster_end_to_end(env: Environment) -> None:
    hub = env.hub
    assert hub.is_hub and hub.is_target and hub.name == "my-m1b-solo-main"
    assert hub.components == ("istio", "argo-rollouts")

    assert pvc_write_read(hub.kubectl) == "written"  # the node image's storage helper runs
    res = resolve_in_fresh_pod(hub.kubectl, ["release-api.corp.test"])
    assert res["release-api.corp.test"]

    for ctx in ("target-a", "target-b"):
        assert "namespace/kube-system" in kubectl_with_secret(env, ctx, "get", "ns", "-o", "name")

    deploy_release_api(hub.kubectl)
    assert [e.state for e in env.wire().exposes] == ["ready", "pending"]
    assert RELEASE_API_BODY in http_get_in_fresh_pod(
        hub.kubectl, "http://release-api.corp.test:30080/"
    )

    st = env.status()
    assert st.healthy, st.problems()
    assert undeclared_by_cluster(env) == {k: [] for k in env.clusters}

    result = env.down(purge=True)
    assert result.deleted == ["my-m1b-solo-main"] and result.network_removed
    containers, network = leftovers("my-m1b-solo-", "mockyard-m1b-solo")
    assert containers == [] and not network
