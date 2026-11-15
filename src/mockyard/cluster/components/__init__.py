"""Cluster components installed after a cluster is Ready (Argo Rollouts, Istio, ...)."""

from mockyard.cluster.components.argo_rollouts import ArgoRollouts
from mockyard.cluster.components.base import (
    ROLE_DEFAULTS,
    Component,
    ComponentContext,
    Registry,
    order,
)
from mockyard.cluster.components.istio import Istio
from mockyard.cluster.components.jenkins import JenkinsComponent


def default_registry() -> Registry:
    """All built-in components."""
    from mockyard.cluster.emulators import Emulators

    return Registry([ArgoRollouts(), Istio(), Emulators(), JenkinsComponent()])


__all__ = [
    "ROLE_DEFAULTS",
    "ArgoRollouts",
    "Component",
    "ComponentContext",
    "Istio",
    "JenkinsComponent",
    "Registry",
    "default_registry",
    "order",
]
