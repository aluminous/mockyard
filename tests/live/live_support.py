"""Support for live tests: one-shot pods, HTTP workloads, the Rollouts scenario, leftovers."""

from __future__ import annotations

import json
import subprocess
import uuid
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, TypeVar

from mockyard.cluster import ClusterHandle, Environment, Kubectl
from mockyard.cluster.rollout import RolloutState
from mockyard.core.readiness import wait_until

REPO = Path(__file__).resolve().parents[2]
EXAMPLES = REPO / "examples" / "topologies"
PY_IMAGE = "docker.io/library/python:3.12-alpine"
KUBECTL_IMAGE = "registry.k8s.io/kubectl:v1.31.14"
T = TypeVar("T")
R = TypeVar("R")


def parallel(fn: Callable[[T], R], items: Iterable[T]) -> list[R]:
    items = list(items)
    with ThreadPoolExecutor(max_workers=max(1, len(items))) as ex:
        return list(ex.map(fn, items))


def run_pod(
    k: Kubectl,
    namespace: str,
    container: dict[str, Any],
    *,
    volumes: Sequence[dict[str, Any]] = (),
    prefix: str = "t",
    timeout: float = 300,
) -> str:
    """Run a pod to completion and return its logs; fail with the logs if it fails."""
    name = f"{prefix}-{uuid.uuid4().hex[:6]}"
    k.apply(
        [
            {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace}},
            {
                "apiVersion": "v1",
                "kind": "Pod",
                "metadata": {"name": name, "namespace": namespace},
                "spec": {
                    "restartPolicy": "Never",
                    "terminationGracePeriodSeconds": 0,
                    "containers": [{"name": "c", "imagePullPolicy": "IfNotPresent", **container}],
                    "volumes": list(volumes),
                },
            },
        ]
    )

    def done() -> str | None:
        phase = k.get_json("pod", name, namespace=namespace).get("status", {}).get("phase")
        return phase if phase in ("Succeeded", "Failed") else None

    phase = wait_until(done, timeout=timeout, interval=1.0, what=f"pod {namespace}/{name}")
    logs = k.run("logs", name, "-n", namespace).stdout
    k.delete("pod", name, namespace=namespace)
    assert phase == "Succeeded", f"pod {name} failed:\n{logs}"
    return logs


def python_pod(k: Kubectl, namespace: str, code: str, **kw: Any) -> str:
    return run_pod(k, namespace, {"image": PY_IMAGE, "command": ["python3", "-c", code]}, **kw)


def pvc_write_read(k: Kubectl, namespace: str = "mockyard-pvc-test") -> str:
    """A PVC of Kind's default StorageClass binds and a pod writes and reads a file on it
    (Kind's local-path provisioner runs its helper image, baked into the node image, for the
    first time here). Cleans up; returns what the pod read."""
    claim = f"c-{uuid.uuid4().hex[:6]}"
    k.apply([{"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace}},
             {"apiVersion": "v1", "kind": "PersistentVolumeClaim",
              "metadata": {"name": claim, "namespace": namespace},
              "spec": {"accessModes": ["ReadWriteOnce"],
                       "resources": {"requests": {"storage": "10Mi"}}}}])
    try:
        out = run_pod(k, namespace, {
            "image": PY_IMAGE, "volumeMounts": [{"name": "d", "mountPath": "/data"}],
            "command": ["sh", "-c", "echo written > /data/f && cat /data/f"]},
            volumes=[{"name": "d", "persistentVolumeClaim": {"claimName": claim}}],
            prefix="pvc", timeout=180)
        assert k.get_json("pvc", claim, namespace=namespace)["status"]["phase"] == "Bound"
        return out.strip()
    finally:
        k.run("delete", "namespace", namespace, "--wait=false", check=False)


def resolve_in_fresh_pod(k: Kubectl, names: Sequence[str]) -> dict[str, list[str]]:
    code = (
        "import json,socket,sys\n"
        f"names={list(names)!r}\n"
        "print(json.dumps({n: sorted({a[4][0] for a in socket.getaddrinfo(n, None, "
        "proto=socket.IPPROTO_TCP)}) for n in names}))\n"
    )
    out = python_pod(k, "default", code, prefix="dns")
    return json.loads(out.strip().splitlines()[-1])


def http_get_in_fresh_pod(k: Kubectl, url: str, *, tries: int = 30) -> str:
    code = (
        "import time,urllib.request\n"
        f"for i in range({tries}):\n"
        "    try:\n"
        f"        print(urllib.request.urlopen({url!r}, timeout=5).read().decode()); break\n"
        "    except Exception as e:\n"
        "        err = e; time.sleep(2)\n"
        "else:\n"
        "    raise SystemExit(f'failed: {err!r}')\n"
    )
    return python_pod(k, "default", code, prefix="http")


RELEASE_API_BODY = "release-api ok"


def deploy_release_api(k: Kubectl, namespace: str = "app") -> None:
    labels = {"app": "release-api"}
    serve = (
        "import http.server\n"
        "class H(http.server.BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        f"        b = {RELEASE_API_BODY!r}.encode()\n"
        "        self.send_response(200); self.send_header('Content-Length', str(len(b)))\n"
        "        self.end_headers(); self.wfile.write(b)\n"
        "http.server.ThreadingHTTPServer(('', 8000), H).serve_forever()\n"
    )
    k.apply(
        [
            {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace}},
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {"name": "release-api", "namespace": namespace},
                "spec": {
                    "replicas": 1,
                    "selector": {"matchLabels": labels},
                    "template": {
                        "metadata": {"labels": labels},
                        "spec": {
                            "containers": [
                                {
                                    "name": "web",
                                    "image": PY_IMAGE,
                                    "command": ["python3", "-u", "-c", serve],
                                    "ports": [{"name": "http", "containerPort": 8000}],
                                    "readinessProbe": {"tcpSocket": {"port": 8000}},
                                }
                            ]
                        },
                    },
                },
            },
            {
                "apiVersion": "v1",
                "kind": "Service",
                "metadata": {"name": "release-api", "namespace": namespace},
                "spec": {"selector": labels, "ports": [{"port": 8080, "targetPort": "http"}]},
            },
        ]
    )
    k.rollout_status("deployment/release-api", namespace=namespace, timeout=240)


