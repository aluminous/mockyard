"""Structured health results for `status` and `doctor`, usable from tests and as JSON."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Literal

Level = Literal["ok", "warn", "fail"]
ContainerState = Literal["running", "paused", "stopped", "missing"]

RECREATE_HINT = (
    "node IPs changed or cross-cluster DNS is broken (container or VM restart?); environments "
    "are recreate-only: run `mockyard down` then `mockyard up`"
)


WIRE_HINT = "run `mockyard wire` (or `mockyard up`)"
NOT_WIRED_HINT = (
    "names added since the environment was last wired (a new mock or hostname) are not in its "
    "CoreDNS yet: run `mockyard wire`; it keeps the clusters and their state"
)
IMAGES_HINT = (
    "a pod uses an image that is not declared: add it under images: in mockyard.yaml and run "
    "`mockyard up`, which applies it to the running clusters and recreates nothing (or build "
    "the local image it names); the check clears once that pod is gone"
)
REGISTRY_HINT = "run `mockyard up` to restart the registry proxy"
DEV_HINT = ("a workload is taken over by a `mockyard dev` that no longer runs: restore it with "
            "the `mockyard dev <name> --stop` command its line names")
DISK_HINT = (
    "free disk space where the failing `disk` check names it; a full disk also breaks other "
    "checks, so look at those again afterwards. Jenkins re-measures about hourly and puts a "
    "node it took offline back online by itself once enough is free"
)
INFRA_CHECKS = ("node-ip", "api", "kubeconfig")


@dataclass(frozen=True)
class Check:
    name: str
    level: Level
    detail: str = ""
    not_wired: bool = False
    """A failing `dns:`/`tcp:` probe for a name `wire` has not put into this cluster's CoreDNS
    yet (see `mark_not_wired`): `mockyard wire` fixes it, no recreate."""

    @property
    def ok(self) -> bool:
        return self.level != "fail"


@dataclass
class ClusterStatus:
    key: str
    name: str
    node: str
    roles: list[str]
    container: ContainerState
    api_ready: bool = False
    node_ready: bool = False
    node_ip: str | None = None
    checks: list[Check] = field(default_factory=list)
    egress: list[dict[str, Any]] = field(default_factory=list)
    """Egress attempts to outside the environment (cluster/egress.py)."""

    @property
    def healthy(self) -> bool:
        return (
            self.container == "running"
            and self.api_ready
            and self.node_ready
            and all(c.ok for c in self.checks)
        )

    @property
    def paused(self) -> bool:
        """Made unreachable on purpose (`mockyard cluster <key> pause`, a test's
        `unreachable()`); `mockyard cluster <key> resume` brings it back."""
        return self.container == "paused"

    @property
    def infra_healthy(self) -> bool:
        """Container, API and node are fine and the node IP did not change (ignores probes)."""
        return (
            self.container == "running"
            and self.api_ready
            and self.node_ready
            and all(c.ok for c in self.checks if c.name == "node-ip")
        )


@dataclass
class EnvironmentStatus:
    name: str
    exists: bool
    network: str
    network_exists: bool
    clusters: list[ClusterStatus] = field(default_factory=list)
    wiring: list[Check] = field(default_factory=list)
    host: list[Check] = field(default_factory=list)
    """Checks of the machine itself: free disk space of the host (cluster/disk.py)."""
    hint: str | None = None
    complete: bool = True
    """False when the last `up` recorded the nodes but did not finish (`env.json`)."""

    @property
    def healthy(self) -> bool:
        return (
            self.exists
            and self.complete
            and self.network_exists
            and bool(self.clusters)
            and all(c.healthy or c.paused for c in self.clusters)
            and all(c.ok for c in self.wiring)
            and all(c.ok for c in self.host)
        )

    def problems(self) -> list[str]:
        out: list[str] = []
        if not self.exists:
            return ["environment does not exist"]
        if not self.complete:
            out.append("the last `mockyard up` did not finish: components or wiring may be "
                       "missing")
        if not self.network_exists:
            out.append(f"network {self.network} is missing")
        for c in self.clusters:
            if c.paused:  # on purpose (`mockyard cluster <key> pause`): not a problem
                continue
            if c.container != "running":
                out.append(f"{c.key}: node container {c.node} is {c.container}")
                continue
            if not c.api_ready:
                out.append(f"{c.key}: API server is not ready")
            elif not c.node_ready:
                out.append(f"{c.key}: node is not Ready")
            out += [f"{c.key}: {k.name}: {k.detail}" for k in c.checks if not k.ok]
        out += [f"hub: {k.name}: {k.detail}" for k in self.wiring if not k.ok]
        out += [f"{k.name}: {k.detail}" for k in self.host if not k.ok]
        return out

    def failing(self) -> list[tuple[str, Check]]:
        """(cluster key, `hub-wiring` or `host`, check) of every failing check."""
        out = [(c.key, k) for c in self.clusters for k in c.checks if not k.ok]
        out += [("hub-wiring", k) for k in self.wiring if not k.ok]
        return out + [("host", k) for k in self.host if not k.ok]

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["healthy"] = self.healthy
        for c, cd in zip(self.clusters, d["clusters"], strict=True):
            cd["healthy"] = c.healthy
        d["problems"] = self.problems()
        return d


def probe_host(name: str) -> str | None:
    """The hostname of a `dns:<name>`, `tcp:<host>:<port>` or `tls:<host>:<port>` check name;
    None for others."""
    kind, _, target = name.partition(":")
    if kind == "dns":
        return target
    if kind in ("tcp", "tls"):
        return target.rsplit(":", 1)[0]
    return None


def mark_not_wired(
    checks: Sequence[Check],
    managed: Collection[str],
    present: Collection[str] | None,
    mocks: Mapping[str, Sequence[str]],
) -> list[Check]:
    """Mark the failing `dns:`/`tcp:` checks whose name `wire` manages in this cluster's CoreDNS
    (`managed`: aliases and rewrites it would write) but which the live Corefile does not hold
    (`present`). Those fail because nobody ran `wire` since the name appeared (a new mock
    folder, a new hostname), not because the infrastructure broke. A name the Corefile holds
    that still fails, a name `wire` does not manage (node names, API servers), or an unreadable
    Corefile (`present` None) keep the recreate reading."""
    if present is None:
        return list(checks)
    managed_l = {n.lower() for n in managed}
    present_l = {n.lower() for n in present}
    owner = {h.lower(): m for m, hosts in mocks.items() for h in hosts}
    out: list[Check] = []
    for c in checks:
        host = probe_host(c.name) if not c.ok else None
        if host is None or host.lower() not in managed_l or host.lower() in present_l:
            out.append(c)
            continue
        mock = owner.get(host.lower())
        what = (f"mock `{mock}` is on disk but not wired into the running environment yet"
                if mock else f"`{host}` is configured but not wired into the running "
                "environment yet")
        out.append(replace(c, detail=f"{what} (CoreDNS has no entry for {host}): run "
                           "`mockyard wire`", not_wired=True))
    return out


def disk_failed(st: EnvironmentStatus) -> bool:
    """A `disk`, `disk (host)` or `jenkins disk` check fails."""
    return any(k.name.split(" ")[0] == "disk" or k.name == "jenkins disk"
               for _, k in st.failing())


def status_hint(st: EnvironmentStatus) -> str:
    """The one next step for an unhealthy (existing, complete) environment, from what failed:
    infrastructure (node IP, API, cross-cluster DNS of wired names) needs a recreate; the
    registry proxy an `up`; an undeclared image an edit of `images:`; names not wired yet and
    the hub wiring a `wire`. A full disk wins over everything: it is the likely cause of
    the rest. Infrastructure wins over everything else."""
    if disk_failed(st):
        return DISK_HINT
    if any(c.container != "running" or not c.api_ready or not c.node_ready
           for c in st.clusters):
        return RECREATE_HINT
    failing = st.failing()
    names = {k.name for _, k in failing}
    dev = [k for _, k in failing if k.name.startswith("dev ")]
    if dev and len(dev) == len(failing):
        return DEV_HINT + "; or `mockyard up`/`mockyard wire`, which restore stale takeovers"
    if any(k.name in INFRA_CHECKS or (k.name.startswith(("dns:", "tcp:")) and not k.not_wired)
           for _, k in failing):
        return RECREATE_HINT
    if "registry" in names:
        old = next((k for _, k in failing if k.name == "registry" and "older Mockyard"
                    in k.detail), None)
        return "environments are recreate-only: run `mockyard down` then `mockyard up`" \
            if old else REGISTRY_HINT
    hints = []
    if "images" in names:
        hints.append(IMAGES_HINT)
    if any(k.not_wired for _, k in failing):
        hints.append(NOT_WIRED_HINT)
    elif any(where == "hub-wiring" for where, _ in failing) or names - {"images", "egress"}:
        hints.append(WIRE_HINT)
    return "; ".join(hints) or WIRE_HINT
