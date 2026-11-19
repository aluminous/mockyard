"""Node registry configuration and the registry proxy's records (host side).

Every Kind node uses the environment's registry proxy (`my-<env>-registry`, package
`mockyard.registry_proxy`) as the mirror for every registry, with `server` pointing at the
proxy too, so a 404 never falls back to the real registry (docs/poc-findings/registry-proxy.md).

* **containerd 2.x (profile `modern`, Kind 0.31):** Kind's default `config_path` already reads
  `/etc/containerd/certs.d`; `_default/hosts.toml` covers every registry host.
* **containerd 1.6 (profile `legacy`, Kind 0.17):** `_default` is ignored, a `server`-only
  `hosts.toml` is silently rejected, and `config_path` must be patched in at create time while
  the node image's `registry.mirrors` block is removed. One directory per registry host is
  written (the inventory's hosts, the declared images' hosts and a fixed list of public
  registries); a host with no directory still goes upstream, which the canary pull at `up` and
  the egress rules cover.

Both get the same host folder `.mockyard/<env>/registry/certs.d`, mounted read-only at
`/etc/containerd/certs.d` (containerd reads `hosts.toml` on every pull: new directories need
no restart).
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mockyard.registry_proxy import CANARY_REPOSITORY, DEFAULT_PORT

NODE_CONFIG_VERSION = 1
"""Recorded in `env.json`; an environment recorded with a lower value was created before
the nodes were configured for the registry proxy and must be recreated."""
CERTS_PATH = "/etc/containerd/certs.d"
COMMON_REGISTRIES = (
    "docker.io", "quay.io", "ghcr.io", "gcr.io", "registry.k8s.io", "k8s.gcr.io",
    "public.ecr.aws", "mcr.microsoft.com", "registry.gitlab.com", "nvcr.io", "localhost",
)
"""Registry hosts every node gets a directory for (containerd 1.6 has no `_default`)."""
CONFIG_PATH_PATCH = (
    '[plugins."io.containerd.grpc.v1.cri".registry]\n'
    f'  config_path = "{CERTS_PATH}"\n'
)
REMOVE_MIRRORS_PATCH = (
    '[{"op": "remove", "path": "/plugins/io.containerd.grpc.v1.cri/registry/mirrors"}]'
)
UNDECLARED_HINT = "add it under images: in mockyard.yaml"
RECENT_SECONDS = 120.0
"""How long a refused request with no pod to attach it to stays a `status` failure."""


def proxy_name(env: str) -> str:
    return f"my-{env}-registry"


def proxy_url(env: str) -> str:
    return f"http://{proxy_name(env)}:{DEFAULT_PORT}"


def needs_config_patch(kind_version: str) -> bool:
    """Kind releases before 0.20 ship containerd 1.6 nodes with `config_path = ""` and a
    `registry.mirrors` block (the legacy profile's Kind 0.17)."""
    parts = [int(x) for x in re.findall(r"\d+", kind_version)[:2]] + [0, 0]
    return (parts[0], parts[1]) < (0, 20)


def hosts_toml(url: str) -> str:
    # `server` = the proxy: without it a 404 falls back to the real registry. The host tree is
    # required by containerd 1.6 (a `server`-only file is rejected, then it pulls upstream).
    return f'server = "{url}"\n[host."{url}"]\n  capabilities = ["pull", "resolve"]\n'


def write_certs_dir(path: Path, url: str, hosts: Iterable[str]) -> list[str]:
    """`_default` plus one directory per registry host, each with the same `hosts.toml`;
    directories of hosts no longer listed are removed. Returns the directory names."""
    names = sorted({"_default", *hosts})
    path.mkdir(parents=True, exist_ok=True)
    text = hosts_toml(url)
    for name in names:
        d = path / name
        d.mkdir(exist_ok=True)
        f = d / "hosts.toml"
        if not f.is_file() or f.read_text() != text:
            f.write_text(text)
    for d in path.iterdir():
        if d.is_dir() and d.name not in names:
            for f in d.iterdir():
                f.unlink()
            d.rmdir()
    return names


# -- image references ------------------------------------------------------------------------
def normalize_name(name: str) -> str:
    first, _, rest = name.partition("/")
    if not rest:
        return f"docker.io/library/{name}"
    if first == "docker.io" and "/" not in rest:
        return f"docker.io/library/{rest}"
    if "." in first or ":" in first or first == "localhost":
        return name
    return f"docker.io/{name}"


def normalize_image(ref: str) -> str:
    """A comparable form of any image reference: `<registry>/<repo>:<tag>`, or
    `<registry>/<repo>@<digest>` when it has a digest (what containerd asks for then)."""
    ref = ref.strip()
    rest, _, digest = ref.partition("@")
    last = rest.rsplit("/", 1)[-1]
    name, tag = (rest.rsplit(":", 1) if ":" in last else (rest, "latest"))
    name = normalize_name(name)
    return f"{name}@{digest}" if digest else f"{name}:{tag}"


def image_name(ref: str) -> str:
    """The normalized repository name of a reference (no tag, no digest)."""
    n = normalize_image(ref)
    return n.split("@", 1)[0] if "@" in n else n.rsplit(":", 1)[0]


def registry_host(ref: str) -> str:
    return image_name(ref).split("/", 1)[0]


def canary_ref(host: str, token: str) -> str:
    return f"{host}/{CANARY_REPOSITORY}:{token}"


# -- proxy config ----------------------------------------------------------------------------
@dataclass(frozen=True)
class LocalImage:
    ref: str
    """What the pods use (normalized `name:tag`)."""
    source: str
    """The local name in the runtime's store (`localhost/app:dev`)."""
    nodes: tuple[str, ...]
    """Node containers allowed to pull it."""


def proxy_config(*, cached: Mapping[str, str], declared: Iterable[str],
                 local: Sequence[LocalImage], nodes: Mapping[str, str],
                 runtime_api: str | None, keep: int = 3,
                 cached_nodes: Mapping[str, Sequence[str]] | None = None) -> dict[str, Any]:
    """The proxy's config document, with paths as the container sees them. `cached_nodes`:
    cached image -> the node containers allowed to pull it, for images that not every
    cluster runs (absent: every node)."""
    return {
        "schema": 1,
        "port": DEFAULT_PORT,
        "cache": "/cache/blobs",
        "store": "/registry/store",
        "log": "/registry/requests.jsonl",
        "runtime": ({"api": runtime_api, "socket": "/run/mockyard/runtime.sock"}
                    if runtime_api and local else None),
        "cached": dict(sorted(cached.items())),
        "cached_nodes": {r: sorted(n) for r, n in sorted((cached_nodes or {}).items())
                         if r in cached},
        "declared": sorted(set(declared) - set(cached)),
        "local": {i.ref: {"source": i.source, "nodes": list(i.nodes)} for i in local},
        "nodes": dict(sorted(nodes.items())),
        "keep": keep,
    }


# -- records ---------------------------------------------------------------------------------
def read_records(log: Path) -> list[dict[str, Any]]:
    """The proxy's records, oldest first (the rotated file, then the current one)."""
    out: list[dict[str, Any]] = []
    for p in (log.with_name(log.name + ".1"), log):
        try:
            text = p.read_text()
        except OSError:
            continue
        for line in text.splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict):
                out.append(rec)
    return out