def kubectl_with_secret(env: Environment, context: str, *args: str) -> str:
    """Run kubectl in a hub pod that mounts the generated kubeconfig Secret."""
    spec = env.topology.kubeconfigs[0]
    return run_pod(
        env.hub.kubectl,
        spec.namespace,
        {
            "image": KUBECTL_IMAGE,
            "args": [f"--kubeconfig=/kube/{spec.key}", f"--context={context}", *args],
            "volumeMounts": [{"name": "kc", "mountPath": "/kube", "readOnly": True}],
        },
        volumes=[{"name": "kc", "secret": {"secretName": spec.secret}}],
        prefix="kubectl",
    )


def leftovers(prefix: str, network: str) -> tuple[list[str], bool]:
    names = subprocess.run(
        ["podman", "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True, check=True
    ).stdout.split()
    net = subprocess.run(["podman", "network", "inspect", network], capture_output=True)
    return [n for n in names if n.startswith(prefix)], net.returncode == 0


def vm_memory_mib() -> dict[str, int]:
    out = subprocess.run(
        ["podman", "machine", "ssh", "free -m"], capture_output=True, text=True
    ).stdout
    for line in out.splitlines():
        if line.startswith("Mem:"):
            f = line.split()
            return {"total": int(f[1]), "used": int(f[2]), "available": int(f[6])}
    return {}


# -- Argo Rollouts scenario -------------------------------------------------------------------
SINK_PY = r"""
import json, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
REQS, LOCK = [], threading.Lock()
class H(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        with LOCK:
            data = list(REQS)
        self._send(200, data if self.path == "/_requests" else {"ok": True})
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n).decode("utf-8", "replace")
        with LOCK:
            REQS.append({"path": self.path, "headers": dict(self.headers.items()), "body": body})
        self._send(200, {"ok": True})
    def log_message(self, *a):
        pass
ThreadingHTTPServer(("", 8000), H).serve_forever()
"""


def deploy_sink(k: Kubectl, namespace: str = "app", name: str = "rollouts-sink") -> None:
    labels = {"app": name}
    k.apply(
        [
            {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace}},
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {"name": name, "namespace": namespace},
                "spec": {
                    "replicas": 1,
                    "selector": {"matchLabels": labels},
                    "template": {
                        "metadata": {"labels": labels},
                        "spec": {
                            "containers": [
                                {
                                    "name": "sink",
                                    "image": PY_IMAGE,
                                    "command": ["python3", "-u", "-c", SINK_PY],
                                    "ports": [{"name": "http", "containerPort": 8000}],
                                    "readinessProbe": {"tcpSocket": {"port": 8000}},
                                }
                            ]
                        },
                    },
                },
            },
            {
                "apiVersion": "v1",
                "kind": "Service",
                "metadata": {"name": name, "namespace": namespace},
                "spec": {"selector": labels, "ports": [{"port": 8080, "targetPort": "http"}]},
            },
        ]
    )
    k.rollout_status(f"deployment/{name}", namespace=namespace, timeout=240)


