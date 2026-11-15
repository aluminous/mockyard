"""`mockyard reload <workload>`: run the current local build of a workload's image.

For every container of the workload whose image is a declared local image (by its `ref`, or
already pinned by an earlier reload as `<name>@sha256:...`), the registry proxy is asked for
the manifest digest of what the local store holds now (a HEAD request from the node, the same
path a pull takes; a new build is exported at that moment). When a digest differs from what
the container runs, the workload's image is set to `<name>@<digest>`, which rolls it out
whatever its `imagePullPolicy`; when nothing changed, the workload is restarted. Then it waits
until the rollout is complete.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from mockyard.cluster.mirror import image_name, normalize_image
from mockyard.core.errors import MockyardError

KINDS = {"deployment": "deployment", "deploy": "deployment", "deployments": "deployment",
         "statefulset": "statefulset", "sts": "statefulset", "statefulsets": "statefulset",
         "daemonset": "daemonset", "ds": "daemonset", "daemonsets": "daemonset"}


def parse_workload(text: str, kind: str | None = None) -> tuple[str, str]:
    """`app`, `deployment/app`, `sts/db` -> (kind, name)."""
    if "/" in text:
        k, _, name = text.partition("/")
    else:
        k, name = kind or "deployment", text
    canon = KINDS.get(k.lower())
    if canon is None or not name:
        raise MockyardError(f"cannot reload {text!r}: give a Deployment, StatefulSet or "
                            "DaemonSet as <name> or <kind>/<name>")
    return canon, name


@dataclass(frozen=True)
class Target:
    container: str
    current: str
    """The image the workload names now."""
    ref: str
    """The declared local image (`name:tag`, normalized)."""
    source: str
    """Its local name in the runtime's store."""
    init: bool = False


@dataclass
class ReloadPlan:
    kind: str
    name: str
    namespace: str
    targets: list[Target]
    others: list[str] = field(default_factory=list)
    """Images of the workload that are not local images (left as they are)."""


def containers(obj: Mapping[str, Any]) -> list[tuple[str, str, bool]]:
    spec = ((obj.get("spec") or {}).get("template") or {}).get("spec") or {}
    return ([(c.get("name", ""), c.get("image", ""), True)
             for c in spec.get("initContainers") or []]
            + [(c.get("name", ""), c.get("image", ""), False)
               for c in spec.get("containers") or []])


def plan_reload(obj: Mapping[str, Any], local: Mapping[str, str], *, kind: str, name: str,
                namespace: str) -> ReloadPlan:
    """Which containers run a declared local image. `local`: normalized `ref` -> source."""
    by_name: dict[str, list[str]] = {}
    for ref in local:
        by_name.setdefault(image_name(ref), []).append(ref)
    targets: list[Target] = []
    others: list[str] = []
    for cname, image, init in containers(obj):
        norm = normalize_image(image) if image else ""
        ref = norm if norm in local else None
        if ref is None and "@" in norm and len(by_name.get(image_name(norm), [])) == 1:
            ref = by_name[image_name(norm)][0]  # pinned by an earlier reload
        if ref is None:
            others.append(image)
            continue
        targets.append(Target(cname, image, ref, local[ref], init))
    if not targets:
        declared = ", ".join(sorted(local)) or "none"
        raise MockyardError(
            f"{kind}/{name} in namespace {namespace} uses no declared local image (its images: "
            f"{', '.join(others) or 'none'}; local images: {declared})",
            hint="declare the image under images: in mockyard.yaml, e.g. "
            "`{ref: <image as in the pod spec>, local: true}`, then `mockyard up`",
        )
    return ReloadPlan(kind, name, namespace, targets, others)


def pinned(ref: str, digest: str) -> str:
    """`<name>@<digest>` for a declared `name:tag`."""
    return f"{image_name(ref)}@{digest}"


def set_image_args(plan: ReloadPlan, digests: Mapping[str, str]) -> list[str]:
    """`container=image` pairs for `kubectl set image`, only for containers that change."""
    out = []
    for t in plan.targets:
        want = pinned(t.ref, digests[t.ref])
        if normalize_image(t.current) != normalize_image(want):
            out.append(f"{t.container}={want}")
    return out


def manifest_head_command(proxy_url: str, ref: str) -> list[str]:
    """curl in a node: HEAD the proxy's manifest of `ref` (prints the response headers)."""
    host, _, repo_tag = ref.partition("/")
    repo, _, tag = repo_tag.rpartition(":")
    accept = ("application/vnd.oci.image.manifest.v1+json, "
              "application/vnd.oci.image.index.v1+json")
    return ["curl", "-sS", "-I", "--max-time", "600", "-H", f"Accept: {accept}",
            f"{proxy_url}/v2/{repo}/manifests/{tag}?ns={host}"]


def parse_head(output: str) -> tuple[int, str | None]:
    status, digest = 0, None
    for line in output.splitlines():
        if line.startswith("HTTP/"):
            parts = line.split()
            status = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
        elif line.lower().startswith("docker-content-digest:"):
            digest = line.split(":", 1)[1].strip()
    return status, digest


def describe(plan: ReloadPlan, digests: Mapping[str, str], changed: Sequence[str]) -> list[str]:
    lines = []
    changed_names = {c.split("=", 1)[0] for c in changed}
    for t in plan.targets:
        state = "new build" if t.container in changed_names else "unchanged"
        lines.append(f"{t.container}: {t.ref} ({t.source}) -> {digests[t.ref][:19]}... "
                     f"[{state}]")
    return lines
