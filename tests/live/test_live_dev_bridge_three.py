"""`mockyard dev` on the three-cluster reference topology (environment `dev-ref`): the owner's
case. The stand-in runs on this machine; the Argo Rollouts notifications come from the TARGET
clusters (target node -> hub node port 30090 -> Service -> bridge pod -> this machine), and the
laptop process reads the targets' API servers with the kubeconfig Secret's contexts unchanged
(`target-a`, `target-b`, servers named by the target nodes' DNS names).

Set MOCKYARD_M8_KEEP=1 to attach to (and keep) a running environment; MOCKYARD_DEV_REF_ENV
names it. Numbers: `.mockyard/m8-numbers/<env>.json`.
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import test_live_reference as ref
from dev_support import (
    STANDIN,
    LaptopApp,
    app_pods,
    bridge_log,
    mockyard,
    outbound_routes,
    port_free,
)
from live_support import REPO, leftovers, undeclared_by_cluster
from test_live_dev_bridge import assert_restored_in, delivery_ms, local_release, wait_app

from mockyard.testing import Yard

pytestmark = [pytest.mark.live, pytest.mark.timeout(3600)]

ENV = os.environ.get("MOCKYARD_DEV_REF_ENV", "dev-ref")
CLUSTER = "hub"


@pytest.fixture(scope="module")
def stack() -> Iterator[ref.Stack]:
    assert port_free(8080), "port 8080 on this machine is taken: the stand-in listens there"
    yield from ref.start_stack(ref.REFERENCE / "mockyard.yaml", ENV)


def new_yard(stack: ref.Stack, name: str) -> Yard:
    wait_app(stack)
    y = Yard(stack.session, f"tests/live/test_live_dev_bridge_three.py::{name}")
    y.begin()
    return y


def test_targets_reach_the_laptop_and_the_laptop_reads_the_targets(stack: ref.Stack) -> None:
    numbers: dict[str, Any] = {}
    env = stack.env
    # the laptop process reads both targets' API servers with the Secret's kubeconfig
    check = LaptopApp(env, [sys.executable, str(REPO / "tests/live/kube_check.py"),
                            "STANDIN_KUBE__KUBECONFIG", "release-app"], tag="kube").start()
    numbers["kube_check_restore_s"] = check.wait_exit()
    line = next(ln for ln in check.text().splitlines() if ln.startswith("KUBE-RESULT "))
    got = json.loads(line.removeprefix("KUBE-RESULT "))
    assert set(got["contexts"]) == {"target-a", "target-b"}, got
    for name, c in got["contexts"].items():
        assert c["server"] == f"https://my-{env.name}-{name}-control-plane:6443", c
        assert c["version"].startswith("v1."), c
    assert got["kubeconfig"].endswith("/files/etc/standin/kube/config")
    numbers["kube_check"] = got
    assert_restored_in(env, CLUSTER, check)

    app = LaptopApp(env, STANDIN, tag="three").start()
    try:
        app.wait_listening()
        numbers["takeover_s"] = app.takeover_s
        assert app_pods(env, CLUSTER) == []
        health = wait_app(stack)
        assert health["kube_contexts"] == {"target-a": "ok", "target-b": "ok"}, health
        y = new_yard(stack, "three-on-laptop")
        assert httpx.get("http://127.0.0.1:8080/releases", timeout=10).json()["releases"] == []
        t0 = time.monotonic()
        m, _release, timing = ref.first_release(y, stack, ref.THREE, "three-laptop")
        numbers["laptop"] = {**timing, "pull_request_delivery_ms": delivery_ms(y),
                             "release_wall_s": round(time.monotonic() - t0, 1)}
        # in the LAPTOP process: the notifications of both targets, and the reads of both
        mine = local_release(m.sha)
        assert mine["state"] == "rolled_out"
        for t in ref.THREE:
            cs = mine["clusters"][t.notify_as]
            assert cs["notified_completed"] and cs["status"] == "healthy", cs
            assert {n["namespace"] for n in cs["notifications"]} == {"release-app"}
        routes = outbound_routes(app.text())
        for target in ("target-a", "target-b"):
            name = f"my-{env.name}-{target}-control-plane"
            assert routes.get(name, "").startswith("198.18."), (name, routes)
        events = [e["data"] for e in bridge_log(env, CLUSTER) if e["kind"] == "stream"]
        numbers["bridge_streams"] = {
            "inbound": len([e for e in events if e["direction"] == "inbound"]),
            "outbound_dests": sorted({e["dest"] for e in events
                                      if e["direction"] == "outbound"})}
        cli = mockyard(env, "status")
        assert cli.returncode == 0 and "is served from this laptop" in cli.stdout
    finally:
        numbers["restore_s"] = app.stop()
    assert_restored_in(env, CLUSTER, app)
    y = new_yard(stack, "three-in-cluster-after")
    _m, _r, timing = ref.first_release(y, stack, ref.THREE, "three-after")
    numbers["in_cluster_after"] = timing
    stack.numbers.put("dev_three", numbers)


def test_teardown(stack: ref.Stack) -> None:
    env = stack.env
    assert env.dev_takeovers() == []
    assert undeclared_by_cluster(env) == {k: [] for k in env.clusters}
    if ref.KEEP:
        return
    stack.backend.stop()
    containers, network = leftovers(f"my-{env.name}-", f"mockyard-{env.name}")
    assert containers == [] and not network
