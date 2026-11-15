"""Observing and steering an Argo Rollout from tests (no kubectl-argo-rollouts plugin needed)."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from mockyard.cluster.kubectl import Kubectl
from mockyard.core import timing
from mockyard.core.readiness import wait_until

# Rollouts 1.8 writes the unqualified name; older versions the qualified one. Accept both.
SCALE_DOWN_ANNOTATIONS = ("scale-down-deadline", "argo-rollouts.argoproj.io/scale-down-deadline")
HASH_LABEL = "rollouts-pod-template-hash"


@dataclass(frozen=True)
class ReplicaSetInfo:
    name: str
    hash: str
    role: str  # stable | canary | old
    replicas: int
    ready: int
    scale_down_deadline: str | None = None


@dataclass(frozen=True)
class RolloutState:
    name: str
    phase: str
    paused: bool
    message: str
    stable_hash: str
    current_hash: str
    replica_sets: list[ReplicaSetInfo] = field(default_factory=list)
    weights: dict[str, dict[str, int]] = field(default_factory=dict)
    """`<virtualservice>/<route>` -> {"stable"|"canary"|<host>: weight}."""

    def _role(self, role: str) -> list[ReplicaSetInfo]:
        return [r for r in self.replica_sets if r.role == role]

    @property
    def stable(self) -> ReplicaSetInfo | None:
        return next(iter(self._role("stable")), None)

    @property
    def canary(self) -> ReplicaSetInfo | None:
        return next(iter(self._role("canary")), None)

    @property
    def old(self) -> list[ReplicaSetInfo]:
        return self._role("old")


def _host_role(host: str, namespace: str, stable: str | None, canary: str | None) -> str:
    short = host.split(".", 1)[0]
    same_ns = host == short or host.split(".")[1:2] == [namespace]
    for role, svc in (("stable", stable), ("canary", canary)):
        if svc and short == svc and same_ns:
            return role
    return host


def virtualservice_weights(
    vs: dict[str, Any], routes: list[str], namespace: str, stable: str | None, canary: str | None
) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    name = vs["metadata"]["name"]
    for http in (vs.get("spec") or {}).get("http") or []:
        rname = http.get("name", "")
        if routes and rname not in routes:
            continue
        dests = http.get("route") or []
        weights: dict[str, int] = {}
        for d in dests:
            host = (d.get("destination") or {}).get("host", "")
            default = 100 if len(dests) == 1 else 0
            weights[_host_role(host, namespace, stable, canary)] = int(d.get("weight", default))
        out[f"{name}/{rname}"] = weights
    return out


class RolloutProbe:
    def __init__(self, kubectl: Kubectl, name: str, namespace: str) -> None:
        self.kubectl = kubectl
        self.name = name
        self.namespace = namespace

    def raw(self) -> dict[str, Any]:
        return self.kubectl.get_json("rollouts.argoproj.io", self.name, namespace=self.namespace)

    def state(self) -> RolloutState:
        ro = self.raw()
        spec, status = ro.get("spec") or {}, ro.get("status") or {}
        stable_hash = status.get("stableRS", "")
        current_hash = status.get("currentPodHash", "")
        rss = []
        items = self.kubectl.get_json("replicasets", namespace=self.namespace).get("items", [])
        for rs in items:
            meta = rs["metadata"]
            owners = meta.get("ownerReferences") or []
            if not any(o.get("kind") == "Rollout" and o.get("name") == self.name for o in owners):
                continue
            h = (meta.get("labels") or {}).get(HASH_LABEL, "")
            role = "stable" if h == stable_hash else "canary" if h == current_hash else "old"
            ann = meta.get("annotations") or {}
            deadline = next((ann[a] for a in SCALE_DOWN_ANNOTATIONS if a in ann), None)
            rss.append(
                ReplicaSetInfo(
                    name=meta["name"],
                    hash=h,
                    role=role,
                    replicas=int((rs.get("spec") or {}).get("replicas", 0)),
                    ready=int((rs.get("status") or {}).get("readyReplicas", 0) or 0),
                    scale_down_deadline=deadline,
                )
            )
        canary = (spec.get("strategy") or {}).get("canary") or {}
        istio = (canary.get("trafficRouting") or {}).get("istio") or {}
        services = istio.get("virtualServices") or (
            [istio["virtualService"]] if istio.get("virtualService") else []
        )
        weights: dict[str, dict[str, int]] = {}
        for vs_ref in services:
            vs = self.kubectl.get_json(
                "virtualservices.networking.istio.io", vs_ref["name"], namespace=self.namespace
            )
            weights.update(
                virtualservice_weights(
                    vs,
                    list(vs_ref.get("routes") or []),
                    self.namespace,
                    canary.get("stableService"),
                    canary.get("canaryService"),
                )
            )
        return RolloutState(
            name=self.name,
            phase=str(status.get("phase", "")),
            paused=bool(status.get("pauseConditions")) or bool(spec.get("paused")),
            message=str(status.get("message", "")),
            stable_hash=stable_hash,
            current_hash=current_hash,
            replica_sets=sorted(rss, key=lambda r: r.name),
            weights=weights,
        )

    @timing.timed_wait
    def wait(
        self, predicate: Callable[[RolloutState], bool], *, what: str, timeout: float = 300
    ) -> RolloutState:
        def check() -> RolloutState | None:
            s = self.state()
            return s if predicate(s) else None

        return wait_until(check, timeout=timeout, interval=2.0, what=f"rollout {self.name}: {what}")

    def wait_phase(self, phase: str, *, timeout: float = 300) -> RolloutState:
        return self.wait(lambda s: s.phase == phase, what=f"phase {phase}", timeout=timeout)

    def wait_paused(self, *, timeout: float = 300) -> RolloutState:
        return self.wait(lambda s: s.paused and s.phase == "Paused", what="paused", timeout=timeout)

    def _patch_status(self, patch: dict[str, Any]) -> None:
        self.kubectl.run(
            "patch",
            "rollouts.argoproj.io",
            self.name,
            "-n",
            self.namespace,
            "--type",
            "merge",
            "--subresource",
            "status",
            "-p",
            json.dumps({"status": patch}),
        )

    def promote(self) -> None:
        """Continue past the current pause step (what `kubectl argo rollouts promote` does)."""
        if (self.raw().get("spec") or {}).get("paused"):
            self.kubectl.run(
                "patch",
                "rollouts.argoproj.io",
                self.name,
                "-n",
                self.namespace,
                "--type",
                "merge",
                "-p",
                '{"spec":{"paused":false}}',
            )
        self._patch_status({"pauseConditions": None})

    def abort(self) -> None:
        self._patch_status({"abort": True})
