"""Three modern clusters (hub + two targets with Argo Rollouts and Istio), environment `m1b`.

Covers the M1a wiring checks and the M1b scenario: declared images only (no undeclared image
request at the registry proxy), an Istio canary in both targets, and notifications from both
targets to a hub sink configured through `target_setup`.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator

import pytest
from live_support import (
    EXAMPLES,
    PY_IMAGE,
    RELEASE_API_BODY,
    REPO,
    canary_scenario,
    deploy_release_api,
    deploy_sink,
    http_get_in_fresh_pod,
    kubectl_with_secret,
    leftovers,
    parallel,
    resolve_in_fresh_pod,
    run_pod,
    undeclared_by_cluster,
    vm_memory_mib,
    wait_for_notifications,
)

from mockyard.cluster import Environment, UpResult

pytestmark = [pytest.mark.live, pytest.mark.timeout(1800)]

TIMINGS: dict[str, float] = {}


@pytest.fixture(scope="module")
def env() -> Iterator[Environment]:
    e = Environment.load(EXAMPLES / "three-cluster.yaml", workspace=REPO, name="m1b")
    e.down(purge=True)  # leftovers of an aborted run
    try:
        yield e
    finally:
        e.down(purge=True)


@pytest.fixture(scope="module")
def up(env: Environment) -> UpResult:
    before = vm_memory_mib()
    result = env.up()
    TIMINGS["up"] = result.seconds
    print(f"\nup: {result.seconds:.1f}s; VM memory before {before}, after {vm_memory_mib()}")
    return result


def test_up_creates_and_verifies_wiring(env: Environment, up: UpResult) -> None:
    assert up.created
    assert up.wiring.kubeconfig_secrets == ["app/target-kubeconfig"]
    # The workloads are deployed later; `wire` then creates the aliases.
    assert [e.state for e in up.wiring.exposes] == ["pending", "pending"]
    # The hub's Corefile changes too: the egress report's query log (default `egress: report`).
    assert sorted(up.wiring.dns_changed) == ["hub", "target-a", "target-b"]
    assert up.wiring.target_setup == {"target-a": 1, "target-b": 1}
    # The notification ConfigMap was in place before the controller first started: no restart.
    assert up.wiring.rollouts_restarted == []
    for key in ("target-a", "target-b"):
        assert env.cluster(key).components == ("istio", "argo-rollouts")
    for key, checks in up.wiring.checks.items():
        assert checks and all(c.ok for c in checks), (key, checks)


def test_hostnames_resolve_in_every_target_right_after_up(env: Environment, up: UpResult) -> None:
    targets = [h for h in env.clusters.values() if not h.is_hub]
    names = ["release-api.corp.test", "rollouts-sink.corp.test", env.hub.node_name]
    results = parallel(lambda h: resolve_in_fresh_pod(h.kubectl, names), targets)
    for h, res in zip(targets, results, strict=True):
        for n in names[:2]:
            assert res[n] and res[n] == res[env.hub.node_name], (h.key, n, res)


def test_hub_pod_reaches_both_targets_with_generated_kubeconfig(
    env: Environment, up: UpResult
) -> None:
    env.cluster("target-a").kubectl.apply(
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "only-in-target-a"}}
    )
    out_a, out_b = parallel(
        lambda ctx: kubectl_with_secret(env, ctx, "get", "ns", "-o", "name"),
        ["target-a", "target-b"],
    )
    assert "namespace/kube-system" in out_a and "namespace/kube-system" in out_b
    assert "namespace/only-in-target-a" in out_a
    assert "namespace/only-in-target-a" not in out_b


def test_targets_reach_exposed_hub_service_by_hostname(env: Environment, up: UpResult) -> None:
    deploy_release_api(env.hub.kubectl)
    deploy_sink(env.hub.kubectl)
    report = env.wire()
    assert [e.state for e in report.exposes] == ["ready", "ready"]
    assert report.rollouts_restarted == []  # notification ConfigMap unchanged
    targets = [h for h in env.clusters.values() if not h.is_hub]
    bodies = parallel(
        lambda h: http_get_in_fresh_pod(h.kubectl, "http://release-api.corp.test:30080/"), targets
    )
    for body in bodies:
        assert RELEASE_API_BODY in body


def test_istio_canary_in_both_targets(env: Environment, up: UpResult) -> None:
    targets = [env.cluster("target-a"), env.cluster("target-b")]
    for h, (paused, final) in zip(
        targets, parallel(lambda h: canary_scenario(h, istio=True), targets), strict=True
    ):
        assert paused.weights == {"demo/primary": {"stable": 50, "canary": 50}}, h.key
        assert paused.stable and paused.canary and paused.stable.hash != paused.canary.hash
        assert paused.canary.ready == 1 and paused.stable.ready == 2
        assert final.phase == "Healthy" and not final.paused
        assert final.weights == {"demo/primary": {"stable": 100, "canary": 0}}, h.key
        assert final.stable and final.stable.hash == paused.canary.hash


def test_hub_sink_gets_notifications_from_both_targets(env: Environment, up: UpResult) -> None:
    got = wait_for_notifications(env, ["target-a", "target-b"], ["step-completed", "completed"])
    assert {c for c, _, _ in got} == {"target-a", "target-b"}


def test_shared_mount(env: Environment, up: UpResult) -> None:
    token = uuid.uuid4().hex
    (env.layout.share_config / "from-host.txt").write_text(f"host {token}\n")
    code = (
        "import pathlib\n"
        f"pathlib.Path('/state/from-pod.txt').write_text('pod {token}')\n"
        "print(pathlib.Path('/config/from-host.txt').read_text().strip())\n"
        "print(pathlib.Path('/mocks/README.txt').exists())\n"
        "for p in ('/config/x', '/mocks/x'):\n"
        "    try:\n"
        "        pathlib.Path(p).write_text('x'); print('writable', p)\n"
        "    except OSError as e:\n"
        "        print('readonly', p, e.errno)\n"
    )
    vol = [
        {"name": "share", "hostPath": {"path": "/mockyard/share", "type": "Directory"}},
        {"name": "mocks", "hostPath": {"path": "/mockyard/mocks", "type": "Directory"}},
    ]
    mounts = [
        {"name": "share", "mountPath": "/config", "subPath": "config", "readOnly": True},
        {"name": "share", "mountPath": "/state", "subPath": "state"},
        {"name": "mocks", "mountPath": "/mocks", "readOnly": True},
    ]
    out = run_pod(
        env.hub.kubectl,
        "default",
        {"image": PY_IMAGE, "command": ["python3", "-c", code], "volumeMounts": mounts},
        volumes=vol,
        prefix="mount",
    )
    lines = out.strip().splitlines()
    assert lines[0] == f"host {token}"
    assert lines[1] == "True"
    assert lines[2].startswith("readonly /config/x") and lines[3].startswith("readonly /mocks/x")
    deadline = time.monotonic() + 5
    path = env.layout.share_state / "from-pod.txt"
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert path.read_text() == f"pod {token}"


def test_status_is_healthy(env: Environment, up: UpResult) -> None:
    st = env.status()
    assert st.healthy, st.problems()
    data = st.to_dict()
    assert data["healthy"] and [c["key"] for c in data["clusters"]] == list(env.clusters)
    assert all(w["level"] == "ok" for w in data["wiring"])
    hub = next(c for c in st.clusters if c.key == "hub")
    assert {c.name for c in hub.checks} == {
        "tcp:my-m1b-target-a-control-plane:6443",
        "tcp:my-m1b-target-b-control-plane:6443",
        "registry",
        "images",
        "egress",
    }
    record = env.record()
    assert record and record.topology_hash == env.topology_hash
    assert record.clusters["target-b"].service_subnet == "10.121.0.0/16"


def test_up_again_rewires_without_recreating(env: Environment, up: UpResult) -> None:
    again = env.up()
    assert not again.created
    assert [e.state for e in again.wiring.exposes] == ["ready", "ready"]
    assert again.wiring.dns_changed == [] and again.wiring.rollouts_restarted == []
    assert again.seconds < 90


def test_no_undeclared_image(env: Environment, up: UpResult) -> None:
    print(f"\nVM memory with all workloads: {vm_memory_mib()}")
    assert undeclared_by_cluster(env) == {"hub": [], "target-a": [], "target-b": []}


def test_down_leaves_nothing(env: Environment, up: UpResult) -> None:
    result = env.down(purge=True)
    TIMINGS["down"] = result.seconds
    print(f"\ndown: {result.seconds:.1f}s; VM memory after {vm_memory_mib()}")
    assert result.deleted == ["my-m1b-hub", "my-m1b-target-a", "my-m1b-target-b"]
    assert result.network_removed
    containers, network = leftovers("my-m1b-", "mockyard-m1b")
    assert containers == [] and not network
    assert not env.layout.root.exists()
