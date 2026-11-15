"""`mockyard dev` on the single-cluster reference topology (environment `dev-solo`).

The stand-in release API (Deployment `app/release-api`) runs on this machine under
`mockyard dev release-api -n app -- python -m mockyard.standin -v`, the same command and
environment as its pod (docs/dev-bridge.md). The reference release flow runs end to end with
the application on the laptop; then in the cluster again after the restore. Also: DNS queries
from the laptop, the transport through `kubectl port-forward` (half-close, idle, latency,
throughput), crash safety (SIGKILL, `--stop`, `wire`, the janitor, resuming a stale takeover)
and a breakpoint-like 60 s stall in the webhook-stage handler.

Set MOCKYARD_M8_KEEP=1 to attach to (and keep) a running environment while iterating;
MOCKYARD_DEV_SOLO_ENV names it. Numbers: `.mockyard/m8-numbers/<env>.json`.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import time
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import test_live_reference as ref
from dev_support import (
    MATRIX_PYTHON,
    STALL,
    STANDIN,
    LaptopApp,
    app_pods,
    bridge_log,
    inbound_latency,
    mockyard,
    outbound_routes,
    port_free,
)
from live_support import REPO, leftovers, undeclared_by_cluster

from mockyard.cluster import devtakeover as dt
from mockyard.testing import Yard

pytestmark = [pytest.mark.live, pytest.mark.timeout(3600)]

ENV = os.environ.get("MOCKYARD_DEV_SOLO_ENV", "dev-solo")
SOLO = (
    ref.Target("target-a", "main", "release-app-a", "release-app-a"),
    ref.Target("target-b", "main", "release-app-b", "release-app-b"),
)
CLUSTER = "main"
PROBE = REPO / "tests" / "live" / "transport_probe.py"


@pytest.fixture(scope="module")
def stack() -> Iterator[ref.Stack]:
    assert port_free(8080), "port 8080 on this machine is taken: the stand-in listens there"
    yield from ref.start_stack(ref.REFERENCE / "mockyard-single.yaml", ENV)


def new_yard(stack: ref.Stack, name: str) -> Yard:
    wait_app(stack)
    y = Yard(stack.session, f"tests/live/test_live_dev_bridge.py::{name}")
    y.begin()
    return y


def wait_app(stack: ref.Stack, timeout: float = 90) -> dict[str, Any]:
    """`yard.app` and control answer (their supervised port-forwards follow the pods: the
    bridge pod or the application's pod again; the emulator pod after a `wire` rolled it)."""
    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        try:
            if stack.session.control.get("/healthz").status_code == 200:
                break
        except httpx.HTTPError as e:
            last = f"control: {type(e).__name__}: {e}"
        time.sleep(0.5)
    while time.monotonic() < deadline:
        try:
            h = stack.session.app.json("GET", "/healthz")  # type: ignore[union-attr]
            if h.get("ok"):
                return dict(h)
            last = str(h)
        except Exception as e:  # noqa: BLE001 - retried
            last = f"{type(e).__name__}: {e}"
        time.sleep(0.5)
    raise AssertionError(f"yard.app did not answer: {last}")


def local_release(sha: str) -> dict[str, Any]:
    """The release as the LAPTOP process holds it (asked on 127.0.0.1:8080, not through the
    cluster)."""
    rels = httpx.get("http://127.0.0.1:8080/releases", timeout=10).json()["releases"]
    rid = next(r["id"] for r in rels if r["sha"] == sha)
    return dict(httpx.get(f"http://127.0.0.1:8080/releases/{rid}", timeout=10).json())


def delivery_ms(y: Yard) -> float:
    d = y.github.wait_for_delivery(event="pull_request", action="closed", app_id=ref.APP_ID)
    return round(float(d["duration"]) * 1000, 1)


def assert_restored(stack: ref.Stack, app: LaptopApp | None = None) -> None:
    assert_restored_in(stack.env, CLUSTER, app)


def assert_restored_in(env: Any, cluster: str, app: LaptopApp | None = None) -> None:
    h = env.cluster(cluster)
    d = h.kubectl.get_json("deployment", "release-api", namespace="app")
    assert dt.record_of(d) is None
    assert d["spec"]["replicas"] == 1 and d["status"].get("readyReplicas") == 1, d["status"]
    left = h.kubectl.run("get", "pods,secrets,configmaps", "-n", "app", "-l",
                         dt.BRIDGE_LABEL, "-o", "name").stdout.split()
    assert left == [], left
    if app is not None:
        assert not (app.session_dir / "files").exists()
        assert not (app.session_dir / "dev.json").exists()


# -- 1. the release flow with the application on the laptop -------------------------------------
def test_release_flow_with_the_application_on_the_laptop(stack: ref.Stack) -> None:
    numbers: dict[str, Any] = {}
    # baseline: in the cluster
    y = new_yard(stack, "in-cluster-before")
    m, _release, timing = ref.first_release(y, stack, SOLO, "before")
    numbers["in_cluster"] = {**timing, "pull_request_delivery_ms": delivery_ms(y)}
    numbers["in_cluster"]["inbound_healthz_ms"] = inbound_latency(
        stack.env, "http://release-api.app:8080/healthz")

    app = LaptopApp(stack.env, STANDIN, tag="flow").start()
    try:
        app.wait_listening()
        numbers["takeover_s"] = app.takeover_s
        numbers["takeover_wall_s"] = app.wall_takeover_s
        text = app.text()
        assert "paths rewritten to local copies: STANDIN_CONFIG, STANDIN_KUBE__KUBECONFIG" in text
        assert "rollouts-sink-nodeport:8080 (node port 30090) -> 127.0.0.1:8080" in text
        # the kubeconfig the laptop process reads is the Secret's, byte for byte
        h = stack.env.cluster(CLUSTER)
        secret = h.kubectl.get_json("secret", "target-kubeconfig", namespace="app")
        import base64

        local_kc = app.session_dir / "files/etc/standin/kube/config"
        assert local_kc.read_bytes() == base64.b64decode(secret["data"]["config"])
        assert local_kc.stat().st_mode & 0o777 == 0o600
        # no application pod: whatever answers the Service is the laptop process
        assert app_pods(stack.env, CLUSTER) == []
        st = stack.env.status()
        dev = [k for c in st.clusters for k in c.checks if k.name == "dev app/release-api"]
        assert dev and dev[0].level == "warn", dev
        assert dev[0].detail.startswith("app/release-api is served from this laptop by "
                                        "mockyard dev (pid ")
        cli = mockyard(stack.env, "status")
        assert cli.returncode == 0 and "is served from this laptop" in cli.stdout, cli.stdout
        health = wait_app(stack)
        assert health["kube_contexts"] == {"target-a": "ok", "target-b": "ok"}, health

        y = new_yard(stack, "on-laptop")  # yard.reset() reached the laptop process:
        assert httpx.get("http://127.0.0.1:8080/releases", timeout=10).json()["releases"] == []
        t0 = time.monotonic()
        m, release, timing = ref.first_release(y, stack, SOLO, "laptop")
        numbers["laptop"] = {**timing, "pull_request_delivery_ms": delivery_ms(y),
                             "release_wall_s": round(time.monotonic() - t0, 1)}
        numbers["laptop"]["inbound_healthz_ms"] = inbound_latency(
            stack.env, "http://release-api.app:8080/healthz")
        # every inbound call arrived in the LAPTOP process: its own memory says so
        mine = local_release(m.sha)
        assert mine["state"] == "rolled_out"
        assert mine["webhook_stage"]["called"] == 1  # Spinnaker's webhook stage
        kinds = [e["kind"] for e in mine["timeline"]]
        assert "github.webhook" in kinds and "spinnaker.echo" in kinds
        for t in SOLO:  # Argo Rollouts notifications (through the node port and the Service)
            cs = mine["clusters"][t.notify_as]
            assert cs["notified_completed"] and cs["notifications"], cs
        assert app_pods(stack.env, CLUSTER) == []
        # ... and in its log: the GHES webhook, and outbound calls by in-cluster names
        logs = app.json_lines()
        hooks = [e for e in logs if e.get("msg") == "webhook" and e.get("event") ==
                 "pull_request"]
        assert hooks, app.tail()
        urls = {e["url"].split("/")[2] for e in logs if e.get("msg") == "outbound"}
        assert {"gate", "ghes.acme.test"} <= urls, urls
        routes = outbound_routes(app.text())
        for name in ("gate", "ghes.acme.test", f"my-{stack.env.name}-main-control-plane"):
            assert routes.get(name, "").startswith("198.18."), (name, routes)
        for name in ("gate", "ghes.acme.test"):
            with pytest.raises(OSError):
                socket.getaddrinfo(name, 80)  # the laptop alone cannot resolve them
        # the bridge pod relayed them
        events = [e["data"] for e in bridge_log(stack.env, CLUSTER) if e["kind"] == "stream"]
        inbound = [e for e in events if e["direction"] == "inbound"]
        outbound = {e["dest"].rsplit(":", 1)[0] for e in events if e["direction"] == "outbound"}
        assert inbound and all(e["port"] == 8080 for e in inbound)
        assert outbound & {"gate", "ghes.acme.test", f"my-{stack.env.name}-main-control-plane"}
        numbers["bridge_streams"] = {"inbound": len(inbound), "outbound_dests": sorted(outbound)}
    finally:
        restore_s = app.stop()
    numbers["restore_s"] = restore_s
    assert app.proc is not None and app.proc.returncode in (0, 130), app.tail()
    assert_restored(stack, app)
    # the original Deployment serves again, and the same flow passes in the cluster
    y = new_yard(stack, "in-cluster-after")
    assert app_pods(stack.env, CLUSTER)
    m, _release, timing = ref.first_release(y, stack, SOLO, "after")
    numbers["in_cluster_after"] = timing
    assert mockyard(stack.env, "status").returncode == 0
    stack.numbers.put("dev_flow", numbers)


# -- 2. DNS queries from the laptop ---------------------------------------------------------------
DNS_CHECK = r"""
import json, socket, sys
sys.path.insert(0, sys.argv[1])
import dnsmsg
out = {}
name = "release-api.app.svc.cluster.local"
ns = [l.split()[1] for l in open("/etc/resolv.conf") if l.startswith("nameserver")][0]
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(5)
s.sendto(dnsmsg.build_query(7, name), (ns, 53))
data, src = s.recvfrom(4096)
out["hand_built"] = {"server": src[0], "answers": dnsmsg.parse_response(data)[3]}
try:
    import dns.resolver, dns.message, dns.query
except ImportError:
    out["dnspython"] = None
else:
    r = dns.resolver.Resolver()
    out["dnspython"] = sorted(a.to_text() for a in r.resolve(name, "A", search=False))
    q = dns.message.make_query(name, "A")
    resp = dns.query.tcp(q, ns, timeout=5)
    out["dnspython_tcp"] = sorted(rr.to_text() for rrset in resp.answer for rr in rrset)
print("DNS-RESULT " + json.dumps(out), flush=True)
"""


def test_dns_queries_from_the_laptop(stack: ref.Stack) -> None:
    h = stack.env.cluster(CLUSTER)
    ip = h.kubectl.get_json("service", "release-api", namespace="app")["spec"]["clusterIP"]
    python = str(MATRIX_PYTHON) if MATRIX_PYTHON.exists() else sys.executable
    script = stack.env.layout.root / "dns_check.py"
    script.write_text(DNS_CHECK)
    app = LaptopApp(stack.env, [python, str(script), str(REPO / "tests" / "devbridge")],
                    tag="dns").start()
    restore_s = app.wait_exit()  # the command ends: mockyard dev restores by itself
    line = next(ln for ln in app.text().splitlines() if ln.startswith("DNS-RESULT "))
    got = json.loads(line.removeprefix("DNS-RESULT "))
    assert [a[1] for a in got["hand_built"]["answers"]] == [ip], got
    if got["dnspython"] is not None:
        assert got["dnspython"] == [ip] and got["dnspython_tcp"] == [ip], got
    stack.numbers.put("dev_dns", {**got, "python": python, "restore_s": restore_s})
    assert_restored(stack, app)


# -- 3. the transport: kubectl port-forward -------------------------------------------------------
def test_transport_through_port_forward(stack: ref.Stack) -> None:
    """Half-close, a 120 s idle stream, latency and throughput, laptop -> agent ->
    port-forward -> bridge pod -> in-cluster servers (a probe Deployment taken over)."""
    h = stack.env.cluster(CLUSTER)
    h.apply(probe_manifests())
    h.wait_deployment("probe-servers", namespace="dev-probe", timeout=180)
    h.wait_deployment("probe-app", namespace="dev-probe", timeout=180)
    app = LaptopApp(stack.env, [sys.executable, str(PROBE),
                                "probe-servers.dev-probe.svc.cluster.local", "9000", "120"],
                    workload="probe-app", namespace="dev-probe", tag="probe").start()
    try:
        app.wait_exit(timeout=600)
    finally:
        app.close()
    line = next(ln for ln in app.text().splitlines() if ln.startswith("PROBE "))
    got = json.loads(line.removeprefix("PROBE "))
    stack.numbers.put("dev_transport_port_forward", got)
    # kubectl port-forward closes the stream when one side half-closes: a client that sends
    # FIN and waits for the reply gets nothing (docs/dev-bridge.md, Limits)
    assert got["half_close"] == "no reply after half-close", got
    assert got["idle_120s"] == "ok", got
    h.kubectl.run("delete", "namespace", "dev-probe", "--wait=false")


def probe_manifests() -> list[dict[str, Any]]:
    labels = {"app": "probe-servers"}
    code = (REPO / "tests" / "live" / "transport_probe.py").read_text()
    return [
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "dev-probe"}},
        {"apiVersion": "v1", "kind": "ConfigMap",
         "metadata": {"name": "probe", "namespace": "dev-probe"},
         "data": {"transport_probe.py": code}},
        {"apiVersion": "apps/v1", "kind": "Deployment",
         "metadata": {"name": "probe-servers", "namespace": "dev-probe"},
         "spec": {"replicas": 1, "selector": {"matchLabels": labels},
                  "template": {"metadata": {"labels": labels}, "spec": {
                      "terminationGracePeriodSeconds": 0,
                      "containers": [{
                          "name": "s", "image": "docker.io/library/python:3.12-alpine",
                          "imagePullPolicy": "IfNotPresent",
                          "command": ["python3", "-u", "/p/transport_probe.py", "--serve"],
                          "volumeMounts": [{"name": "p", "mountPath": "/p"}],
                          "readinessProbe": {"tcpSocket": {"port": 9001}}}],
                      "volumes": [{"name": "p", "configMap": {"name": "probe"}}]}}}},
        {"apiVersion": "v1", "kind": "Service",
         "metadata": {"name": "probe-servers", "namespace": "dev-probe"},
         "spec": {"selector": labels, "ports": [{"name": f"p{i}", "port": 9000 + i}
                                                for i in range(4)]}},
        # the workload taken over: its process (the probe client) runs on the laptop
        {"apiVersion": "apps/v1", "kind": "Deployment",
         "metadata": {"name": "probe-app", "namespace": "dev-probe"},
         "spec": {"replicas": 1, "selector": {"matchLabels": {"app": "probe-app"}},
                  "template": {"metadata": {"labels": {"app": "probe-app"}}, "spec": {
                      "terminationGracePeriodSeconds": 0,
                      "containers": [{
                          "name": "c", "image": "docker.io/library/python:3.12-alpine",
                          "imagePullPolicy": "IfNotPresent",
                          "command": ["sleep", "100000"]}]}}}},
    ]


