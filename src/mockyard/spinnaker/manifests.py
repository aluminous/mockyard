"""What Clouddriver 7.3.3 does to manifests before ``kubectl apply``.

From the applied-object recordings (``reference/run1-objects-*.yaml``,
``variants/configmap-versioning/*-objects.yaml``, ``variants/namespace-override``):

* every object: labels ``app.kubernetes.io/managed-by: spinnaker`` and
  ``app.kubernetes.io/name: <moniker app>`` (the latter only if absent); annotations
  ``artifact.spinnaker.io/{location,name,type,version}`` and
  ``moniker.spinnaker.io/{application,cluster}`` (cluster = ``<kind> <name>``);
* pod templates of workloads get the same labels and annotations (the parent's type);
* ConfigMaps and Secrets are versioned: ``<name>-v000``, label and annotation
  ``moniker.spinnaker.io/sequence``, ``artifact.spinnaker.io/version: v000``; unchanged
  content reuses the existing version, changed content takes the next one;
  ``strategy.spinnaker.io/versioned: "false"`` keeps the plain name;
* references in workloads to versioned ConfigMaps/Secrets of the same deploy are rewritten
  (``configMapKeyRef``, ``secretKeyRef``, ``envFrom``, volumes);
* ``namespaceOverride`` replaces the namespace everywhere, incl. the location annotation;
* deploy order: ConfigMaps, Secrets and Services before workloads and custom resources,
  input order otherwise (``Deploy order is: ...`` in ``kato.tasks[].history``).
"""

from __future__ import annotations

import base64
import copy
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

CORE_GROUPS = {"", "apps", "batch", "extensions", "networking.k8s.io", "policy",
               "rbac.authorization.k8s.io", "autoscaling", "storage.k8s.io",
               "apiextensions.k8s.io", "admissionregistration.k8s.io", "apiregistration.k8s.io",
               "scheduling.k8s.io", "coordination.k8s.io", "certificates.k8s.io",
               "discovery.k8s.io", "node.k8s.io"}
"""Groups whose kinds Clouddriver names in lowerCamel (``configMap``); others are
``<Kind>.<group>`` (``Rollout.argoproj.io``)."""

CLUSTER_SCOPED = {"Namespace", "ClusterRole", "ClusterRoleBinding", "CustomResourceDefinition",
                  "PersistentVolume", "StorageClass", "PriorityClass", "APIService",
                  "MutatingWebhookConfiguration", "ValidatingWebhookConfiguration",
                  "PodSecurityPolicy", "IngressClass", "RuntimeClass", "CSIDriver"}

VERSIONED = {"ConfigMap", "Secret", "Pod"}
"""Kinds Clouddriver versions (``-v000``) by default. Pods: stages/find-artifacts-from-
resource/static-and-dynamic deployed ``pod golden-found-image-v000``."""
WORKLOADS = {"Deployment", "ReplicaSet", "StatefulSet", "DaemonSet", "Job", "Rollout", "Pod"}
EARLY = {"Namespace": 0, "Role": 5, "ClusterRole": 5, "RoleBinding": 10,
         "ClusterRoleBinding": 10, "CustomResourceDefinition": 20,
         "ServiceAccount": 40, "PersistentVolumeClaim": 40, "PersistentVolume": 40,
         "StorageClass": 40, "ConfigMap": 50, "Secret": 50, "Service": 70, "Ingress": 70,
         "NetworkPolicy": 70, "Deployment": 100, "ReplicaSet": 100, "StatefulSet": 100,
         "DaemonSet": 100, "Job": 100, "CronJob": 100, "Pod": 100}
"""Clouddriver's deploy priorities (lower first; other kinds, custom resources included,
last). The relative order ConfigMap < Service < Deployment is recorded twice: the deploy
order and the number and order of comparator calls ("Finding deployer for ..." pairs) of
stages/patch-manifest/strategies ("Deploy base": deployment, service, configMap, configMap
-> 5 comparisons); reference/run1-final.json for Service before custom resources. The
numbers themselves are Clouddriver's ``DeployPriority`` values (assumed)."""


def group_of(api_version: str) -> str:
    return api_version.split("/", 1)[0] if "/" in api_version else ""


def spinnaker_kind(manifest: Mapping[str, Any]) -> str:
    """``Service`` -> ``service``; ``Rollout`` (argoproj.io) -> ``Rollout.argoproj.io``."""
    kind = str(manifest.get("kind") or "")
    group = group_of(str(manifest.get("apiVersion") or ""))
    if group in CORE_GROUPS:
        return kind[:1].lower() + kind[1:]
    return f"{kind}.{group}"


def manifest_name(manifest: Mapping[str, Any]) -> str:
    """``service golden-app-stable`` (``<spinnaker kind> <name>``)."""
    return f"{spinnaker_kind(manifest)} {(manifest.get('metadata') or {}).get('name')}"


def is_versioned(manifest: Mapping[str, Any]) -> bool:
    if manifest.get("kind") not in VERSIONED:
        return False
    ann = (manifest.get("metadata") or {}).get("annotations") or {}
    return str(ann.get("strategy.spinnaker.io/versioned", "true")).lower() != "false"