def canary_hosts(records: Iterable[dict[str, Any]], token: str) -> dict[str, set[str]]:
    """node -> registry hosts whose canary request (with `token`) reached the proxy."""
    out: dict[str, set[str]] = {}
    for r in records:
        if r.get("event") == "canary" and r.get("reference") == token:
            out.setdefault(str(r.get("node")), set()).add(str(r.get("registry")))
    return out


@dataclass(frozen=True)
class Violation:
    node: str
    image: str
    """As the pod spec writes it when a pod is known, else as the proxy saw it."""
    pod: str | None = None
    """`<namespace>/<name>`."""
    local_source: str | None = None
    """Set when the image is a declared local image whose source is missing from the store."""
    runtime: str = "podman"
    served_to: str | None = None
    """Set when the image is declared, but only for other clusters' nodes (the proxy's
    `declared for <nodes> only`)."""

    def message(self) -> str:
        who = f"pod {self.pod}" if self.pod else f"node {self.node}"
        if self.served_to:
            return (f"{who} asked for image {self.image}, which is not declared for this "
                    f"cluster ({self.served_to}): {UNDECLARED_HINT}, for this cluster too "
                    "(`clusters`/`roles`)")
        if self.local_source:
            return (f"{who} asked for image {self.image}, declared as the local image "
                    f"{self.local_source}, which is not in the {self.runtime} image store: build "
                    f"it with `{self.runtime} build -t {self.local_source} <context>`")
        return f"{who} asked for image {self.image}, which is not declared: {UNDECLARED_HINT}"

    def to_dict(self) -> dict[str, Any]:
        return {"node": self.node, "image": self.image, "pod": self.pod,
                "local_source": self.local_source, "message": self.message()}


