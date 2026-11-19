"""``yard.cluster(name)``: one cluster of the environment, by topology key (cluster backend).

A thin facade over :class:`mockyard.cluster.ClusterHandle`::

    target = yard.cluster("target-a")
    target.apply(manifests)                         # dict, list, YAML text or a Path
    ro = target.rollout("demo", namespace="demo")   # RolloutProbe
    state = ro.wait_paused()                        # phase, ReplicaSets, VirtualService weights
    ro.promote()
    target.wait_rollout("demo", namespace="demo")   # Healthy
    target.kubectl("get", "pods", "-n", "demo")     # stdout
    assert target.undeclared_images() == []         # every image a pod uses is declared
    assert target.egress_attempts() == []           # nothing tried to reach outside
    with target.unreachable():                      # API server and pods frozen (paused)
        ...                                         # resumed on exit, failure, reset
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mockyard.core import timing

if TYPE_CHECKING:
    from mockyard.cluster.egress import Attempt
    from mockyard.cluster.handle import ClusterHandle, Manifests
    from mockyard.cluster.mirror import Violation
    from mockyard.cluster.rollout import RolloutProbe, RolloutState
    from mockyard.core.runner import CommandResult


_PAUSED: dict[str, ClusterHandle] = {}
"""Clusters this process paused (node name -> handle): ``resume_paused()`` restores them."""


def resume_paused() -> list[str]:
    """Resume every cluster a test paused and did not resume (``yard.reset()`` and the end of
    the session call this); returns their keys."""
    resumed = []
    for node, handle in list(_PAUSED.items()):
        YardCluster(handle).resume()
        resumed.append(handle.key)
        _PAUSED.pop(node, None)
    return resumed


class YardCluster:
    def __init__(self, handle: ClusterHandle) -> None:
        self.handle = handle

    @property
    def name(self) -> str:
        """The topology key (`target-a`)."""
        return self.handle.key

    @property
    def kind_name(self) -> str:
        return self.handle.name

    @property
    def kubeconfig(self) -> Path:
        return self.handle.kubeconfig

    @property
    def roles(self) -> tuple[str, ...]:
        return self.handle.roles

    def apply(self, manifests: Manifests, *, server_side: bool = False) -> CommandResult:
        return self.handle.apply(manifests, server_side=server_side)

    def delete(self, manifests: Manifests, *, wait: bool = False) -> CommandResult:
        return self.handle.delete(manifests, wait=wait)

    @timing.timed_wait
    def wait_deployment(self, name: str, *, namespace: str, timeout: float = 300) -> None:
        self.handle.wait_deployment(name, namespace=namespace, timeout=timeout)

    def rollout(self, name: str, *, namespace: str) -> RolloutProbe:
        return self.handle.rollout(name, namespace=namespace)

    @timing.timed_wait
    def wait_rollout(
        self, name: str, *, namespace: str, phase: str = "Healthy", timeout: float = 300
    ) -> RolloutState:
        return self.handle.wait_rollout(name, namespace=namespace, phase=phase, timeout=timeout)

    def kubectl(
        self, *args: str, input: str | None = None, check: bool = True, timeout: float = 120
    ) -> str:
        """Run kubectl against this cluster; returns stdout (raises on failure if `check`)."""
        return self.handle.kubectl.run(*args, input=input, check=check, timeout=timeout).stdout

    def get(self, kind: str, name: str, *, namespace: str | None = None) -> dict[str, Any] | None:
        return self.handle.kubectl.get_optional(kind, name, namespace=namespace)

    def undeclared_images(self) -> list[Violation]:
        """Images a pod of this cluster asks for that are not declared under `images:` (or
        declared local images missing from the local store), from the registry proxy's
        records joined with the kubelet's events: each has `pod`, `image` and `message()`."""
        return list(self.handle.undeclared_images())

    def egress_attempts(self) -> list[Attempt]:
        """Attempts from inside this cluster to reach outside the environment, collected now:
        each `Attempt` has `destination` (name or IP), `kind` (`dns` or `ip`), `port`,
        `protocol`, `namespace`/`pod` of the source, `count`, `first_seen`/`last_seen` and
        `blocked` (docs/offline.md, "Egress")."""
        return list(self.handle.egress_attempts())

    # -- unreachable on purpose (docs/testing.md)

    def _engine(self) -> Any:
        if self.handle.node_engine is None:
            raise RuntimeError(f"{self.name}: no container engine to pause the node with")
        return self.handle.node_engine()

    def pause(self) -> None:
        """Freeze the cluster's node (API server and pods): clients time out. Prefer
        ``unreachable()``; a paused cluster is resumed by the next ``yard.reset()``."""
        from mockyard.cluster import pause

        _PAUSED[self.handle.node_name] = self.handle
        pause.pause(self._engine(), self.handle)

    def resume(self) -> None:
        """Unpause and wait until the API server is ready again."""
        from mockyard.cluster import pause

        pause.resume(self._engine(), self.handle)
        _PAUSED.pop(self.handle.node_name, None)

    @property
    def paused(self) -> bool:
        from mockyard.cluster import pause

        return pause.state(self._engine(), self.handle) == "paused"

    @contextlib.contextmanager
    def unreachable(self) -> Iterator[YardCluster]:
        """``with target.unreachable(): ...``: the cluster's API server (and every pod on it)
        stops answering for the block; it is resumed on exit, also when the block raises."""
        self.pause()
        try:
            yield self
        finally:
            self.resume()

    def __repr__(self) -> str:
        return f"YardCluster({self.name!r}, {self.kind_name!r})"


def lookup(clusters: Mapping[str, Any], name: str) -> YardCluster:
    if name not in clusters:
        known = ", ".join(sorted(clusters)) or "none"
        raise KeyError(f"no cluster {name!r} in this environment (clusters: {known})")
    return YardCluster(clusters[name])
