"""`target_setup`: manifest files applied to every target cluster, rendered per cluster.

Variables use `${name}` (Go templates such as Argo notification templates use `{{ }}`, so they
pass through untouched); `$$` is a literal `$`. Unknown variables are errors naming file and line.

    ${cluster}             this cluster's key (e.g. target-a)
    ${cluster_name}        its Kind cluster name (my-<env>-target-a)
    ${node}                its node / runtime DNS name
    ${hub_cluster}         the hub's key
    ${hub_node}            the hub node's runtime DNS name
    ${expose.<name>.url}   http://<first hostname or hub node>:<node_port>
    ${expose.<name>.host}  the host part of that URL
    ${expose.<name>.port}  the NodePort

The hub SNATs NodePort traffic, so a receiver cannot tell clusters apart by source address: put
`${cluster}` in a URL path or header.

Applying is idempotent (server-side apply). On `up` the Argo Rollouts component already applied
the notification ConfigMap and Secret from these files before its controller first started, so
nothing changes here. If such an object's data changed later (a `wire` after editing the file),
the controller is restarted so the new configuration is in effect before `wire` returns,
whatever the Rollouts version's reload behaviour.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml

from mockyard.cluster.components.argo_rollouts import (
    DEPLOYMENT,
    NAMESPACE,
    NOTIFICATION_CONFIGMAP,
    NOTIFICATION_SECRET,
)
from mockyard.cluster.kubectl import Kubectl
from mockyard.core import timing
from mockyard.core.errors import MockyardError

_VAR_RE = re.compile(r"\$\$|\$\{([^}]*)\}")
_WATCHED = {("ConfigMap", NOTIFICATION_CONFIGMAP), ("Secret", NOTIFICATION_SECRET)}


def render(text: str, variables: Mapping[str, str], source: str) -> str:
    out = []
    for lineno, line in enumerate(text.splitlines(keepends=True), start=1):

        def sub(m: re.Match[str], lineno: int = lineno) -> str:
            if m.group(0) == "$$":
                return "$"
            name = m.group(1).strip()
            if name not in variables:
                known = ", ".join(sorted(variables))
                raise MockyardError(
                    f"{source}:{lineno}: unknown variable ${{{name}}}",
                    hint=f"known variables: {known}; write $$ for a literal $",
                )
            return variables[name]

        out.append(_VAR_RE.sub(sub, line))
    return "".join(out)


def parse_manifests(text: str, source: str) -> list[dict[str, Any]]:
    try:
        docs = [d for d in yaml.safe_load_all(text) if d is not None]
    except yaml.YAMLError as e:
        raise MockyardError(f"{source}: not valid YAML after rendering: {e}") from None
    for i, d in enumerate(docs):
        if not isinstance(d, dict) or "kind" not in d or "apiVersion" not in d:
            raise MockyardError(f"{source}: document {i + 1} is not a Kubernetes object")
    return docs


def render_files(paths: Sequence[Path], variables: Mapping[str, str]) -> list[dict[str, Any]]:
    manifests: list[dict[str, Any]] = []
    for p in paths:
        manifests += parse_manifests(render(p.read_text(), variables, str(p)), str(p))
    return manifests


def configmap_from_files(name: str, namespace: str, files: Mapping[str, Path]) -> dict[str, Any]:
    """A ConfigMap whose data are the files' contents, unrendered (they may contain `${...}`
    of their own, such as Spinnaker pipeline expressions)."""
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": name, "namespace": namespace},
        "data": {key: path.read_text() for key, path in files.items()},
    }


def render_hub_setup(items: Sequence[Any], variables: Mapping[str, str]) -> list[dict[str, Any]]:
    """`hub_setup` items (SetupItem) as manifests: files rendered, ConfigMaps built raw."""
    out: list[dict[str, Any]] = []
    for item in items:
        if item.path is not None:
            out += render_files([item.path], variables)
        else:
            cm = item.configmap
            out.append(configmap_from_files(cm.name, cm.namespace, cm.files))
    return out


def wait_workloads(k: Kubectl, manifests: Sequence[dict[str, Any]], timeout: float = 300) -> None:
    """Wait for every Deployment/StatefulSet/DaemonSet in `manifests` to finish rolling out."""
    for m in manifests:
        if m["kind"] in ("Deployment", "StatefulSet", "DaemonSet"):
            ns = m["metadata"].get("namespace", "default")
            ref = f"{m['kind'].lower()}/{m['metadata']['name']}"
            with timing.span("rollout", workload=f"{ns}/{ref}"):
                k.rollout_status(ref, namespace=ns, timeout=timeout)


def _versions(k: Kubectl, objs: Sequence[dict[str, Any]]) -> dict[tuple[str, str, str], str]:
    """What the controller reads of each object (its `data`), or "" when it does not exist.

    Content, not `resourceVersion`: the objects are usually in place already (the Rollouts
    component applies them before the controller starts), and an unchanged server-side apply
    must not count as a change on any Kubernetes version."""
    out = {}
    for o in objs:
        ns = o["metadata"].get("namespace", "default")
        cur = k.get_optional(o["kind"].lower(), o["metadata"]["name"], namespace=ns)
        out[(o["kind"], ns, o["metadata"]["name"])] = "" if cur is None else json.dumps(
            [cur.get("data") or {}, cur.get("binaryData") or {}], sort_keys=True)
    return out


def apply_setup(k: Kubectl, manifests: Sequence[dict[str, Any]]) -> bool:
    """Apply rendered manifests; returns True if the Rollouts controller was restarted."""
    if not manifests:
        return False
    watched = [m for m in manifests if (m["kind"], m["metadata"].get("name")) in _WATCHED]
    before = _versions(k, watched)
    k.apply(list(manifests), server_side=True)
    if not watched or _versions(k, watched) == before:
        return False
    if k.get_optional("deployment", DEPLOYMENT, namespace=NAMESPACE) is None:
        return False
    with timing.span("rollouts controller restart"):
        k.run("rollout", "restart", f"deployment/{DEPLOYMENT}", "-n", NAMESPACE)
        k.rollout_status(f"deployment/{DEPLOYMENT}", namespace=NAMESPACE, timeout=300)
    return True