# -- 4. crash safety ------------------------------------------------------------------------------
def test_crash_safety(stack: ref.Stack) -> None:
    numbers: dict[str, Any] = {}
    # a) SIGKILL of mockyard dev and its janitor (power loss): status says stale; --stop
    app = LaptopApp(stack.env, STANDIN, tag="crash-a").start()
    app.wait_listening()
    s = app.kill9(janitor=True)
    LaptopApp.kill_leftovers(s)
    st = stack.env.status()
    dev = [k for c in st.clusters for k in c.checks if k.name == "dev app/release-api"]
    assert dev and dev[0].level == "fail" and "stale: run `mockyard dev release-api -n app " \
        "--stop`" in dev[0].detail, dev
    assert "is no longer running" in dev[0].detail
    assert not st.healthy and "mockyard dev <name> --stop" in (st.hint or "")
    cli = mockyard(stack.env, "status")
    assert cli.returncode == 1 and "stale: run `mockyard dev release-api -n app --stop`" in \
        cli.stdout, cli.stdout
    t0 = time.monotonic()
    stop = mockyard(stack.env, "dev", "release-api", "-n", "app", "--stop")
    assert stop.returncode == 0 and "restored app/release-api" in stop.stdout, stop
    numbers["stop_s"] = round(time.monotonic() - t0, 1)
    assert_restored(stack, app)
    # b) SIGKILL again, then a new `mockyard dev` resumes the stale takeover, exits, restores
    app = LaptopApp(stack.env, STANDIN, tag="crash-b").start()
    app.wait_listening()
    LaptopApp.kill_leftovers(app.kill9(janitor=True))
    d = stack.env.cluster(CLUSTER).kubectl.get_json("deployment", "release-api", namespace="app")
    assert d["spec"]["replicas"] == 0 and dt.record_of(d).replicas == 1  # type: ignore[union-attr]
    again = LaptopApp(stack.env, STANDIN, tag="crash-b2").start()
    assert "resuming the takeover left by pid" in again.text()
    numbers["resume_takeover_s"] = again.takeover_s
    again.wait_listening()
    again.stop()
    assert_restored(stack, again)
    # c) SIGKILL, then `mockyard wire` restores (as `mockyard up` does)
    app = LaptopApp(stack.env, STANDIN, tag="crash-c").start()
    app.wait_listening()
    LaptopApp.kill_leftovers(app.kill9(janitor=True))
    t0 = time.monotonic()
    wire = mockyard(stack.env, "wire")
    assert wire.returncode == 0, wire.stderr
    assert "restored app/release-api" in wire.stderr, wire.stderr
    numbers["wire_with_restore_s"] = round(time.monotonic() - t0, 1)
    assert_restored(stack)
    # d) SIGKILL of mockyard dev alone: its janitor stops the process and restores
    app = LaptopApp(stack.env, STANDIN, tag="crash-d").start()
    app.wait_listening()
    s = app.kill9(janitor=False)
    t0 = time.monotonic()
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        d = stack.env.cluster(CLUSTER).kubectl.get_json("deployment", "release-api",
                                                        namespace="app")
        if dt.record_of(d) is None and d["status"].get("readyReplicas") == 1:
            break
        time.sleep(0.5)
    numbers["janitor_restore_s"] = round(time.monotonic() - t0, 1)
    assert_restored(stack, app)
    with pytest.raises(ProcessLookupError):
        os.kill(int(s["command_pid"]), 0)  # the laptop process was stopped too
    janitor_log = (app.session_dir / "janitor.log").read_text()
    assert "ended without restoring" in janitor_log and "restored app/release-api" in \
        janitor_log, janitor_log
    # e) the in-cluster flow passes again
    y = new_yard(stack, "after-crashes")
    ref.first_release(y, stack, SOLO, "crash")
    assert mockyard(stack.env, "status").returncode == 0
    stack.numbers.put("dev_crash", numbers)


