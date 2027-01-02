"""Images: references, the Kind node image, and the node image's own layer blobs.

Every image a pod runs is pulled by the node through the environment's registry proxy, which
serves only declared images, from the fetch cache (pinned and derived images) or from the host
runtime's store (local images); see cluster/mirror.py and docs/topology.md.

The Kind node image is loaded into the host runtime once, checked against its pinned digest,
tagged `localhost/mockyard/<repo>:<tag>`, and Kind is given that tag, because Kind's Podman
provider only finds a local image by tag. Loading never re-points a tag the user already has
(`load_archive`).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from mockyard.cluster.engine import ContainerEngine
from mockyard.core.errors import MockyardError

_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


@dataclass(frozen=True)
class ImageRef:
    """`<name>:<tag>[@sha256:<digest>]` with `name` fully qualified (docker.io/library/...)."""

    name: str
    tag: str
    digest: str | None = None

    @property
    def tagged(self) -> str:
        return f"{self.name}:{self.tag}"

    @property
    def pinned(self) -> str:
        """What to pull: by digest when pinned (verified by the runtime), else by tag."""
        return f"{self.name}@{self.digest}" if self.digest else self.tagged

    def __str__(self) -> str:
        return self.tagged + (f"@{self.digest}" if self.digest else "")


def parse_ref(ref: str) -> ImageRef:
    """Parse and normalise an image reference. A tag is required (pods reference by tag)."""
    rest, digest = ref, None
    if "@" in ref:
        rest, digest = ref.split("@", 1)
        if not _DIGEST_RE.match(digest):
            raise ValueError(f"image {ref!r}: digest must be sha256:<64 hex>")
    last = rest.rsplit("/", 1)[-1]
    if ":" not in last:
        raise ValueError(
            f"image {ref!r} needs a tag: images are declared by tag "
            "(add `:<tag>`; a digest may follow as `@sha256:...`)"
        )
    name, tag = rest.rsplit(":", 1)
    first = name.split("/", 1)[0]
    if "/" not in name:
        name = f"docker.io/library/{name}"
    elif not ("." in first or ":" in first or first == "localhost"):
        name = f"docker.io/{name}"
    elif first == "docker.io" and name.count("/") == 1:  # as containerd and the fetch side
        name = f"docker.io/library/{name.split('/', 1)[1]}"
    if not re.match(r"^[a-z0-9.:/_-]+$", name) or not re.match(r"^[A-Za-z0-9_][\w.-]{0,127}$", tag):
        raise ValueError(f"image {ref!r} is not a valid reference")
    return ImageRef(name, tag, digest)


@dataclass(frozen=True)
class ImageArchive:
    path: Path
    names: tuple[str, ...]
    platform: str
    manifest_digest: str = ""
    """The platform manifest inside the archive."""
    config_digest: str = ""
    """The image config that manifest names."""


class ImageSource(Protocol):
    """Fetches an image for one platform into an archive the runtime can load (curl-oci:
    `mockyard.fetch.sources.CurlOciImageSource`)."""

    def fetch(self, ref: str, *, platform: str) -> ImageArchive: ...


class RuntimeImageSource:
    """`images.source: runtime`: the host runtime pulls the Kind node image by its pinned
    digest itself. Every image a pod runs still comes from the fetch cache."""

    def __init__(self, engine: ContainerEngine) -> None:
        self.engine = engine


def node_platform(engine: ContainerEngine) -> str:
    return f"linux/{engine.arch()}"


def local_node_image(ref: str) -> str:
    r = parse_ref(ref)
    repo = r.name.split("/", 1)[-1].replace("/", "-")
    return f"localhost/mockyard/{repo}:{r.tag}"


def load_archive(engine: ContainerEngine, archive: ImageArchive, local: str) -> None:
    """`load` an archive into the runtime and tag what it loaded `local`.

    `load` also tags the names the archive carries (`docker.io/kindest/node:v1.31.14`). A name
    that already named another image in the runtime (the user's own pull or build) is put
    back on that image afterwards, so loading never changes what the user's tags point to."""
    tags = [n for n in archive.names if "@" not in n]
    before = {t: engine.image_id(t) for t in tags}
    loaded = engine.load(archive.path)
    engine.tag(loaded[0] if loaded else tags[0], local)
    for t, old in before.items():
        if old is not None and engine.image_id(t) != old:
            engine.tag(old.removeprefix("sha256:"), t)


def holds_image(engine: ContainerEngine, local: str, manifest: str, config: str) -> bool:
    """Whether the runtime's image `local` is the one with this manifest and config digest.

    The repo digests are not enough: Podman 6.2 writes its own manifest on `load`, so it
    reports another manifest digest for the same content. The image ID settles it: the config
    digest in Podman and Docker's classic store (the config names every layer, so the same
    config is the same image), the manifest digest in Docker's containerd store."""
    if manifest in engine.repo_digests(local):
        return True
    iid = engine.image_id(local)
    return iid is not None and iid in (manifest, config)


def ensure_node_image(engine: ContainerEngine, ref: str,
                      source: ImageSource | RuntimeImageSource | None = None) -> str:
    """Make a pinned image that the runtime itself runs (the Kind node image, the registry
    proxy's Python base) available to it under a local tag; return the tag.

    With the runtime source the engine pulls by digest; with another source (curl-oci) the
    source fetches the archive and the engine loads it. Either way the content is checked
    (`holds_image` for a loaded archive)."""
    r = parse_ref(ref)
    if not r.digest:
        raise MockyardError(f"node image {ref!r} must be pinned by digest in the profile")
    local = local_node_image(ref)
    if source is None or isinstance(source, RuntimeImageSource):
        if r.digest in engine.repo_digests(local):
            return local
        engine.pull(r.pinned, platform=node_platform(engine))
        if r.digest not in engine.repo_digests(r.pinned):
            raise MockyardError(f"pulled {r.pinned} but the runtime does not report that digest")
        engine.tag(r.pinned, local)
        return local
    archive = source.fetch(ref, platform=node_platform(engine))
    # A loaded single-platform archive records the platform manifest digest, not the index's.
    want, config = archive.manifest_digest or r.digest, archive.config_digest
    if holds_image(engine, local, want, config):
        return local
    load_archive(engine, archive, local)
    if not holds_image(engine, local, want, config):
        raise MockyardError(
            f"loaded {archive.path} but {local} is another image: expected manifest digest "
            f"{want} or image ID {config or 'unknown'}; the runtime reports repo digests "
            f"{', '.join(sorted(engine.repo_digests(local))) or 'none'} and image ID "
            f"{engine.image_id(local) or 'none'}")
    return local


_SIZE_UNITS = {"B": 1, "kB": 10**3, "MB": 10**6, "GB": 10**9, "KiB": 2**10, "MiB": 2**20,
               "GiB": 2**30}


def _size(text: str) -> int:
    m = re.match(r"^([0-9.]+)\s*([A-Za-z]+)$", text.strip())
    if not m:
        return 0
    return int(float(m.group(1)) * _SIZE_UNITS.get(m.group(2), 1))


def _content(content_ls: str) -> tuple[dict[str, int], dict[str, dict[str, str]]]:
    """`ctr content ls` as {digest: size} and {digest: labels}."""
    present: dict[str, int] = {}
    labels: dict[str, dict[str, str]] = {}
    for line in content_ls.splitlines()[1:]:
        cols = [c for c in line.split("\t") if c != ""]
        if not cols or not cols[0].startswith("sha256:"):
            continue
        present[cols[0]] = _size(cols[1]) if len(cols) > 1 else 0
        text = cols[-1] if len(cols) >= 4 else ""
        labels[cols[0]] = dict(i.partition("=")[::2] for i in text.split(",") if "=" in i)
    return present, labels


def _layers(manifest: dict[str, str]) -> set[str]:
    return {v for k, v in manifest.items()
            if k.startswith("containerd.io/gc.ref.content.l.") and v.startswith("sha256:")}


def pending_images(content_ls: str) -> dict[str, int]:
    """Images that are complete in a node's content store but not unpacked yet: {config
    digest: bytes of its layer blobs}. An image is unpacked when its config carries a
    `containerd.io/gc.ref.snapshot.<snapshotter>` label (containerd sets it on unpack).
    Manifests of other platforms (config present, layers not) are not images of this node."""
    present, labels = _content(content_ls)
    out: dict[str, int] = {}
    for lab in labels.values():
        config, layers = lab.get("containerd.io/gc.ref.content.config", ""), _layers(lab)
        if config in labels and layers and layers <= present.keys() and not any(
                k.startswith("containerd.io/gc.ref.snapshot.") for k in labels[config]):
            out[config] = sum(present[d] for d in layers)
    return out


def layer_blobs(content_ls: str) -> dict[str, int]:
    """The layer blobs that may be deleted from a node's containerd content store, from
    `ctr content ls`: every present digest that a manifest names in a
    `containerd.io/gc.ref.content.l.<n>` label, with its size in bytes, except the layers of
    images not unpacked yet (`pending_images`): such an image (Kind's `local-path-helper`,
    first run when a PVC is provisioned) needs them to be unpacked on first use, or it can
    never start (`error unpacking image: ... content digest ...: not found`). Manifests,
    indexes and configs are never included."""
    present, labels = _content(content_ls)
    pending = pending_images(content_ls)
    layers: set[str] = set()
    keep: set[str] = set()
    for lab in labels.values():
        mine = _layers(lab)
        (keep if lab.get("containerd.io/gc.ref.content.config") in pending else layers).update(mine)
    return {d: present[d] for d in sorted(layers - keep) if d in present}


def _names(content_ls: str, configs: dict[str, int]) -> list[str]:
    """Repository names of those configs, from the manifests' distribution-source labels."""
    _, labels = _content(content_ls)
    out = []
    for c in configs:
        src = [k.removeprefix("containerd.io/distribution.source.") + "/" + v
               for k, v in labels.get(c, {}).items()
               if k.startswith("containerd.io/distribution.source.")]
        out.append(src[0] if src else c[:19])
    return out


def discard_layer_blobs(engine: ContainerEngine, node: str) -> int:
    """Delete the layer blobs of the images baked into the Kind node image (kube components,
    kindnetd, CoreDNS, pause, local-path: about 414 MB per node); returns the bytes freed.

    containerd keeps each of those images twice: the layer blobs (content store) and the
    unpacked snapshots containers run from. Only the snapshots are needed: manifests and
    configs stay (the image is still listed, and the config's GC label keeps the snapshots
    alive). Images the node pulls keep no layer blobs in the first place (Kind's
    `discard_unpacked_layers = true`), so this runs once, right after the node is Ready.
    The layers of images no container has run yet are kept (`layer_blobs`)."""
    listing = engine.exec(node, ["ctr", "-n", "k8s.io", "content", "ls"], timeout=60).stdout
    blobs = layer_blobs(listing)
    pending = pending_images(listing)
    if pending:
        logging.getLogger("mockyard").info(
            "%s: kept %.1f MB of layer blobs of %d image(s) not unpacked yet (%s)", node,
            sum(pending.values()) / 1e6, len(pending), ", ".join(_names(listing, pending)))
    digests = list(blobs)
    for i in range(0, len(digests), 100):
        engine.exec(node, ["ctr", "-n", "k8s.io", "content", "rm", *digests[i : i + 100]],
                    timeout=120)
    return sum(blobs.values())
