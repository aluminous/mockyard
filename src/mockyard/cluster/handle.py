"""`ClusterHandle`: one cluster of an environment, for later milestones and the test fixture."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from mockyard.cluster.kubectl import Kubectl
from mockyard.cluster.profiles import Profile
from mockyard.cluster.rollout import RolloutProbe, RolloutState
from mockyard.core.runner import CommandResult, CommandRunner

Manifests = Mapping[str, Any] | Sequence[Mapping[str, Any]] | str | Path


def _objects(manifests: Manifests) -> list[Mapping[str, Any]]:
    """Objects from a dict, a list of dicts, YAML text, or a YAML file."""
    if isinstance(manifests, Path):
        manifests = manifests.read_text()
    if isinstance(manifests, str):
        return [d for d in yaml.safe_load_all(manifests) if d is not None]
    if isinstance(manifests, Mapping):
        return [manifests]
    return list(manifests)


@dataclass(frozen=True)
class ClusterHandle:
    key: str
    name: str
    roles: tuple[str, ...]
    node_name: str
    kubeconfig: Path
    profile: Profile
    runner: CommandRunner = field(repr=False, compare=False)
    components: tuple[str, ...] = ()
    egress_source: Callable[[], list[Any]] | None = field(default=None, repr=False,
                                                           compare=False)
    """Collects this cluster's egress report (set by `Environment`)."""
    images_source: Callable[..., list[Any]] | None = field(default=None, repr=False,
                                                         compare=False)
    """The registry proxy's refused requests for this cluster (set by `Environment`)."""
    node_engine: Callable[[], Any] | None = field(default=None, repr=False, compare=False)
    """The container engine running the node (set by `Environment`): pause/resume."""
    node_exec: Callable[[list[str]], CommandResult] | None = field(default=None, repr=False,
                                                                    compare=False)
    """Runs a command in this cluster's node container (set by `Environment`)."""

    @property
    def is_hub(self) -> bool:
        return "hub" in self.roles

    @property
    def is_target(self) -> bool:
        return "target" in self.roles

    @property
    def kubectl(self) -> Kubectl:
        return Kubectl(self.runner, self.kubeconfig)

    # -- manifests ---------------------------------------------------------------------------
    def apply(self, manifests: Manifests, *, server_side: bool = False) -> CommandResult:
        return self.kubectl.apply(_objects(manifests), server_side=server_side)

    def delete(self, manifests: Manifests, *, wait: bool = False) -> CommandResult:
        doc = json.dumps({"apiVersion": "v1", "kind": "List", "items": _objects(manifests)})
        return self.kubectl.run(
            "delete",
            "-f",
            "-",
            "--ignore-not-found",
            f"--wait={str(wait).lower()}",
            input=doc,
            timeout=180,
        )

    # -- waiting -----------------------------------------------------------------------------
    def wait_deployment(self, name: str, *, namespace: str, timeout: float = 300) -> None:
        self.kubectl.rollout_status(f"deployment/{name}", namespace=namespace, timeout=timeout)

    def rollout(self, name: str, *, namespace: str) -> RolloutProbe:
        pin = self.profile.argo_rollouts
        return RolloutProbe(self.kubectl, name, namespace, cluster=self.key,
                            controller_version=pin.version if pin is not None else None,
                            node_exec=self.node_exec)

    def wait_rollout(
        self, name: str, *, namespace: str, phase: str = "Healthy", timeout: float = 300
    ) -> RolloutState:
        return self.rollout(name, namespace=namespace).wait_phase(phase, timeout=timeout)

    def undeclared_images(self, *, since: float | None = None) -> list[Any]:
        """Images this cluster's node asked the registry proxy for that are not declared
        (`mockyard.cluster.mirror.Violation`: `pod`, `image`, `message()`)."""
        if self.images_source is None:
            raise RuntimeError(f"cluster {self.key} has no registry proxy records source")
        return self.images_source(since=since)

    def egress_attempts(self) -> list[Any]:
        """Attempts to reach outside the environment (`mockyard.cluster.egress.Attempt`)."""
        if self.egress_source is None:
            raise RuntimeError(f"cluster {self.key} has no egress report source")
        return self.egress_source()
