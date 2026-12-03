"""In-cluster probe pod for name resolution and reachability checks.

One small pod per cluster (`mockyard-system/probe`) answers "does this name resolve from a pod?",
"can a pod open a TCP connection to host:port?" and "does host:port complete a TLS handshake
for host with a certificate the environment CA verifies?". `up` uses it to verify wiring before it
returns; `status` re-runs the same checks, which is how a restarted environment (node IPs changed,
pod DNS broken) is detected.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from mockyard.cluster.kubectl import Kubectl, namespace_manifest
from mockyard.core.errors import CommandError, MockyardError
from mockyard.core.naming import MANAGED_BY, MANAGED_BY_LABEL, SYSTEM_NAMESPACE

PROBE_IMAGE = "docker.io/library/python:3.12-alpine"
"""Image of the probe pod; every cluster declares it (`required_images`), so the registry
proxy serves it to every node."""
PROBE_POD = "probe"
DNS_REPEAT = 40
"""A DNS check passes only if this many consecutive lookups succeed: right after a CoreDNS
restart, terminating old pods may still answer some queries with NXDOMAIN."""

_SCRIPT = r"""
import json, socket, ssl, sys
out = {}
repeat = int(sys.argv[1])
ca = sys.argv[2]
for arg in sys.argv[3:]:
    kind, _, target = arg.partition(":")
    try:
        if kind == "dns":
            addrs = set()
            for _ in range(repeat):
                infos = socket.getaddrinfo(target, None, proto=socket.IPPROTO_TCP)
                addrs |= {i[4][0] for i in infos}
            out[arg] = [True, ",".join(sorted(addrs))]
        elif kind == "tls":
            host, port = target.rsplit(":", 1)
            ctx = ssl.create_default_context(cadata=ca or None)
            with socket.create_connection((host, int(port)), timeout=3) as s:
                with ctx.wrap_socket(s, server_hostname=host) as t:
                    out[arg] = [True, f"verified ({t.version()})"]
        else:
            host, port = target.rsplit(":", 1)
            socket.create_connection((host, int(port)), timeout=3).close()
            out[arg] = [True, "connected"]
    except Exception as e:
        out[arg] = [False, f"{type(e).__name__}: {e}"]
print(json.dumps(out))
"""


@dataclass(frozen=True)
class ProbeCheck:
    """`dns:<name>`, `tcp:<host>:<port>` or `tls:<host>:<port>`."""

    spec: str
    ok: bool
    detail: str


def dns(name: str) -> str:
    return f"dns:{name}"


def tcp(host: str, port: int) -> str:
    return f"tcp:{host}:{port}"


def tls(host: str, port: int) -> str:
    """A TLS handshake for `host`, verified with the CA `run_checks` is given."""
    return f"tls:{host}:{port}"


def probe_manifests(image: str = PROBE_IMAGE) -> list[dict[str, Any]]:
    labels = {MANAGED_BY_LABEL: MANAGED_BY, "app.kubernetes.io/name": "mockyard-probe"}
    return [
        namespace_manifest(SYSTEM_NAMESPACE),
        {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"name": PROBE_POD, "namespace": SYSTEM_NAMESPACE, "labels": labels},
            "spec": {
                "terminationGracePeriodSeconds": 0,
                "containers": [
                    {
                        "name": "probe",
                        "image": image,
                        "imagePullPolicy": "IfNotPresent",
                        "command": ["sleep", "2147483647"],
                        "resources": {"requests": {"cpu": "5m", "memory": "16Mi"}},
                    }
                ],
            },
        },
    ]


def deploy(kubectl: Kubectl, *, timeout: float = 240.0) -> None:
    kubectl.apply(probe_manifests())
    kubectl.wait(
        f"pod/{PROBE_POD}", condition="condition=Ready", namespace=SYSTEM_NAMESPACE, timeout=timeout
    )


def run_checks(
    kubectl: Kubectl, specs: Sequence[str], *, timeout: float = 45.0, repeat: int = DNS_REPEAT,
    ca: str = "",
) -> list[ProbeCheck]:
    """Run checks in the probe pod; `tls:` checks verify with `ca` (PEM). A missing or broken
    probe pod yields failed checks."""
    if not specs:
        return []
    try:
        res = kubectl.exec(
            PROBE_POD,
            ["python3", "-c", _SCRIPT, str(repeat), ca, *specs],
            namespace=SYSTEM_NAMESPACE,
            timeout=timeout,
            check=False,
        )
    except CommandError as e:
        return [ProbeCheck(s, False, f"probe failed: {e.message.splitlines()[0]}") for s in specs]
    if not res.ok:
        reason = (res.stderr.strip().splitlines() or ["probe pod not available"])[-1]
        return [ProbeCheck(s, False, f"probe failed: {reason}") for s in specs]
    try:
        data = json.loads(res.stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        raise MockyardError(f"unexpected probe output: {res.stdout[:200]!r}") from None
    return [ProbeCheck(s, bool(data[s][0]), str(data[s][1])) for s in specs]
