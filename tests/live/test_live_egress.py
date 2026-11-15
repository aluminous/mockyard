"""M9: the egress report and blocking on the smallest two-cluster environment, `m9-eg`.

Hub (with the emulator Pod, so the report is projected into the state folder through the
control journal) and one target, both without Istio/Rollouts. A probe pod in the target does
DNS + HTTP to a public name, TLS to a literal public IP, a lookup of an allowlisted name, and
in-environment traffic: the hub node's API server and an exposed hub NodePort by its
production-like hostname; the hub's own probe reaches the target's API server (`up` checks it).

* `report` (the default): every outside attempt appears with the right pod and namespace and
  the requests still succeed; the allowlisted name is not reported; nothing in-environment is.
* `block` (switched by editing the topology and `wire`, no recreation): the outside attempts
  fail within a second and still appear (marked blocked); the allowlisted name and all
  in-environment traffic keep working.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from live_support import PY_IMAGE, REPO, leftovers

from mockyard.cluster import Environment, Kubectl
from mockyard.core.readiness import wait_until
from mockyard.testing.cluster import YardCluster

pytestmark = [pytest.mark.live, pytest.mark.timeout(2400)]

ENV = os.environ.get("MOCKYARD_M9_EGRESS_ENV", "m9-eg")
WORK = REPO / ".mockyard" / "m9-egress"
NS = "egress-probe"
ALLOWED = "example.org"
NUMBERS: dict[str, Any] = {}

TOPOLOGY: dict[str, Any] = {
    "schema": 1,
    "name": ENV,
    "clusters": {"hub": {"roles": ["hub"], "components": []},
                 "target": {"roles": ["target"], "components": []}},
    "kubeconfigs": [{"namespace": "app", "secret": "target-kubeconfig",
                     "contexts": {"target": "target"}}],
    "expose": [{"name": "web", "namespace": "app", "service": "web", "port": 8000,
                "node_port": 30095, "hostnames": ["web.corp.test"]}],
    "images": [PY_IMAGE],
    "emulators": {"enabled": True},
    "egress": {"mode": "report", "allow": [ALLOWED]},
}

PROBE = r"""
import json, socket, ssl, sys, time, urllib.error, urllib.request
out = {}
def check(name, fn):
    t0 = time.monotonic()
    try:
        out[name] = [True, round(time.monotonic() - t0, 3), str(fn())[:100]]
    except Exception as e:
        out[name] = [False, round(time.monotonic() - t0, 3), f"{type(e).__name__}: {e}"[:160]]
    out[name][1] = round(time.monotonic() - t0, 3)
def http(url):
    try:
        with urllib.request.urlopen(url, timeout=8) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
def tls(ip):
    ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
    with socket.create_connection((ip, 443), timeout=5) as s, ctx.wrap_socket(s) as t:
        return t.version()
def tcp(host, port):
    socket.create_connection((host, port), timeout=5).close(); return "connected"