def payload(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """The content compared to decide whether a versioned object changed."""
    out: dict[str, Any] = {"kind": manifest.get("kind")}
    if manifest.get("kind") not in ("ConfigMap", "Secret"):
        out["spec"] = copy.deepcopy(manifest.get("spec"))  # Pods: the spec decides (assumed)
        return out
    data = dict(manifest.get("data") or {})
    for key, value in (manifest.get("stringData") or {}).items():
        data[key] = base64.b64encode(str(value).encode()).decode()
    if manifest.get("kind") == "Secret":
        out["type"] = manifest.get("type") or "Opaque"
    out["data"] = {k: str(v) for k, v in data.items()}
    out["binaryData"] = dict(manifest.get("binaryData") or {})
    return out


def sequence_of(obj: Mapping[str, Any]) -> int | None:
    labels = (obj.get("metadata") or {}).get("labels") or {}
    value = labels.get("moniker.spinnaker.io/sequence")
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


@dataclass
class Prepared:
    manifest: dict[str, Any]
    base_name: str
    kind: str
    version: str
    namespace: str
    original: dict[str, Any] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return str(self.manifest["metadata"]["name"])

    def created_artifact(self, account: str) -> dict[str, Any]:
        return {"customKind": False, "reference": self.name, "metadata": {"account": account},
                "name": self.base_name, "location": self.namespace,
                "type": f"kubernetes/{self.kind}", "version": self.version}


def _add(meta: dict[str, Any], key: str, values: Mapping[str, str], *,
         only_absent: tuple[str, ...] = ()) -> None:
    target = dict(meta.get(key) or {})
    for k, v in values.items():
        if k in only_absent and k in target:
            continue
        target[k] = v
    meta[key] = target


def annotate(manifest: dict[str, Any], *, app: str, kind: str, base_name: str, namespace: str,
             version: str, sequence: int | None) -> None:
    meta = manifest.setdefault("metadata", {})
    annotations = {
        "artifact.spinnaker.io/location": namespace,
        "artifact.spinnaker.io/name": base_name,
        "artifact.spinnaker.io/type": f"kubernetes/{kind}",
        "artifact.spinnaker.io/version": version,
        "moniker.spinnaker.io/application": app,
        "moniker.spinnaker.io/cluster": f"{kind} {base_name}",
    }
    labels = {"app.kubernetes.io/managed-by": "spinnaker", "app.kubernetes.io/name": app}
    if sequence is not None:
        annotations["moniker.spinnaker.io/sequence"] = str(sequence)
        labels["moniker.spinnaker.io/sequence"] = str(sequence)
    _add(meta, "annotations", annotations)
    _add(meta, "labels", labels, only_absent=("app.kubernetes.io/name",))
    template = pod_template(manifest)
    if template is not None:
        tmeta = template.setdefault("metadata", {})
        _add(tmeta, "annotations", {k: v for k, v in annotations.items()
                                    if k != "moniker.spinnaker.io/sequence"})
        _add(tmeta, "labels", {"app.kubernetes.io/managed-by": "spinnaker",
                               "app.kubernetes.io/name": app},
             only_absent=("app.kubernetes.io/name",))


def pod_template(manifest: Mapping[str, Any]) -> dict[str, Any] | None:
    spec = manifest.get("spec")
    if not isinstance(spec, dict):
        return None
    if manifest.get("kind") == "CronJob":
        job = (spec.get("jobTemplate") or {}).get("spec") or {}
        tmpl = job.get("template")
        return tmpl if isinstance(tmpl, dict) else None
    tmpl = spec.get("template")
    if manifest.get("kind") in WORKLOADS | {"CronJob"} and isinstance(tmpl, dict):
        return tmpl
    if isinstance(tmpl, dict) and isinstance(tmpl.get("spec"), dict) and \
            "containers" in tmpl["spec"]:
        return tmpl
    return None


def rewrite_references(manifest: dict[str, Any], renames: Mapping[tuple[str, str], str]) -> None:
    """Replace ConfigMap/Secret names in a pod spec: ``renames[(kind, old)] = new``."""
    template = pod_template(manifest)
    spec = (template or {}).get("spec") if template else None
    if manifest.get("kind") == "Pod":
        spec = manifest.get("spec")
    if not isinstance(spec, dict):
        return

    def swap(kind: str, holder: Any, key: str = "name") -> None:
        if isinstance(holder, dict) and holder.get(key) is not None:
            new = renames.get((kind, str(holder[key])))
            if new:
                holder[key] = new

    for group in ("containers", "initContainers"):
        for container in spec.get(group) or []:
            for env in container.get("env") or []:
                ref = (env.get("valueFrom") or {}) if isinstance(env, dict) else {}
                swap("ConfigMap", ref.get("configMapKeyRef"))
                swap("Secret", ref.get("secretKeyRef"))
            for src in container.get("envFrom") or []:
                if isinstance(src, dict):
                    swap("ConfigMap", src.get("configMapRef"))
                    swap("Secret", src.get("secretRef"))
    for vol in spec.get("volumes") or []:
        if not isinstance(vol, dict):
            continue
        swap("ConfigMap", vol.get("configMap"))
        swap("Secret", vol.get("secret"), "secretName")
        for src in (vol.get("projected") or {}).get("sources") or []:
            if isinstance(src, dict):
                swap("ConfigMap", src.get("configMap"))
                swap("Secret", src.get("secret"))


def java_list_sort(items: list[Any], cmp: Callable[[Any, Any], int]) -> list[Any]:
    """``java.util.List.sort`` (TimSort) for fewer than 32 elements: a run count plus binary
    insertion, so the comparator is called in Java's order (Clouddriver logs a "Finding
    deployer" line per comparator lookup; the recorded history matches this sequence)."""
    a = list(items)
    n = len(a)
    if n < 2:
        return a
    if n >= 32:
        import functools

        return sorted(a, key=functools.cmp_to_key(cmp))
    run_hi = 2
    if cmp(a[1], a[0]) < 0:
        while run_hi < n and cmp(a[run_hi], a[run_hi - 1]) < 0:
            run_hi += 1
        a[0:run_hi] = list(reversed(a[0:run_hi]))
    else:
        while run_hi < n and cmp(a[run_hi], a[run_hi - 1]) >= 0:
            run_hi += 1
    for start in range(run_hi, n):
        pivot = a[start]
        left, right = 0, start
        while left < right:
            mid = (left + right) >> 1
            if cmp(pivot, a[mid]) < 0:
                right = mid
            else:
                left = mid + 1
        a.insert(left, a.pop(start))
    return a


def priority(item: Prepared) -> int:
    return EARLY.get(str(item.manifest.get("kind")), 1000)


class _Recorder(dict):  # type: ignore[type-arg]
    """A ``renames`` mapping that records every lookup and renames nothing."""

    def __init__(self) -> None:
        super().__init__()
        self.seen: set[tuple[str, str]] = set()

    def get(self, key: Any, default: Any = None) -> Any:
        self.seen.add(key)
        return None


def referenced_names(manifest: dict[str, Any]) -> set[tuple[str, str]]:
    """``(kind, name)`` of every ConfigMap/Secret a workload's pod spec references."""
    recorder = _Recorder()
    rewrite_references(copy.deepcopy(manifest), recorder)
    return recorder.seen


def deploy_order(items: list[Prepared], log: Callable[[str], None] | None = None
                 ) -> list[Prepared]:
    def cmp(x: Prepared, y: Prepared) -> int:
        if log is not None:
            log(f"Finding deployer for {x.kind}...")
            log(f"Finding deployer for {y.kind}...")
        return priority(x) - priority(y)

    return java_list_sort(items, cmp)


def target_namespace(manifest: Mapping[str, Any], override: str | None,
                     default: str) -> str:
    if manifest.get("kind") in CLUSTER_SCOPED:
        return ""
    if override:
        return override
    return str((manifest.get("metadata") or {}).get("namespace") or default)


def prepare(manifests: list[dict[str, Any]], *, app: str, override: str | None,
            default_namespace: str,
            existing: Mapping[tuple[str, str, str], list[dict[str, Any]]]) -> list[Prepared]:
    """Apply namespace override, versioning, references and annotations.

    ``existing[(namespace, kind, base_name)]`` lists the versioned objects already in the
    cluster (any order); used to reuse or bump the version."""
    prepared: list[Prepared] = []
    renames: dict[tuple[str, str], str] = {}
    for raw in manifests:
        manifest = copy.deepcopy(raw)
        meta = manifest.setdefault("metadata", {})
        base = str(meta.get("name") or "")
        ns = target_namespace(manifest, override, default_namespace)
        if ns:
            meta["namespace"] = ns
        kind = spinnaker_kind(manifest)
        version, sequence = "", None
        if is_versioned(manifest):
            found = existing.get((ns, str(manifest.get("kind")), base)) or []
            current = payload(manifest)
            best: tuple[int, dict[str, Any]] | None = None
            for obj in found:
                seq = sequence_of(obj)
                if seq is not None and (best is None or seq > best[0]):
                    best = (seq, obj)
            if best is not None and payload(best[1]) == current:
                sequence = best[0]
            else:
                sequence = 0 if best is None else best[0] + 1
            version = f"v{sequence:03d}"
            meta["name"] = f"{base}-{version}"
            renames[(str(manifest["kind"]), base)] = meta["name"]
        prepared.append(Prepared(manifest, base, kind, version, ns, raw))
    for item in prepared:
        rewrite_references(item.manifest, renames)
        seq = None
        if item.version:
            seq = int(item.version[1:])
        annotate(item.manifest, app=app, kind=item.kind, base_name=item.base_name,
                 namespace=item.namespace, version=item.version, sequence=seq)
    return prepared


def to_floats(value: Any) -> Any:
    """Clouddriver returns live objects through Gson: every number is a double
    (``"generation": 1.0``, ``"port": 80.0`` in ``outputs.manifests``)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return float(value)
    if isinstance(value, dict):
        return {k: to_floats(v) for k, v in value.items()}
    if isinstance(value, list):
        return [to_floats(v) for v in value]
    return value
