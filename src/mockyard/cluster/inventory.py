"""The inventory: every outside artifact `mockyard up` needs for a topology.

One code path for `up`, `lock update`, `bundle export/verify` and `doctor`, so they cannot
drift. `build_inventory(env, ...)` lists:

* the Kind CLI of every profile, per host platform (`kind-binary`);
* every node image (pinned by digest in the profiles);
* every image the clusters run: the probe, each component's images, the topology's `images:`;
* each component's pinned manifests and Helm charts (`Component.artifacts(profile)`, the same
  mapping `install` reads);
* the image the registry proxy runs (the pinned Python base image, the emulator image's base);
* the recipe inputs of the derived images the topology enables: the emulator image (Python
  base, kubectl, kustomize, every wheel `uv.lock` selects for the platform) and Jenkins (base
  image and plugins);
* every GHES `source:` repository of the emulator config (`git` entries: source and refs
  patterns; `lock update` resolves them to object ids, docs/fetch.md "Git sources").

Local images (`images:` entries with `local:`) are never part of it: they come from the host
runtime's image store, so they are not locked, fetched or bundled.

Helm and kubectl on the host are prerequisites, not inventory (`mockyard doctor` checks them).

`up` fetches the inventory into the cache before it creates anything (`prefetch`); offline it
only checks that the cache holds it, so a missing artifact fails before any cluster exists,
naming the artifact. Later steps (Kind, the registry proxy, components, recipe builds) then
find every byte in the cache.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mockyard.cluster.components.base import component_artifacts, component_image_platforms
from mockyard.cluster.images import parse_ref
from mockyard.cluster.kind import kind_url
from mockyard.cluster.profiles import platform_key
from mockyard.core.errors import MockyardError
from mockyard.fetch.cache import Cache
from mockyard.fetch.gitsource import cached_bundle
from mockyard.fetch.lock import Lock, LockedFile, LockedImage, file_wanted
from mockyard.fetch.oci import select_platform

if TYPE_CHECKING:
    from mockyard.cluster.environment import Environment

LOCK_SUFFIX = ".lock.yaml"


def topology_lock_path(topology_file: Path) -> Path:
    """`examples/reference/mockyard-single.yaml` -> `.../mockyard-single.lock.yaml`."""
    return topology_file.with_name(topology_file.stem + LOCK_SUFFIX)


@dataclass
class Inventory:
    platforms: list[str]
    """Node platforms (`linux/arm64`)."""
    hosts: list[str]
    """Host platforms of the Kind CLI (`darwin-arm64`)."""
    lock: Lock
    recipes: list[str] = field(default_factory=list)
    used_by: dict[str, list[str]] = field(default_factory=dict)
    """Artifact label -> what needs it (`cluster main: argo-rollouts`)."""

    def labels(self) -> list[str]:
        return ([image_label(i) for i in self.lock.images] + [f.label for f in self.lock.files]
                + [g.label for g in self.lock.git])

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {"images": len(self.lock.images)}
        for f in self.lock.files:
            out[f.purpose] = out.get(f.purpose, 0) + 1
        if self.lock.git:
            out["git"] = len(self.lock.git)
        return out


def image_label(img: LockedImage) -> str:
    return f"image {img.ref}"


def _note(used_by: dict[str, list[str]], label: str, why: str) -> None:
    lst = used_by.setdefault(label, [])
    if why not in lst:
        lst.append(why)


def build_inventory(
    env: Environment,
    *,
    platforms: Sequence[str] | None = None,
    hosts: Sequence[str] | None = None,
    uv_lock: Path | None = None,
) -> Inventory:
    """Everything `up` needs for `env`'s topology, for node `platforms` (default: the runtime's)
    and host platforms `hosts` (default: this machine; `[]` for none, `None` in the list...)."""
    from mockyard.fetch.recipes import default_uv_lock, recipe_inputs

    plats = list(platforms) if platforms else [env.node_platform()]
    host_list = list(hosts) if hosts is not None else [platform_key()]
    used_by: dict[str, list[str]] = {}
    images: dict[str, LockedImage] = {}
    image_plats: dict[str, set[str]] = {}
    files: dict[tuple[str, str], LockedFile] = {}

    def add_image(ref: str, why: str, on: Sequence[str] | None = None) -> None:
        r = parse_ref(ref)
        name = f"{r.name}:{r.tag}"
        cur = images.get(name)
        if cur is None or (r.digest and not cur.digest):
            images[name] = LockedImage(ref=name, digest=r.digest)
        image_plats.setdefault(name, set()).update(on or plats)
        _note(used_by, f"image {name}", why)

    def add_file(f: LockedFile, why: str) -> None:
        files.setdefault(f.key(), f)
        _note(used_by, f.label, why)

    for key, h in env.clusters.items():
        prof = env.profiles[key]
        for host in host_list:
            sha = prof.kind.sha256.get(host)
            if sha is None:
                raise MockyardError(
                    f"profile {prof.name!r} pins no Kind {prof.kind.version} binary for host "
                    f"platform {host}",
                    hint=f"add kind.sha256.{host} to the profile",
                )
            add_file(LockedFile(name="kind", url=kind_url(prof.kind.version, host), sha256=sha,
                                purpose="kind-binary", host_platform=host,
                                version=prof.kind.version), f"cluster {key}: Kind CLI")
        add_image(prof.node_image, f"cluster {key}: node image")
        for p in plats:
            for ref in env.required_images(h, p):
                add_image(ref, f"cluster {key}: pods", [p])
        for comp in env.components[key]:
            pin = getattr(prof, comp.name.replace("-", "_"), None)
            for p in plats:
                for art_key, art in component_artifacts(comp, prof, p).items():
                    purpose = ("helm-chart" if art.filename.endswith(".tgz") or art_key ==
                               "release" else "manifest")
                    add_file(LockedFile(name=f"{comp.name}:{art_key}", url=art.url,
                                        sha256=art.sha256, purpose=purpose,
                                        version=getattr(pin, "version", None)),
                             f"cluster {key}: {comp.name}")
    from mockyard.fetch.recipes import PYTHON_BASE

    add_image(PYTHON_BASE, "registry proxy: its image")
    recipes = []
    if env.emulators_enabled:
        recipes.append("emulators")
    if env.jenkins_enabled:
        recipes.append("jenkins")
    uv = uv_lock or default_uv_lock(env.workspace)
    for recipe in recipes:
        if recipe == "jenkins":  # the effective plugin set (default + project additions)
            from mockyard.cluster.components.jenkins import effective_lock

            rlock = effective_lock(env)
        else:
            rlock = env.lock
        extra = recipe_inputs(recipe, platforms=plats, uv_lock=uv if uv.is_file() else None,
                              lock=rlock)
        for img in extra.images:
            add_image(img.pinned_ref, f"recipe {recipe}: base image")
        for f in extra.files:
            add_file(f, f"recipe {recipe}")
    for key in env.clusters:
        for comp in env.components[key]:
            for tagged, pinned in component_image_platforms(comp, env.profiles[key]).items():
                img = images.get(str(parse_ref(tagged)))
                if img is not None:
                    img.platforms.update({p: d for p, d in pinned.items() if p in plats})
    for name, img in images.items():
        on_plats = image_plats.get(name, set(plats))
        if on_plats != set(plats):
            img.only_platforms = sorted(on_plats)
    git = []
    if env.emulators_enabled:
        from mockyard.cluster import ghes_sources

        git = ghes_sources.wanted_entries(ghes_sources.config_dir(env))
        for g in git:
            _note(used_by, g.label, "emulators: ghes source repository")
    # Images listed twice (once by tag, once pinned) keep the pin.
    lock = Lock(images=sorted(images.values(), key=lambda i: i.ref),
                files=sorted(files.values(), key=lambda f: (f.purpose, f.name, f.key()[1])),
                git=git)
    return Inventory(plats, host_list, lock, recipes, used_by)


# -- resolving against a lock and the cache ------------------------------------------------------
def resolve_with_lock(inv: Lock, lock: Lock | None) -> Lock:
    """The inventory with tags pinned from `lock` (same ref) where the inventory has no digest.
    A digest the inventory itself carries (node images) wins."""
    if lock is None:
        return inv
    images = []
    for img in inv.images:
        locked = lock.image(img.ref)
        if locked is not None and locked.digest and (not img.digest or img.digest ==
                                                       locked.digest):
            images.append(locked.model_copy(deep=True, update={
                "only_platforms": img.only_platforms}))
        else:
            images.append(img)
    git = []
    for g in inv.git:
        locked = lock.git_repo(g.repository)
        git.append(locked.model_copy(deep=True) if locked is not None and locked.resolved
                   and locked.same_request(g) else g)
    return Lock(images=images, files=inv.files, derived=lock.derived, git=git)


@dataclass
class Missing:
    artifact: str
    detail: str

    def __str__(self) -> str:
        return f"{self.artifact}: {self.detail}"


def _image_blobs(cache: Cache, img: LockedImage, platform: str) -> list[Missing]:
    label = image_label(img)
    digest = img.digest or cache.lookup_ref(img.ref)
    if not digest:
        return [Missing(label, "never resolved (not in the lock, tag unknown to the cache)")]
    if not cache.has(digest):
        return [Missing(label, f"{digest} not in the cache")]
    md = img.platforms.get(platform)
    if md is None:
        try:
            doc = cache.read_json(digest)
        except ValueError:
            return [Missing(label, f"{digest} is not a manifest")]
        if "manifests" in doc:
            try:
                md = select_platform(doc, platform)["digest"]
            except Exception:  # noqa: BLE001 - FetchError: no such platform
                return [Missing(label, f"no {platform} image in its index")]
        else:
            md = digest
    if not cache.has(md):
        return [Missing(label, f"{platform} manifest {md} not in the cache")]
    try:
        manifest = cache.read_json(md)
        descs = [manifest["config"], *manifest.get("layers", [])]
    except (ValueError, KeyError, TypeError):
        return [Missing(label, f"{platform} manifest {md} is corrupt")]
    return [Missing(label, f"blob {d['digest']} not in the cache") for d in descs
            if not cache.has(d["digest"])][:1]


def missing_from_cache(lock: Lock, cache: Cache, *, platforms: Sequence[str],
                       hosts: Sequence[str]) -> list[Missing]:
    """What of `lock` the cache lacks for these platforms (no network)."""
    out: list[Missing] = []
    for img in lock.images:
        for p in platforms:
            if img.wanted(p):
                out += _image_blobs(cache, img, p)
    for f in lock.files:
        if not file_wanted(f, platforms, hosts):
            continue
        if not f.digest:
            out.append(Missing(f.label, "no sha256 pinned"))
        elif not cache.has(f.digest):
            out.append(Missing(f.label, f"sha256:{f.sha256[:12]}... not in the cache"))
    for g in lock.git:
        if not g.resolved:
            out.append(Missing(g.label, "not in the lock (or ghes.yaml changed its source or "
                                        "refs): run `mockyard lock update -f <topology>`"))
        elif cached_bundle(g, cache) is None:
            out.append(Missing(g.label, f"not fetched from {g.source}"))
    return out


# -- drift between a topology and a bundle (or lock) ------------------------------------------
@dataclass
class Drift:
    state: str  # missing | stale | changed | extra
    artifact: str
    detail: str

    def __str__(self) -> str:
        return f"{self.state:8} {self.artifact}: {self.detail}"

    def to_dict(self) -> dict[str, str]:
        return {"state": self.state, "artifact": self.artifact, "detail": self.detail}


def drift(inv: Inventory, lock: Lock, *, bundle_platforms: Sequence[str] | None = None,
          bundle_hosts: Sequence[str] | None = None, expected_derived: dict[str, str] |
          None = None, present: set[str] | None = None,
          manifests: dict[str, Any] | None = None,
          git_index: dict[str, str] | None = None) -> list[Drift]:
    """Compare what a topology needs (`inv`) with what a lock/bundle provides.

    `missing`/`stale` make a bundle insufficient; `changed` (a derived image whose inputs
    changed, so its recorded digest cannot be checked) and `extra` are informational.
    `present` (blob digests in the bundle) and `manifests` (JSON blobs) also check that every
    needed blob is really in the bundle."""
    out: list[Drift] = []
    for p in inv.platforms:
        if bundle_platforms is not None and p not in bundle_platforms:
            out.append(Drift("missing", f"platform {p}",
                             f"the bundle has {', '.join(bundle_platforms) or 'none'}"))
    for h in inv.hosts:
        if bundle_hosts is not None and h not in bundle_hosts:
            out.append(Drift("missing", f"host platform {h}",
                             f"the bundle has Kind for {', '.join(bundle_hosts) or 'none'}"))
    have_images = {i.ref: i for i in lock.images}
    for img in inv.lock.images:
        got = have_images.get(img.ref)
        label = image_label(img)
        if got is None:
            out.append(Drift("missing", label, "not in the bundle"))
            continue
        if img.digest and got.digest and img.digest != got.digest:
            out.append(Drift("stale", label, f"bundle has {got.digest}, the topology pins "
                                             f"{img.digest}"))
            continue
        for p in inv.platforms:
            if not img.wanted(p):
                continue
            md = got.platforms.get(p)
            if md is None:
                out.append(Drift("missing", label, f"no {p} manifest pinned"))
            elif present is not None:
                need = [got.digest or "", md]
                doc = (manifests or {}).get(md)
                if isinstance(doc, dict):
                    need += [doc.get("config", {}).get("digest", "")] + [
                        layer.get("digest", "") for layer in doc.get("layers", [])]
                lost = [d for d in need if d and d not in present]
                if lost:
                    out.append(Drift("missing", label, f"blob {lost[0]} not in the bundle"))
    have_files = {f.key(): f for f in lock.files}
    for f in inv.lock.files:
        got = have_files.get(f.key())
        if got is None:
            out.append(Drift("missing", f.label, "not in the bundle"))
        elif f.sha256 and got.sha256 != f.sha256:
            out.append(Drift("stale", f.label, f"bundle has sha256 {str(got.sha256)[:12]}..., "
                                               f"the topology pins {f.sha256[:12]}..."))
        elif f.url != got.url:
            out.append(Drift("stale", f.label, f"bundle has {got.url}, the topology needs "
                                               f"{f.url}"))
        elif present is not None and got.digest and got.digest not in present:
            out.append(Drift("missing", f.label, "listed but its blob is not in the bundle"))
    for g in inv.lock.git:
        got = lock.git_repo(g.repository)
        if got is None or not got.resolved:
            out.append(Drift("missing", g.label, "not in the bundle"))
        elif not got.same_request(g):
            out.append(Drift("stale", g.label, "resolved from another source or other refs "
                                               "patterns than ghes.yaml has now"))
        elif git_index is not None and (
                got.state_key() not in git_index
                or (present is not None and git_index[got.state_key()] not in present)):
            out.append(Drift("missing", g.label, "locked but its git bundle is not in the bundle"))
    for recipe in inv.recipes:
        for p in inv.platforms:
            d = lock.derived_for(recipe, p)
            want = (expected_derived or {}).get(recipe)
            if d is None:
                out.append(Drift("changed", f"derived {recipe} ({p})",
                                 "no digest recorded: it is rebuilt from the cached inputs "
                                 "but cannot be checked"))
            elif want and d.name != want:
                out.append(Drift("changed", f"derived {recipe} ({p})",
                                 f"inputs changed since export: bundle recorded {d.name}, the "
                                 f"topology now builds {want} (rebuilt offline if the inputs "
                                 "above are present; its digest cannot be checked)"))
    needed_images = {i.ref for i in inv.lock.images}
    needed_files = {f.key() for f in inv.lock.files}
    for img in lock.images:
        if img.ref not in needed_images:
            out.append(Drift("extra", image_label(img), "in the bundle, not needed"))
    for f in lock.files:
        if f.key() not in needed_files and file_wanted(f, inv.platforms, inv.hosts):
            out.append(Drift("extra", f.label, "in the bundle, not needed"))
    needed_git = {g.repository.lower() for g in inv.lock.git}
    for g in lock.git:
        if g.repository.lower() not in needed_git:
            out.append(Drift("extra", g.label, "in the bundle, not needed"))
    return out


def blocking(items: Sequence[Drift]) -> list[Drift]:
    return [d for d in items if d.state in ("missing", "stale")]


def summary(inv: Inventory) -> dict[str, Any]:
    return {"platforms": inv.platforms, "hosts": inv.hosts, "counts": inv.counts(),
            "recipes": inv.recipes, "artifacts": inv.labels()}


def dump_json(data: Any) -> str:
    return json.dumps(data, indent=2, default=str)
