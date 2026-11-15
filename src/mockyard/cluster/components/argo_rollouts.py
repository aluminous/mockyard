"""Argo Rollouts from the upstream release manifests pinned in the profile."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

import yaml

from mockyard.cluster.components.base import ComponentContext
from mockyard.cluster.kubectl import namespace_manifest
from mockyard.cluster.profiles import Artifact, ComponentPin, Profile
from mockyard.core import timing
from mockyard.core.errors import MockyardError

if TYPE_CHECKING:
    from mockyard.cluster.environment import ClusterHandle

NAME = "argo-rollouts"
NAMESPACE = "argo-rollouts"
DEPLOYMENT = "argo-rollouts"
NOTIFICATION_CONFIGMAP = "argo-rollouts-notification-configmap"
NOTIFICATION_SECRET = "argo-rollouts-notification-secret"
NOTIFICATION_OBJECTS = {("ConfigMap", NOTIFICATION_CONFIGMAP), ("Secret", NOTIFICATION_SECRET)}
SETUP_OPTION = "argo-rollouts-setup"
"""`ComponentContext.options` key: cluster key -> the rendered `target_setup` objects that are
the controller's notification ConfigMap/Secret (applied before the controller first starts)."""
READINESS = {"initialDelaySeconds": 1, "periodSeconds": 1}
"""The controller's readiness probe timing. Upstream asks for 10 s before the first probe and
5 s between probes, so `rollout status` could not return before 10-15 s; the probe itself
(`GET /metrics`, the same threshold) is unchanged, it is only asked sooner and more often."""


def notification_objects(objects: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The objects among `objects` that are the controller's notification configuration."""
    return [o for o in objects
            if (o.get("kind"), (o.get("metadata") or {}).get("name")) in NOTIFICATION_OBJECTS
            and (o.get("metadata") or {}).get("namespace") == NAMESPACE]


def quick_readiness(objects: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Tighten the controller Deployment's readiness probe timing in memory (`READINESS`);
    the pinned file itself is verified unchanged."""
    for obj in objects:
        if obj.get("kind") != "Deployment" or (obj.get("metadata") or {}).get("name") != DEPLOYMENT:
            continue
        for c in ((obj.get("spec") or {}).get("template") or {}).get("spec", {}).get(
                "containers") or []:
            probe = c.get("readinessProbe")
            if isinstance(probe, dict):
                for k, v in READINESS.items():
                    probe[k] = min(int(probe.get(k, v)), v)
    return objects


class ArgoRollouts:
    name = NAME
    # Istio CRDs first, so the controller sees VirtualService support when it starts.
    after: tuple[str, ...] = ("istio",)

    def _pin(self, profile: Profile) -> ComponentPin:
        pin = profile.argo_rollouts
        if pin is None or "install" not in pin.artifacts:
            raise MockyardError(
                f"profile {profile.name!r} pins no Argo Rollouts install manifest",
                hint="add argo_rollouts.artifacts.install (url + sha256) to the profile",
            )
        return pin

    def check(self, profile: Profile) -> None:
        self._pin(profile)

    def images(self, profile: Profile) -> list[str]:
        return list(self._pin(profile).images)

    def artifacts(self, profile: Profile) -> dict[str, Artifact]:
        pin = self._pin(profile)
        return {k: pin.artifacts[k] for k in ("install", "notifications") if k in pin.artifacts}

    def install(self, cluster: ClusterHandle, ctx: ComponentContext) -> None:
        """Order: everything but the controller (CRDs, RBAC, Services), then the
        notification objects with `target_setup`'s versions in place of upstream's, then the
        controller: it starts with the final notification configuration, so `target_setup`
        needs no restart afterwards (docs/performance.md)."""
        k = cluster.kubectl
        k.apply(namespace_manifest(NAMESPACE))
        docs: dict[str, list[dict[str, Any]]] = {}
        for key, art in self.artifacts(cluster.profile).items():
            text = ctx.artifact(art, f"argo-rollouts {key} manifest").read_text()
            docs[key] = [d for d in yaml.safe_load_all(text) if d]
        install = quick_readiness(docs.get("install", []))
        controller = [o for o in install if o.get("kind") == "Deployment"]
        rest = [o for o in install if o.get("kind") != "Deployment"]
        setup = notification_objects(list((ctx.options.get(SETUP_OPTION) or {}).get(
            cluster.key, [])))
        replaced = {(o["kind"], o["metadata"]["name"]) for o in setup}
        notifications = [o for o in docs.get("notifications", [])
                         if (o.get("kind"), (o.get("metadata") or {}).get("name"))
                         not in replaced] + setup
        # Server-side apply: the CRDs are too big for client-side apply's annotation.
        for what, objs in (("install", rest), ("notifications", notifications),
                           ("controller", controller)):
            if objs:
                with timing.span("apply", cluster=cluster.key, ref=what, objects=len(objs)):
                    k.apply(objs, server_side=True, namespace=NAMESPACE, timeout=300)

    def wait_ready(self, cluster: ClusterHandle, ctx: ComponentContext) -> None:
        cluster.kubectl.rollout_status(f"deployment/{DEPLOYMENT}", namespace=NAMESPACE, timeout=300)