hub = sys.argv[1]
check("http example.com", lambda: http("http://example.com/"))
check("tls 1.1.1.1", lambda: tls("1.1.1.1"))
check("http allowed", lambda: http("http://%s/" % sys.argv[2]))
check("allowed ips", lambda: sorted({a[4][0] for a in socket.getaddrinfo(sys.argv[2], 80)}))
check("tcp hub api", lambda: tcp(hub, 6443))
check("http hub nodeport by name", lambda: http("http://web.corp.test:30095/"))
print(json.dumps(out))
"""

WEB = [
    {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "app"}},
    {"apiVersion": "apps/v1", "kind": "Deployment",
     "metadata": {"name": "web", "namespace": "app"},
     "spec": {"replicas": 1, "selector": {"matchLabels": {"app": "web"}},
              "template": {"metadata": {"labels": {"app": "web"}},
                           "spec": {"containers": [{
                               "name": "web", "image": PY_IMAGE,
                               "imagePullPolicy": "IfNotPresent",
                               "command": ["python3", "-m", "http.server", "8000"],
                               "ports": [{"containerPort": 8000}]}]}}}},
    {"apiVersion": "v1", "kind": "Service", "metadata": {"name": "web", "namespace": "app"},
     "spec": {"selector": {"app": "web"}, "ports": [{"port": 8000, "targetPort": 8000}]}},
]


def write_topology(mode: str) -> Path:
    WORK.mkdir(parents=True, exist_ok=True)
    data = json.loads(json.dumps(TOPOLOGY))
    data["egress"]["mode"] = mode
    path = WORK / "mockyard.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    return path


def load(mode: str) -> Environment:
    return Environment.load(write_topology(mode), workspace=REPO)


@pytest.fixture(scope="module")
def env() -> Iterator[Environment]:
    e = load("report")
    e.down(purge=True)
    t0 = time.monotonic()
    try:
        e.up()
        NUMBERS["bring_up_seconds"] = round(time.monotonic() - t0, 1)
        e.hub.kubectl.apply(WEB, server_side=True)
        e.hub.kubectl.rollout_status("deployment/web", namespace="app", timeout=180)
        e.wire()
        # the NodePort answers once the hub's kube-proxy synced (a second or so after wire)
        url = f"http://{e.hub.node_name}:30095/"
        wait_until(lambda: e.runner.run(["podman", "exec", e.cluster("target").node_name,
                                         "curl", "-sf", "-o", "/dev/null", url],
                                        check=False).ok or None,
                   timeout=60, interval=1.0, what=f"{url} from the target node")
        yield e
    finally:
        t1 = time.monotonic()
        e.down(purge=True)
        NUMBERS["down_seconds"] = round(time.monotonic() - t1, 1)
        (WORK / "numbers.json").write_text(json.dumps(NUMBERS, indent=2, default=str) + "\n")
        print(f"\n[m9 egress] {json.dumps(NUMBERS, default=str)}")


def run_probe(env: Environment, tag: str) -> tuple[str, dict[str, list[Any]]]:
    """Run the probe pod in the target and keep it (its IP must still map to it when the
    report is collected); returns the pod name and the results."""
    k: Kubectl = env.cluster("target").kubectl
    name = f"probe-{tag}-{uuid.uuid4().hex[:5]}"
    k.apply([{"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": NS}},
             {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": NS},
              "spec": {"restartPolicy": "Never", "terminationGracePeriodSeconds": 0,
                       "containers": [{"name": "c", "image": PY_IMAGE,
                                       "imagePullPolicy": "IfNotPresent",
                                       "command": ["python3", "-c", PROBE, env.hub.node_name,
                                                   ALLOWED]}]}}])

    def done() -> str | None:
        phase = k.get_json("pod", name, namespace=NS).get("status", {}).get("phase")
        return phase if phase in ("Succeeded", "Failed") else None

    assert wait_until(done, timeout=180, interval=1.0, what=name) == "Succeeded"
    out = json.loads(k.run("logs", name, "-n", NS).stdout.strip().splitlines()[-1])
    return name, out


def attempts_of(env: Environment, pod: str) -> list[Any]:
    return [a for a in YardCluster(env.cluster("target")).egress_attempts() if a.pod == pod]


def test_report_mode_records_outside_attempts_and_lets_them_through(env: Environment) -> None:
    pod, r = run_probe(env, "report")
    NUMBERS["report_probe"] = r
    for key in ("http example.com", "tls 1.1.1.1", "http allowed", "tcp hub api",
                "http hub nodeport by name"):
        assert r[key][0], (key, r[key])
    t0 = time.monotonic()
    mine = attempts_of(env, pod)
    NUMBERS["collect_seconds"] = round(time.monotonic() - t0, 1)
    NUMBERS["report_attempts"] = [str(a) for a in mine]
    by = {(a.kind, a.destination, a.port): a for a in mine}
    dns = by.get(("dns", "example.com", 53))
    assert dns is not None and dns.namespace == NS and dns.count >= 1 and not dns.blocked
    assert dns.first_seen and dns.last_seen >= dns.first_seen
    tls = by.get(("ip", "1.1.1.1", 443))
    assert tls is not None and tls.namespace == NS and tls.protocol == "tcp" and not tls.blocked
    assert any(a.kind == "ip" and a.port == 80 for a in mine)  # the HTTP connection by IP
    allowed_ips = set(json.loads(r["allowed ips"][2].replace("'", '"')))
    assert not any(a.destination == ALLOWED or a.destination in allowed_ips for a in mine)
    internal = {env.hub.node_name, "web.corp.test"}
    assert not any(a.destination in internal for a in mine)
    # nothing else in the environment (the harness's own pods) tried to reach outside
    hub = YardCluster(env.hub).egress_attempts()
    others = [str(a) for a in YardCluster(env.cluster("target")).egress_attempts()
              if a.pod != pod] + [str(a) for a in hub]
    NUMBERS["harness_attempts"] = others
    assert others == [], others
    # projected into the state folder through the control journal
    state = env.layout.share_state / "clusters" / "target" / "egress.yaml"
    doc = wait_until(lambda: yaml.safe_load(state.read_text()) if state.is_file() else None,
                     timeout=30, interval=0.5, what=str(state))
    assert doc["mode"] == "report"
    assert any(a["destination"] == "1.1.1.1" and a["pod"] == pod for a in doc["attempts"])
    st = env.status()
    check = next(c for c in st.clusters if c.key == "target")
    assert any(e["destination"] == "example.com" for e in check.egress)


def test_block_mode_fails_fast_reports_and_keeps_the_environment_working(
        env: Environment) -> None:
    blocked = load("block")
    t0 = time.monotonic()
    blocked.wire()
    NUMBERS["switch_to_block_seconds"] = round(time.monotonic() - t0, 1)
    pod, r = run_probe(blocked, "block")
    NUMBERS["block_probe"] = r
    for key in ("http example.com", "tls 1.1.1.1"):
        ok, seconds, detail = r[key]
        assert not ok and seconds < 1.0, (key, r[key])
    assert "Name does not resolve" in r["http example.com"][2] or "Errno -2" in \
        r["http example.com"][2]
    assert "refused" in r["tls 1.1.1.1"][2].lower()
    for key in ("http allowed", "tcp hub api", "http hub nodeport by name"):
        assert r[key][0], (key, r[key])
    mine = attempts_of(blocked, pod)
    NUMBERS["block_attempts"] = [str(a) for a in mine]
    by = {(a.kind, a.destination, a.port): a for a in mine}
    dns = by.get(("dns", "example.com", 53))
    assert dns is not None and dns.blocked and dns.namespace == NS and "NXDOMAIN" in dns.rcodes
    ip = by.get(("ip", "1.1.1.1", 443))
    assert ip is not None and ip.blocked
    assert not any(a.destination == ALLOWED for a in mine)
    # the hub still reaches the target's API server (the probe checks of `status`)
    st = blocked.status()
    assert st.healthy, st.problems()
    # back to report mode: the main forward is restored
    load("report").wire()
    _, again = run_probe(env, "again")
    assert again["http example.com"][0], again


def test_teardown_leaves_nothing(env: Environment) -> None:
    env.down(purge=True)
    containers, network = leftovers(f"my-{ENV}-", f"mockyard-{ENV}")
    assert containers == [] and not network
