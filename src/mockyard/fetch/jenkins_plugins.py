"""Jenkins plugins: a declared top-level list, resolved into a pinned closure in the lock.

`data/jenkins-plugins.yaml` names the Jenkins core, its base image and the top-level plugins.
`resolve` computes the full dependency closure for that core from the update site's
`plugin-versions.json` (every release of every plugin, with `requiredCore`, dependencies, URL
and sha256): for each plugin the newest release whose `requiredCore` is not newer than the
core and whose required dependencies can be satisfied, then the same for every dependency.
Optional dependencies are followed only when the plugin is in the closure anyway (their
minimum version is then checked too). A declared `name: version` pins a release.

`resolve_into_lock` fetches the catalog through the project's `Fetcher` (cached; its sha256
is recorded in the lock as `jenkins-plugin-versions`, so a later `lock update` re-resolves
from exactly the same document unless `--refresh`), downloads every resolved plugin (sha256
verified, size recorded) and replaces the lock's `jenkins-plugin` files and Jenkins base
image. The image recipe builds from the lock only (`recipes.build_jenkins`).

The update site's per-core update centres (`dynamic-stable-<core>`) only exist for supported
lines (2.479.1 now redirects to a newer one), which is why the resolver works from
`plugin-versions.json` instead.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from mockyard.fetch.errors import FetchError
from mockyard.fetch.lock import Lock, LockedFile, LockedImage

DECLARED_FILE = Path(__file__).with_name("data") / "jenkins-plugins.yaml"
PLUGIN_VERSIONS_URL = "https://updates.jenkins.io/current/plugin-versions.json"
CATALOG_NAME = "jenkins-plugin-versions"
PURPOSE = "jenkins-plugin"


class PluginResolutionError(FetchError):
    """The declared plugins cannot be resolved for this core (the message says why)."""


# -- versions ----------------------------------------------------------------------------------
_TOKEN = re.compile(r"\d+|[A-Za-z]+")


def _tokens(version: str) -> list[int | str]:
    return [int(t) if t.isdigit() else t.lower() for t in _TOKEN.findall(version)]


def compare_versions(a: str, b: str) -> int:
    """-1, 0 or 1, close to Jenkins's `VersionNumber`: numeric parts numerically, words
    lexicographically, a number above a word; a trailing word (`1.0-beta-1`) sorts before the
    plain release (`1.0`), a trailing number (`1.0.1`) after it."""
    ta, tb = _tokens(a), _tokens(b)
    for x, y in zip(ta, tb, strict=False):
        if x == y:
            continue
        if isinstance(x, int) and isinstance(y, int):
            return -1 if x < y else 1
        if isinstance(x, str) and isinstance(y, str):
            return -1 if x < y else 1
        return 1 if isinstance(x, int) else -1
    if len(ta) == len(tb):
        return 0
    longer, sign = (ta, 1) if len(ta) > len(tb) else (tb, -1)
    nxt = longer[min(len(ta), len(tb))]
    return sign if isinstance(nxt, int) else -sign


# -- declared list -----------------------------------------------------------------------------
@dataclass(frozen=True)
class Declared:
    core: str
    image: str
    plugins: dict[str, str | None]
    """Top-level plugin -> pinned version (None: the newest compatible release)."""


def load_declared(path: Path | None = None) -> Declared:
    path = path or DECLARED_FILE
    try:
        raw = yaml.safe_load(path.read_text()) or {}
    except (OSError, yaml.YAMLError) as e:
        raise FetchError(f"cannot read the Jenkins plugin list {path}: {e}") from None
    plugins: dict[str, str | None] = {}
    for item in raw.get("plugins") or []:
        if isinstance(item, str):
            plugins[item] = None
        elif isinstance(item, Mapping) and len(item) == 1:
            name, version = next(iter(item.items()))
            plugins[str(name)] = str(version) if version is not None else None
        else:
            raise FetchError(f"{path}: plugins entries are `name` or `name: version`, "
                             f"not {item!r}")
    if not raw.get("core") or not raw.get("image") or not plugins:
        raise FetchError(f"{path}: needs `core`, `image` and a non-empty `plugins` list")
    return Declared(str(raw["core"]), str(raw["image"]), plugins)


# -- catalog -----------------------------------------------------------------------------------
@dataclass(frozen=True)
class Dependency:
    name: str
    version: str
    optional: bool


@dataclass(frozen=True)
class Release:
    name: str
    version: str
    url: str
    sha256: str
    """Hex (the update site publishes base64)."""
    required_core: str
    dependencies: tuple[Dependency, ...] = ()

    def required(self) -> list[Dependency]:
        return [d for d in self.dependencies if not d.optional]


def _hex(sha: str) -> str:
    if re.fullmatch(r"[0-9a-f]{64}", sha):
        return sha
    return base64.b64decode(sha).hex()


Catalog = dict[str, list[Release]]
"""Plugin -> releases, newest first."""


def parse_catalog(doc: Mapping[str, Any]) -> Catalog:
    """`plugin-versions.json` (or the same shape) -> releases per plugin, newest first."""
    out: Catalog = {}
    for name, versions in (doc.get("plugins") or {}).items():
        rels = []
        for v in versions.values():
            if not v.get("sha256") or not v.get("url"):
                continue
            rels.append(Release(
                name=name, version=str(v["version"]), url=str(v["url"]),
                sha256=_hex(str(v["sha256"])), required_core=str(v.get("requiredCore") or "0"),
                dependencies=tuple(Dependency(str(d["name"]), str(d.get("version") or "0"),
                                              bool(d.get("optional")))
                                   for d in v.get("dependencies") or []),
            ))
        out[name] = _newest_first(rels)
    return out


def _newest_first(rels: list[Release]) -> list[Release]:
    import functools

    return sorted(rels, key=functools.cmp_to_key(lambda a, b: compare_versions(b.version,
                                                                               a.version)))


# -- resolution --------------------------------------------------------------------------------
@dataclass
class Resolution:
    core: str
    plugins: dict[str, Release]
    """Every plugin of the closure, by name (sorted)."""
    top_level: list[str]
    requires: dict[str, list[str]] = field(default_factory=dict)
    """Plugin -> the closure plugins it depends on (required, or optional and present)."""
    skipped_optional: dict[str, list[str]] = field(default_factory=dict)
    """Plugin -> optional dependencies left out (not in the closure)."""

    def required_by(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {n: [] for n in self.plugins}
        for parent, deps in self.requires.items():
            for d in deps:
                out[d].append(parent)
        return {k: sorted(v) for k, v in out.items()}


def resolve(declared: Declared, catalog: Catalog) -> Resolution:
    core = declared.core
    pins = dict(declared.plugins)
    problems: list[str] = []

    def compatible(name: str) -> list[Release]:
        rels = catalog.get(name)
        if not rels:
            raise PluginResolutionError(
                f"Jenkins plugin {name!r} is not on the update site",
                hint="check the short name (the `.hpi` file name) in data/jenkins-plugins.yaml")
        pin = pins.get(name)
        if pin is not None:
            match = [r for r in rels if r.version == pin]
            if not match:
                raise PluginResolutionError(
                    f"Jenkins plugin {name} has no release {pin} "
                    f"(newest: {', '.join(r.version for r in rels[:3])})")
            if compare_versions(match[0].required_core, core) > 0:
                raise PluginResolutionError(
                    f"Jenkins plugin {name} {pin} requires Jenkins {match[0].required_core} or "
                    f"newer; the core is {core}",
                    hint="pin an older release, or remove the pin to get the newest "
                    "compatible one")
            return match
        ok = [r for r in rels if compare_versions(r.required_core, core) <= 0]
        if not ok:
            oldest = min(rels, key=lambda r: tuple(_tokens(r.required_core)))
            raise PluginResolutionError(
                f"every release of Jenkins plugin {name} requires a newer core than {core} "
                f"(the oldest, {oldest.version}, needs {oldest.required_core})")
        return ok

    newest: dict[str, Release] = {}

    def newest_compatible(name: str) -> Release:
        if name not in newest:
            newest[name] = compatible(name)[0]
        return newest[name]

    def satisfiable(rel: Release) -> str | None:
        for d in rel.required():
            try:
                best = compatible(d.name)[0]
            except PluginResolutionError as e:
                return str(e)
            if compare_versions(best.version, d.version) < 0:
                return (f"needs {d.name} >= {d.version}, newest compatible {d.name} is "
                        f"{best.version}")
        return None

    chosen: dict[str, Release] = {}
    queue = list(declared.plugins)
    while queue:
        name = queue.pop(0)
        if name in chosen:
            continue
        reasons = []
        for rel in compatible(name):
            why = satisfiable(rel)
            if why is None:
                chosen[name] = rel
                break
            reasons.append(f"{rel.version} {why}")
        else:
            raise PluginResolutionError(
                f"no release of Jenkins plugin {name} compatible with Jenkins {core} has "
                f"satisfiable dependencies: {'; '.join(reasons[:3])}")
        queue += [d.name for d in chosen[name].required() if d.name not in chosen]

    requires: dict[str, list[str]] = {}
    skipped: dict[str, list[str]] = {}
    for name, rel in chosen.items():
        requires[name] = sorted(d.name for d in rel.dependencies if d.name in chosen)
        skipped[name] = sorted(d.name for d in rel.dependencies
                               if d.optional and d.name not in chosen)
        for d in rel.dependencies:
            if d.name in chosen and compare_versions(chosen[d.name].version, d.version) < 0:
                problems.append(f"{name} {rel.version} needs {d.name} >= {d.version} "
                                f"({'optional, ' if d.optional else ''}resolved "
                                f"{chosen[d.name].version})")
    if problems:
        raise PluginResolutionError("inconsistent Jenkins plugin closure: " + "; ".join(problems),
                                    hint="pin the dependency to a newer release")
    return Resolution(core, dict(sorted(chosen.items())), list(declared.plugins),
                      {k: v for k, v in sorted(requires.items())},
                      {k: v for k, v in sorted(skipped.items()) if v})


# -- lock --------------------------------------------------------------------------------------
def catalog_entry(lock: Lock) -> LockedFile | None:
    return next((f for f in lock.files if f.name == CATALOG_NAME), None)


Downloader = Callable[..., Path]


def fetch_catalog(download: Downloader, lock: Lock, *, refresh: bool = False
                  ) -> tuple[Catalog, LockedFile]:
    """The catalog the lock pinned (from the cache), or a fresh one with `refresh`."""
    from mockyard.fetch.cache import sha256_file

    pinned = None if refresh else catalog_entry(lock)
    try:
        if pinned is not None and pinned.sha256:
            path = download(pinned.url, sha256=pinned.sha256, what="Jenkins plugin-versions.json")
        else:
            path = download(PLUGIN_VERSIONS_URL, what="Jenkins plugin-versions.json",
                            refresh=True)
    except FetchError as e:
        raise FetchError(f"cannot get the Jenkins plugin catalog: {e.message}",
                         hint="`mockyard lock update --refresh` fetches the current one "
                         "(the pinned one changed upstream or is not cached)") from None
    entry = LockedFile(name=CATALOG_NAME, url=pinned.url if pinned else PLUGIN_VERSIONS_URL,
                       sha256=sha256_file(path)[7:], size=path.stat().st_size,
                       purpose="other", version=f"for {lock_core(lock) or '?'}")
    return parse_catalog(json.loads(path.read_bytes())), entry


def lock_core(lock: Lock) -> str | None:
    img = next((i for i in lock.images if i.ref.startswith("docker.io/jenkins/jenkins:")), None)
    return img.ref.split(":", 1)[1].split("-", 1)[0] if img else None


def to_locked(resolution: Resolution, sizes: Mapping[str, int] | None = None
              ) -> list[LockedFile]:
    return [LockedFile(name=r.name, url=r.url, sha256=r.sha256, purpose=PURPOSE,
                       version=r.version, size=(sizes or {}).get(r.name))
            for r in resolution.plugins.values()]


def resolve_into_lock(lock: Lock, download: Downloader, *, refresh: bool = False,
                      declared: Declared | None = None, fetch_plugins: bool = True
                      ) -> tuple[Lock, Resolution, list[str]]:
    """Re-resolve the declared plugins into `lock` (replacing its `jenkins-plugin` files, the
    catalog entry and the Jenkins base image). Returns the new lock, the resolution and a
    list of changes."""
    from mockyard.fetch.oci import parse_reference

    declared = declared or load_declared()
    catalog, entry = fetch_catalog(download, lock, refresh=refresh)
    entry = entry.model_copy(update={"version": f"for {declared.core}"})
    res = resolve(declared, catalog)
    sizes: dict[str, int] = {}
    if fetch_plugins:
        for r in res.plugins.values():
            path = download(r.url, sha256=r.sha256, what=f"jenkins plugin {r.name} {r.version}")
            sizes[r.name] = path.stat().st_size
    old = {f.name: f.version for f in lock.files_for(PURPOSE)}
    new_files = to_locked(res, sizes)
    changes = [f"jenkins plugin {f.name}: {old.get(f.name) or 'new'} -> {f.version}"
               for f in new_files if old.get(f.name) != f.version]
    changes += [f"jenkins plugin {n}: removed" for n in old if n not in res.plugins]
    base = parse_reference(declared.image)
    images = [i for i in lock.images if not i.ref.startswith("docker.io/jenkins/jenkins:")]
    prev = next((i for i in lock.images if i.ref == base.tagged), None)
    if prev is not None and prev.digest == base.digest:
        images.append(prev)
    else:
        images.append(LockedImage(ref=base.tagged, digest=base.digest))
        changes.append(f"{base.tagged}: {base.digest}")
    files = [f for f in lock.files if f.purpose != PURPOSE and f.name != CATALOG_NAME]
    new = lock.model_copy(update={"images": images, "files": files + [entry, *new_files]})
    return new, res, changes


# -- review ------------------------------------------------------------------------------------
def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def render_tree(res: Resolution, sizes: Mapping[str, int | None] | None = None) -> str:
    """Top-level plugins with their dependency trees (a plugin already shown is marked `*`),
    then the total."""
    sizes = sizes or {}
    lines = [f"Jenkins {res.core}: {len(res.top_level)} top-level plugins, "
             f"{len(res.plugins)} in the closure"]
    shown: set[str] = set()

    def walk(name: str, depth: int) -> None:
        rel = res.plugins[name]
        size = sizes.get(name)
        again = name in shown
        lines.append(f"{'  ' * depth}{name} {rel.version}"
                     + (f"  ({human(size)})" if size and not again else "")
                     + ("  *" if again else ""))
        if again:
            return
        shown.add(name)
        for dep in res.requires.get(name, []):
            walk(dep, depth + 1)

    for top in res.top_level:
        walk(top, 1)
    known = [s for s in (sizes.get(n) for n in res.plugins) if s]
    if known:
        lines.append(f"total: {len(res.plugins)} plugins, {human(sum(known))}"
                     + ("" if len(known) == len(res.plugins) else
                        f" ({len(res.plugins) - len(known)} without a size)"))
    return "\n".join(lines)


def resolution_from_lock(lock: Lock, catalog: Catalog, declared: Declared | None = None
                         ) -> Resolution:
    """Rebuild the tree view of what the lock holds (for review)."""
    declared = declared or load_declared()
    pinned = {f.name: f.version for f in lock.files_for(PURPOSE)}
    rels = {n: next((r for r in catalog.get(n, []) if r.version == v), None)
            for n, v in pinned.items()}
    missing = sorted(n for n, r in rels.items() if r is None)
    if missing:
        raise FetchError(f"lock plugins not in the catalog: {', '.join(missing)}",
                         hint="run `mockyard lock update` to re-resolve")
    plugins = {n: r for n, r in sorted(rels.items()) if r is not None}
    requires = {n: sorted(d.name for d in r.dependencies if d.name in plugins)
                for n, r in plugins.items()}
    return Resolution(declared.core, plugins, [n for n in declared.plugins if n in plugins],
                      requires)


def names(files: Iterable[LockedFile]) -> list[str]:
    return sorted(f.name for f in files)
