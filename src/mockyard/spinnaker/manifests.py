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
            # ResourceVersioner.getVersion: any existing version with the same content is
            # reused (features/expected-artifacts/use-prior-artifact/run-1: v000 reused
            # although v001 existed), else the latest + 1.
            same = sorted(seq for obj in found if (seq := sequence_of(obj)) is not None
                          and payload(obj) == current)
            if same:
                sequence = same[0]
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


# ------------------------------------------------------------- artifact replacement
#
# Clouddriver 7.3.3 ``KubernetesDeployManifestOperation``: before annotating, each manifest's
# handler swaps in the stage's artifacts (optional ones first, then required ones, so a
# required artifact wins) with its ``Replacer``s (``kubernetes/artifact/Replacer.java``);
# required artifacts that no replacer bound fail the operation. The replacers per kind come
# from the handlers: Deployment, DaemonSet, ReplicaSet, StatefulSet, Job and CronJob carry the
# docker image and ConfigMap/Secret replacers; Pod only ``$.spec.containers[?].image``; a
# HorizontalPodAutoscaler its ``scaleTargetRef``; every other kind (Service, ConfigMap,
# ``Rollout`` and other custom resources: ``KubernetesUnregisteredCustomResourceHandler``)
# none: a docker/image artifact is never swapped into a Rollout.

TEMPLATE_WORKLOADS = frozenset({"Deployment", "DaemonSet", "ReplicaSet", "StatefulSet", "Job",
                                "CronJob"})


def docker_name(reference: str) -> str:
    """``Replacer.DOCKER_IMAGE.nameFromReference``: cut at ``@`` (digest), else at the last
    ``:`` (a tag, or a registry port: Clouddriver does not tell them apart)."""
    if "@" in reference:
        return reference[:reference.index("@")]
    if ":" in reference:
        return reference[:reference.rindex(":")]
    return reference


def _same(reference: str) -> str:
    return reference


def _template_specs(node: Any) -> list[dict[str, Any]]:
    """``$..spec.template.spec``: every pod spec under a ``spec.template`` at any depth."""
    out: list[dict[str, Any]] = []

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            spec = value.get("spec")
            if isinstance(spec, dict) and isinstance(spec.get("template"), dict) and \
                    isinstance(spec["template"].get("spec"), dict):
                if not any(s is spec["template"]["spec"] for s in out):
                    out.append(spec["template"]["spec"])
            for v in value.values():
                walk(v)
        elif isinstance(value, list):
            for v in value:
                walk(v)

    walk(node)
    return out


Slot = tuple[str, dict[str, Any], str, Callable[[str], str]]


def _slots(manifest: dict[str, Any], kind: str) -> list[Slot]:
    """(artifact type, holder dict, key, nameFromReference) for every replaceable field."""
    slots: list[Slot] = []

    def add(atype: str, holder: Any, key: str, name: Callable[[str], str] = _same) -> None:
        if isinstance(holder, dict) and isinstance(holder.get(key), str):
            slots.append((atype, holder, key, name))

    if kind == "Pod":
        for c in (manifest.get("spec") or {}).get("containers") or []:
            add("docker/image", c, "image")
        return slots
    if kind == "HorizontalPodAutoscaler":
        target = (manifest.get("spec") or {}).get("scaleTargetRef") or {}
        kind_of = str(target.get("kind") or "")
        if kind_of in ("Deployment", "deployment"):
            add("kubernetes/deployment", target, "name")
        elif kind_of in ("ReplicaSet", "replicaSet"):
            add("kubernetes/replicaSet", target, "name")
        return slots
    if kind not in TEMPLATE_WORKLOADS:
        return slots
    for pod in _template_specs(manifest):
        containers = [c for key in ("containers", "initContainers")
                      for c in pod.get(key) or [] if isinstance(c, dict)]
        for c in containers:
            add("docker/image", c, "image", docker_name)
        for vol in pod.get("volumes") or []:
            if not isinstance(vol, dict):
                continue
            add("kubernetes/configMap", vol.get("configMap"), "name")
            add("kubernetes/secret", vol.get("secret"), "secretName")
            for src in (vol.get("projected") or {}).get("sources") or []:
                if isinstance(src, dict):
                    add("kubernetes/configMap", src.get("configMap"), "name")
                    add("kubernetes/secret", src.get("secret"), "name")
        for c in containers:
            for env in c.get("env") or []:
                ref = (env.get("valueFrom") or {}) if isinstance(env, dict) else {}
                add("kubernetes/configMap", ref.get("configMapKeyRef"), "name")
                add("kubernetes/secret", ref.get("secretKeyRef"), "name")
            for env in c.get("envFrom") or []:
                if isinstance(env, dict):
                    add("kubernetes/configMap", env.get("configMapRef"), "name")
                    add("kubernetes/secret", env.get("secretRef"), "name")
    return slots


def replace_artifacts(manifest: Mapping[str, Any], artifacts: list[Mapping[str, Any]],
                      namespace: str, account: str
                      ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """``ArtifactReplacer.replaceAll``: the manifest with swapped values and the artifacts
    that were bound. ``kubernetes/*`` artifacts only apply in their own namespace
    (``location``) and account (``metadata.account``, when set)."""
    out = copy.deepcopy(dict(manifest))
    usable = []
    for a in artifacts:
        atype = str(a.get("type") or "")
        if not atype:
            continue
        if atype.startswith("kubernetes/"):
            acct = str((a.get("metadata") or {}).get("account") or "")
            if str(a.get("location") or "") != namespace or (acct and acct != account):
                continue
        usable.append(a)
    bound: list[dict[str, Any]] = []
    slots = _slots(out, str(out.get("kind") or ""))
    for a in usable:
        hit = False
        for atype, holder, key, name in slots:
            if atype == a.get("type") and name(str(holder[key])) == a.get("name"):
                holder[key] = a.get("reference")
                hit = True
        if hit and dict(a) not in bound:
            bound.append(dict(a))
    return out, bound


def artifact_key(artifact: Mapping[str, Any]) -> str:
    """Clouddriver's ``ArtifactKey.toString()`` (Lombok)."""
    def v(key: str) -> str:
        value = artifact.get(key)
        return "null" if value is None else str(value)

    return (f"ArtifactKey(type={v('type')}, name={v('name')}, version={v('version')}, "
            f"location={v('location')}, reference={v('reference')})")


def _key_tuple(a: Mapping[str, Any]) -> tuple[Any, ...]:
    return tuple(a.get(k) for k in ("type", "name", "version", "location", "reference"))


def unbound_required(required: list[Mapping[str, Any]], bound: list[Mapping[str, Any]]
                     ) -> str | None:
    """The operation's failure when a required artifact was bound nowhere."""
    done = {_key_tuple(b) for b in bound}
    missing: list[str] = []
    for r in required:
        if _key_tuple(r) not in done and artifact_key(r) not in missing:
            missing.append(artifact_key(r))
    if not missing:
        return None
    return ("The following required artifacts could not be bound: '[" + ", ".join(missing)
            + "]'. Check that the Docker image name above matches the name used in the image "
            "field of your manifest. Failing the stage as this is likely a configuration "
            "error.")
