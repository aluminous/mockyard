"""Hub Services exposed to the other clusters on fixed NodePorts.

A NodePort cannot point at another Service, and Mockyard never edits the owner's Service. So for
each `expose` entry Mockyard creates its own Service `<name>-nodeport` in the same namespace,
type NodePort, whose selector and target port are copied from the named Service at wiring time.
If that Service does not exist yet (the workload is deployed after `up`), the alias is reported
as pending and created by the next `mockyard wire` (or `up`). Status flags an alias as stale when
the source Service's selector or target port changed since.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from mockyard.cluster.kubectl import Kubectl, namespace_manifest
from mockyard.cluster.topology import ExposeSpec
from mockyard.core.naming import MANAGED_BY, MANAGED_BY_LABEL

EXPOSE_LABEL = "mockyard.dev/expose"
SOURCE_ANNOTATION = "mockyard.dev/source-service"
ExposeState = Literal["ready", "pending", "stale"]


class ExposeProblem(ValueError):
    """The source Service cannot be aliased (no selector, no matching port)."""


@dataclass(frozen=True)
class ExposeResult:
    name: str
    namespace: str
    node_port: int
    state: ExposeState
    detail: str


def build_alias(spec: ExposeSpec, source: dict[str, Any]) -> dict[str, Any]:
    """The NodePort Service manifest aliasing `source` (a Service object as JSON)."""
    src_spec = source.get("spec") or {}
    selector = src_spec.get("selector") or {}
    if not selector:
        raise ExposeProblem(
            f"Service {spec.namespace}/{spec.service} has no selector; only selector-based "
            "Services can be exposed"
        )
    ports = src_spec.get("ports") or []
    match = next((p for p in ports if p.get("port") == spec.port), None)
    if match is None:
        have = ", ".join(str(p.get("port")) for p in ports) or "none"
        raise ExposeProblem(
            f"Service {spec.namespace}/{spec.service} has no port {spec.port} (ports: {have})"
        )
    return {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {
            "name": spec.alias_name,
            "namespace": spec.namespace,
            "labels": {MANAGED_BY_LABEL: MANAGED_BY, EXPOSE_LABEL: spec.name},
            "annotations": {SOURCE_ANNOTATION: spec.service},
        },
        "spec": {
            "type": "NodePort",
            "selector": dict(selector),
            "ports": [
                {
                    "name": "exposed",
                    "protocol": match.get("protocol", "TCP"),
                    "port": spec.port,
                    "targetPort": match.get("targetPort", spec.port),
                    "nodePort": spec.node_port,
                }
            ],
        },
    }


def _same(alias: dict[str, Any], desired: dict[str, Any]) -> bool:
    a, d = alias.get("spec") or {}, desired["spec"]
    ap = (a.get("ports") or [{}])[0]
    dp = d["ports"][0]
    return (
        a.get("type") == "NodePort"
        and (a.get("selector") or {}) == d["selector"]
        and ap.get("nodePort") == dp["nodePort"]
        and str(ap.get("targetPort")) == str(dp["targetPort"])
    )


def _result(spec: ExposeSpec, state: ExposeState, detail: str) -> ExposeResult:
    return ExposeResult(spec.name, spec.namespace, spec.node_port, state, detail)


def _desired(hub: Kubectl, spec: ExposeSpec) -> dict[str, Any] | ExposeResult:
    """The alias manifest, or a pending result explaining why there is none yet."""
    source = hub.get_optional("service", spec.service, namespace=spec.namespace)
    if source is None:
        return _result(
            spec,
            "pending",
            f"Service {spec.namespace}/{spec.service} not found; deploy it, then run "
            "`mockyard wire`",
        )
    try:
        return build_alias(spec, source)
    except ExposeProblem as e:
        return _result(spec, "pending", str(e))


def _ready(spec: ExposeSpec) -> ExposeResult:
    return _result(
        spec, "ready", f"{spec.namespace}/{spec.alias_name} -> {spec.service}:{spec.port}"
    )


def expose_state(hub: Kubectl, spec: ExposeSpec) -> ExposeResult:
    """Compare the alias in the hub with what the source Service implies (read-only)."""
    desired = _desired(hub, spec)
    if isinstance(desired, ExposeResult):
        return desired
    alias = hub.get_optional("service", spec.alias_name, namespace=spec.namespace)
    if alias is None:
        return _result(spec, "pending", f"alias {spec.alias_name} not created; run `mockyard wire`")
    if not _same(alias, desired):
        return _result(spec, "stale", f"{spec.service} changed since wiring; run `mockyard wire`")
    return _ready(spec)


def reconcile(hub: Kubectl, specs: Sequence[ExposeSpec]) -> list[ExposeResult]:
    """Create or update every alias whose source Service exists; prune aliases no longer listed."""
    namespaces = sorted({s.namespace for s in specs})
    if namespaces:
        hub.apply([namespace_manifest(ns) for ns in namespaces])
    results: list[ExposeResult] = []
    for spec in specs:
        desired = _desired(hub, spec)
        if isinstance(desired, ExposeResult):
            results.append(desired)
            continue
        hub.apply(desired)
        results.append(_ready(spec))
    _prune(hub, specs)
    return results


def _prune(hub: Kubectl, specs: Sequence[ExposeSpec]) -> None:
    wanted = {(s.namespace, s.alias_name) for s in specs}
    existing = hub.get_json(
        "services", "--all-namespaces", "-l", f"{MANAGED_BY_LABEL}={MANAGED_BY},{EXPOSE_LABEL}"
    )
    for item in existing.get("items", []):
        meta = item["metadata"]
        if (meta["namespace"], meta["name"]) not in wanted:
            hub.delete("service", meta["name"], namespace=meta["namespace"])