def sink_requests(k: Kubectl, namespace: str = "app", name: str = "rollouts-sink") -> list[dict]:
    code = (
        "import urllib.request;"
        "print(urllib.request.urlopen('http://127.0.0.1:8000/_requests').read().decode())"
    )
    out = k.exec(f"deploy/{name}", ["python3", "-c", code], namespace=namespace).stdout
    return json.loads(out)


def notification_events(reqs: list[dict]) -> set[tuple[str, str, str]]:
    """(path cluster, header cluster, event) for every notification the sink received."""
    out = set()
    for r in reqs:
        if not r["path"].startswith("/rollouts/"):
            continue
        body = json.loads(r["body"])
        header = {k.lower(): v for k, v in r["headers"].items()}.get("x-mockyard-cluster", "")
        out.add((r["path"].removeprefix("/rollouts/"), header, body["event"]))
    return out


def canary_manifests(rev: str, *, istio: bool, namespace: str = "demo") -> list[dict[str, Any]]:
    """A 2-replica canary Rollout (setWeight 50, pause, setWeight 100); with Istio traffic
    routing through stable/canary Services and a VirtualService bound to the mockyard Gateway."""
    labels = {"app": "demo"}
    svc = lambda n: {  # noqa: E731
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {"name": n, "namespace": namespace},
        "spec": {"selector": labels, "ports": [{"name": "http", "port": 80, "targetPort": 8000}]},
    }
    canary: dict[str, Any] = {"steps": [{"setWeight": 50}, {"pause": {}}, {"setWeight": 100}]}
    objs: list[dict[str, Any]] = [
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace}},
    ]
    if istio:
        canary.update(
            {
                "stableService": "demo-stable",
                "canaryService": "demo-canary",
                "trafficRouting": {
                    "istio": {"virtualService": {"name": "demo", "routes": ["primary"]}}
                },
            }
        )
        objs += [
            svc("demo-stable"),
            svc("demo-canary"),
            {
                "apiVersion": "networking.istio.io/v1",
                "kind": "VirtualService",
                "metadata": {"name": "demo", "namespace": namespace},
                "spec": {
                    "hosts": ["demo.corp.test"],
                    "gateways": ["istio-ingress/mockyard-gateway"],
                    "http": [
                        {
                            "name": "primary",
                            "route": [
                                {"destination": {"host": "demo-stable"}, "weight": 100},
                                {"destination": {"host": "demo-canary"}, "weight": 0},
                            ],
                        }
                    ],
                },
            },
        ]
    objs.append(
        {
            "apiVersion": "argoproj.io/v1alpha1",
            "kind": "Rollout",
            "metadata": {"name": "demo", "namespace": namespace},
            "spec": {
                "replicas": 2,
                "revisionHistoryLimit": 2,
                "selector": {"matchLabels": labels},
                "template": {
                    "metadata": {"labels": labels},
                    "spec": {
                        "containers": [
                            {
                                "name": "web",
                                "image": PY_IMAGE,
                                "command": ["python3", "-m", "http.server", "8000"],
                                "env": [{"name": "REV", "value": rev}],
                                "ports": [{"containerPort": 8000}],
                                "readinessProbe": {"tcpSocket": {"port": 8000}},
                            }
                        ]
                    },
                },
                "strategy": {"canary": canary},
            },
        }
    )
    return objs


def canary_scenario(h: ClusterHandle, *, istio: bool) -> tuple[RolloutState, RolloutState]:
    """v1 Healthy -> v2 paused at 50% -> promote -> Healthy. Returns (paused, final) states."""
    h.apply(canary_manifests("1", istio=istio))
    ro = h.rollout("demo", namespace="demo")
    ro.wait_phase("Healthy", timeout=300)
    h.apply(canary_manifests("2", istio=istio))
    paused = ro.wait_paused(timeout=300)
    ro.promote()
    final = ro.wait(
        lambda s: s.phase == "Healthy" and s.stable is not None and s.canary is None,
        what="Healthy after promote",
        timeout=300,
    )
    return paused, final


def wait_for_notifications(
    env: Environment, clusters: Sequence[str], events: Sequence[str], timeout: float = 120
) -> set[tuple[str, str, str]]:
    """Wait until the hub sink has every (cluster, event) pair, identified by path and header."""
    want = {(c, c, e) for c in clusters for e in events}

    def check() -> set[tuple[str, str, str]] | None:
        got = notification_events(sink_requests(env.hub.kubectl))
        return got if want <= got else None

    return wait_until(check, timeout=timeout, interval=3.0, what=f"notifications {sorted(want)}")


def undeclared_by_cluster(env: Environment) -> dict[str, list[str]]:
    """Every image a node asked the registry proxy for that is not declared for it, since the
    proxy started (also of pods that are gone): the hermeticity check."""
    return {key: [v.message() for v in env.undeclared_images(key, since=0.0)]
            for key in env.clusters}