@dataclass(frozen=True)
class FailedPull:
    """A kubelet `Failed` event about an image pull."""

    pod: str
    image: str
    time: float


_EVENT_IMAGE = re.compile(r'image "([^"]+)"')


def failed_pulls(events: dict[str, Any]) -> list[FailedPull]:
    """From `kubectl get events -A --field-selector reason=Failed -o json`."""
    out = []
    for e in events.get("items", []):
        m = _EVENT_IMAGE.search(e.get("message", ""))
        obj = e.get("involvedObject") or {}
        if not m or obj.get("kind", "Pod") != "Pod":
            continue
        stamp = e.get("lastTimestamp") or e.get("eventTime") or \
            (e.get("metadata") or {}).get("creationTimestamp") or ""
        out.append(FailedPull(f"{obj.get('namespace', '')}/{obj.get('name', '')}",
                              m.group(1), _parse_time(stamp)))
    return out


def pod_images(pods: dict[str, Any]) -> dict[str, list[str]]:
    """`<ns>/<name>` -> the images its containers and init containers still ask for (as
    written): a container whose status carries an `imageID` has pulled its image, so an
    earlier refusal of that image (before it was declared) no longer concerns it."""
    out: dict[str, list[str]] = {}
    for p in pods.get("items", []):
        md = p.get("metadata") or {}
        spec = p.get("spec") or {}
        status = p.get("status") or {}
        pulled = {c.get("name") for c in (status.get("initContainerStatuses") or []) +
                  (status.get("containerStatuses") or []) if c.get("imageID")}
        imgs = [c.get("image", "") for c in (spec.get("initContainers") or []) +
                (spec.get("containers") or []) if c.get("name") not in pulled]
        out[f"{md.get('namespace', '')}/{md.get('name', '')}"] = [i for i in imgs if i]
    return out


def _parse_time(stamp: str) -> float:
    from datetime import datetime

    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def refused(records: Iterable[dict[str, Any]], node: str, *,
            since: float = 0.0) -> dict[str, dict[str, Any]]:
    """Normalized image -> the latest refused manifest request from `node` (undeclared, or a
    declared local image missing from the store), after `since`."""
    out: dict[str, dict[str, Any]] = {}
    for r in records:
        if r.get("event") != "request" or r.get("kind") != "manifests" or r.get("node") != node:
            continue
        if not (r.get("undeclared") or r.get("local_missing")):
            continue
        if float(r.get("t", 0)) < since:
            continue
        out[normalize_image(str(r.get("image", "")))] = r
    return out


def violations(records: Iterable[dict[str, Any]], node: str, *,
               pods: Mapping[str, Sequence[str]], failed: Sequence[FailedPull],
               now: float | None = None, recent: float = RECENT_SECONDS,
               since: float = 0.0, runtime: str = "podman",
               keep_gone: bool = False) -> list[Violation]:
    """Join the proxy's refused requests of one node with the kubelet's `Failed` events and
    the pods that exist now. A refused image whose pods are all gone is no longer a
    violation; one with no pod to attach it to is reported (by node) for `recent` seconds.
    `keep_gone` (the per-test check) reports every refused request after `since`, naming the
    pod from the event even when it is gone."""
    now = time.time() if now is None else now
    out: list[Violation] = []
    for image, rec in sorted(refused(records, node, since=since).items()):
        local = str(rec["local"]) if rec.get("local_missing") else None
        reason = str(rec.get("reason") or "")
        elsewhere = reason if reason.startswith("declared for ") else None
        evented = [f for f in failed if normalize_image(f.image) == image]
        spelled: dict[str, str] = {f.pod: f.image for f in evented
                                   if f.pod in pods or (keep_gone and f.time >= since - 5)}
        for p, imgs in pods.items():
            for i in imgs:
                if normalize_image(i) == image:
                    spelled.setdefault(p, i)
        if spelled:
            out += [Violation(node, img, p, local, runtime, elsewhere)
                    for p, img in sorted(spelled.items())]
        elif keep_gone or (not evented and now - float(rec.get("t", 0)) <= recent):
            out.append(Violation(node, str(rec.get("image")), None, local, runtime, elsewhere))
    return out