# -- 5. a breakpoint-like stall -------------------------------------------------------------------
def test_breakpoint_like_stall_in_the_webhook_stage_handler(stack: ref.Stack) -> None:
    """The laptop process stops for 60 s inside the webhook-stage callback (the whole process,
    as a debugger does). Records what Spinnaker's emulator, the stand-in and the test see."""
    app = LaptopApp(stack.env, ["python", str(STALL), "60", "-v"], tag="stall").start()
    found: dict[str, Any] = {}
    try:
        app.wait_listening()
        y = new_yard(stack, "stall")
        m = ref.merge_pr(y, {"README.md": "stall\n"}, branch="stall", title="Stall")
        t0 = time.monotonic()
        ex = y.spinnaker.wait_for_execution(ref.APPLICATION, pipeline=ref.PIPELINE, timeout=180)
        found["execution_status"] = ex.status
        found["execution_end_s"] = round(time.monotonic() - t0, 1)
        stage = ex.stage("webhook")
        found["webhook_stage"] = {"status": stage["status"],
                                  "error": (stage.get("context") or {}).get("webhook", {})}
        # while stalled, yard.app (through the bridge) does not answer
        try:
            httpx.get(stack.session.app.url + "/healthz", timeout=5)  # type: ignore[union-attr]
            found["app_during_stall"] = "answered"
        except httpx.HTTPError as e:
            found["app_during_stall"] = f"{type(e).__name__}"
        resumed = time.monotonic() + 90
        while "[stall] resumed" not in app.text() and time.monotonic() < resumed:
            time.sleep(1)
        found["resumed"] = "[stall] resumed" in app.text()
        # the stand-in's view once it runs again (it may never learn the outcome: Echo's
        # deliveries during the stall timed out)
        release: dict[str, Any] | None = None
        settle = time.monotonic() + 60
        while time.monotonic() < settle:
            release = local_release(m.sha)
            if release["state"] in ("rolled_out", "failed"):
                break
            time.sleep(1)
        assert release is not None
        found["release_state"] = release["state"]
        found["release_reason"] = release.get("reason")
        found["release_webhook_stage_called"] = release["webhook_stage"]["called"]
        found["release_s"] = round(time.monotonic() - t0, 1)
        found["echo"] = [(d.get("type"), d.get("status"), d.get("error"))
                         for d in ex.refresh().events()][:12]
        found["port_forward_restarts"] = app.text().count("port-forward to the bridge pod "
                                                          "dropped")
    finally:
        app.stop()
    stack.numbers.put("dev_stall", found)
    assert found["resumed"]
    assert_restored(stack, app)
    y = new_yard(stack, "after-stall")
    ref.first_release(y, stack, SOLO, "after-stall")


def test_no_undeclared_images_and_teardown(stack: ref.Stack) -> None:
    env = stack.env
    assert undeclared_by_cluster(env) == {k: [] for k in env.clusters}
    assert env.dev_takeovers() == []
    if ref.KEEP:
        return
    stack.backend.stop()
    containers, network = leftovers(f"my-{env.name}-", f"mockyard-{env.name}")
    assert containers == [] and not network
