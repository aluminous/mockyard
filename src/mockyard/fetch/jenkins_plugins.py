"""Jenkins plugins: a declared top-level list, resolved into a pinned closure in the lock.

`data/jenkins-plugins.yaml` names the Jenkins core, its base image and the top-level plugins.
`resolve` computes the full dependency closure for that core from the update site's
`plugin-versions.json` (every release of every plugin, with `requiredCore`, dependencies, URL
and sha256): for each plugin the newest release whose `requiredCore` is not newer than the
core and whose required dependencies can be satisfied, then the same for every dependency.
Optional dependencies are followed only when the plugin is in the closure anyway (their
minimum version is then checked too). A declared `name: version` pins a release.

A project adds plugins (topology `jenkins.plugins` / `plugins_file`): the effective request is
the default list plus the additions, resolved with every plugin of the packaged default
closure fixed at its version (unless the project pins it), into the project's lock.

`resolve_into_lock` does nothing when the lock's `jenkins:` section already records this
request (no catalog, no network). Otherwise it reads the catalog (a cached copy of the
document the lock was resolved from, else the current one: upstream replaces it every few
hours, so a pinned sha256 can never be downloaded again), downloads every resolved plugin in
parallel (sha256 verified, size recorded) and replaces the lock's `jenkins-plugin` files,
its `jenkins:` section (request, dependency edges, catalog sha256) and the Jenkins base
image. The image recipe builds from the lock only (`recipes.build_jenkins`).

The update site's per-core update centres (`dynamic-stable-<core>`) only exist for supported
lines (2.479.1 now redirects to a newer one), which is why the resolver works from
`plugin-versions.json` instead.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from mockyard.fetch.errors import FetchError
from mockyard.fetch.lock import (
    LEGACY_CATALOG_FILE,
    Lock,
    LockedFile,
    LockedImage,
    LockedJenkins,
    packaged_lock,
)

log = logging.getLogger("mockyard.fetch")
DECLARED_FILE = Path(__file__).with_name("data") / "jenkins-plugins.yaml"
PLUGIN_VERSIONS_URL = "https://updates.jenkins.io/current/plugin-versions.json"
CATALOG_NAME = LEGACY_CATALOG_FILE
PURPOSE = "jenkins-plugin"


class PluginResolutionError(FetchError):
    """The declared plugins cannot be resolved for this core (the message says why)."""


# -- versions ----------------------------------------------------------------------------------
_TOKEN = re.compile(r"(-?)(\d+|[A-Za-z]+)")


def _tokens(version: str) -> list[tuple[int, int | str]]:
    """(rank, value): rank 2 a number after `.` (or at the start), 1 a number after `-` (a
    build or qualifier number: `0.3.0-13` is below `0.3.0.1-19`, as in Jenkins), 0 a word."""
    out: list[tuple[int, int | str]] = []
    for sep, t in _TOKEN.findall(version):
        out.append(((1 if sep else 2), int(t)) if t.isdigit() else (0, t.lower()))
    return out


def compare_versions(a: str, b: str) -> int:
    """-1, 0 or 1, close to Jenkins's `VersionNumber`: numeric parts numerically, words
    lexicographically, a number above a word, a `.` number above a `-` number at the same
    place; a trailing word (`1.0-beta-1`) sorts before the plain release (`1.0`), a trailing
    number (`1.0.1`, `1.0-1`) after it."""
    ta, tb = _tokens(a), _tokens(b)
    for (rx, x), (ry, y) in zip(ta, tb, strict=False):
        if (rx, x) == (ry, y):
            continue
        if rx != ry:
            return 1 if rx > ry else -1
        return -1 if x < y else 1  # type: ignore[operator]
    if len(ta) == len(tb):
        return 0
    longer, sign = (ta, 1) if len(ta) > len(tb) else (tb, -1)
    rank, _ = longer[min(len(ta), len(tb))]
    return sign if rank else -sign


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


def resolve(declared: Declared, catalog: Catalog, fixed: Mapping[str, str] | None = None
            ) -> Resolution:
    """The closure of `declared` for its core. `fixed` pins plugins wherever they occur (top
    level or dependency): a project resolution pins the default set's closure this way, so
    additions adapt to it instead of moving it."""
    core = declared.core
    fixed = dict(fixed or {})
    pins: dict[str, str | None] = {**fixed, **{k: v for k, v in declared.plugins.items()
                                               if v is not None or k not in fixed}}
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
                if pins.get(d.name) is not None:
                    by = "Mockyard's default set" if d.name in fixed and pins[d.name] == \
                        fixed[d.name] else "the request"
                    return f"needs {d.name} >= {d.version}, {by} pins {d.name} {best.version}"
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


# -- project additions -------------------------------------------------------------------------
_PLUGIN_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def parse_plugin_entry(item: Any, where: str) -> tuple[str, str | None]:
    """`name`, `name:version`, `{name: x, version: y}` or `{x: y}` -> (name, version or None).
    `latest` (plugin manager syntax) means unpinned."""
    name: Any
    version: Any = None
    if isinstance(item, str):
        name, _, version = item.strip().partition(":")
    elif isinstance(item, Mapping) and "name" in item:
        name, version = item.get("name"), item.get("version")
        extra = set(item) - {"name", "version"}
        if extra:
            raise FetchError(f"{where}: unknown key(s) {', '.join(sorted(extra))} in {item!r}")
    elif isinstance(item, Mapping) and len(item) == 1:
        name, version = next(iter(item.items()))
    else:
        raise FetchError(f"{where}: a plugin is `name`, `name:version` or "
                         f"{{name: ..., version: ...}}, not {item!r}")
    name = str(name).strip()
    version = str(version).strip() if version not in (None, "") else None
    if not _PLUGIN_NAME.match(name):
        raise FetchError(f"{where}: {name!r} is not a plugin short name (the `.hpi` file name)")
    if version in ("latest", "experimental"):
        version = None
    return name, version


def parse_plugins_txt(text: str, where: str) -> dict[str, str | None]:
    """The plugin manager's `plugins.txt`: one `name[:version]` per line, `#` comments."""
    out: dict[str, str | None] = {}
    for n, line in enumerate(text.splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        token = line.split()[0]
        name, version = parse_plugin_entry(token, f"{where}:{n}")
        if name in out and out[name] != version:
            raise FetchError(f"{where}:{n}: {name} listed twice ({out[name]} and {version})")
        out[name] = version
    return out


def effective_request(declared: Declared, additions: Mapping[str, str | None]
                      ) -> dict[str, str | None]:
    """The top-level request: the default list plus the project's additions. A project's
    version replaces the default's; a project entry without one keeps the default's pin."""
    out = dict(declared.plugins)
    for name, version in additions.items():
        if version is not None or name not in out:
            out[name] = version
    return dict(sorted(out.items()))


# -- lock --------------------------------------------------------------------------------------
Downloader = Callable[..., Path]


def catalog_shas(*locks: Lock | None) -> list[str]:
    """The catalog documents these locks were resolved from, newest lock first."""
    out: list[str] = []
    for lock in locks:
        if lock is None:
            continue
        if lock.jenkins is not None and lock.jenkins.catalog:
            out.append(lock.jenkins.catalog)
        legacy = next((f for f in lock.files if f.name == LEGACY_CATALOG_FILE), None)
        if legacy is not None and legacy.sha256:
            out.append(legacy.sha256)
    return list(dict.fromkeys(out))


def fetch_catalog(download: Downloader, *, known: Iterable[str] = (),
                  cached: Callable[[str], bool] | None = None, refresh: bool = False,
                  offline: bool = False) -> tuple[Catalog, str]:
    """A catalog document and its sha256 (hex).

    The update site replaces `plugin-versions.json` every few hours, so a recorded sha256 can
    only be served from the cache: one of `known` that is cached is used (the same document as
    the previous resolution); otherwise, or with `refresh`, the current one is fetched. It only
    ever adds releases, so with the default set pinned a newer document changes nothing
    already in a lock."""
    from mockyard.fetch.cache import sha256_file

    path: Path | None = None
    if not refresh and cached is not None:
        for sha in known:
            if cached(f"sha256:{sha}"):
                path = download(PLUGIN_VERSIONS_URL, sha256=sha,
                                what="Jenkins plugin-versions.json (cached)")
                break
    if path is None:
        if offline:
            raise FetchError("offline: the Jenkins plugin catalog (plugin-versions.json) is not "
                             "in the cache, so the plugin set cannot be resolved",
                             hint="run `mockyard lock update` once with network access (the "
                             "lock it writes needs no catalog afterwards)")
        log.info("fetching the Jenkins plugin catalog %s (about 25 MB)", PLUGIN_VERSIONS_URL)
        try:
            path = download(PLUGIN_VERSIONS_URL, what="Jenkins plugin-versions.json",
                            refresh=True)
        except FetchError as e:
            raise FetchError(f"cannot get the Jenkins plugin catalog: {e.message}",
                             hint=e.hint) from None
    return parse_catalog(json.loads(path.read_bytes())), sha256_file(path)[7:]


def lock_core(lock: Lock) -> str | None:
    img = next((i for i in lock.images if i.ref.startswith("docker.io/jenkins/jenkins:")), None)
    return img.ref.split(":", 1)[1].split("-", 1)[0] if img else None


def to_locked(resolution: Resolution, sizes: Mapping[str, int] | None = None
              ) -> list[LockedFile]:
    return [LockedFile(name=r.name, url=r.url, sha256=r.sha256, purpose=PURPOSE,
                       version=r.version, size=(sizes or {}).get(r.name))
            for r in resolution.plugins.values()]


def closure_versions(lock: Lock) -> dict[str, str]:
    return {f.name: f.version or "" for f in lock.files_for(PURPOSE)}


def lock_current(lock: Lock | None, declared: Declared,
                 additions: Mapping[str, str | None], baseline: Lock | None = None
                 ) -> str | None:
    """None when `lock` holds the closure of exactly this request (and, with additions, the
    default set's versions of `baseline`); else why not."""
    if lock is None or not lock.files_for(PURPOSE):
        return "the lock has no Jenkins plugins"
    if lock.jenkins is None:
        return "the lock was written before per-project plugins (no `jenkins:` section)"
    if lock.jenkins.core != declared.core:
        return f"the lock's plugins are for Jenkins {lock.jenkins.core}, not {declared.core}"
    want = effective_request(declared, additions)
    have = lock.jenkins.requested
    if have == want:
        if additions and baseline is not None:
            mine = closure_versions(lock)
            moved = sorted(f"{n} {mine.get(n) or 'missing'} -> {v}"
                           for n, v in closure_versions(baseline).items()
                           if additions.get(n) is None and mine.get(n) != v)
            if moved:
                return ("Mockyard's default plugin set changed since the lock was written: "
                        + ", ".join(moved[:5]) + (" ..." if len(moved) > 5 else ""))
        return None
    added = sorted(set(want) - set(have))
    removed = sorted(set(have) - set(want))
    changed = sorted(n for n in set(want) & set(have) if want[n] != have[n])
    moved = [f"{n} {have[n] or 'newest'} -> {want[n] or 'newest'}" for n in changed]
    parts = ([f"added {', '.join(added)}"] if added else []) + (
        [f"removed {', '.join(removed)}"] if removed else []) + (
        [f"changed {', '.join(moved)}"] if moved else [])
    return "the requested plugins changed since the lock was written: " + "; ".join(parts)


def download_plugins(download: Downloader, releases: Iterable[Release | LockedFile], *,
                     workers: int = 6) -> dict[str, int]:
    """Download (or find in the cache) every plugin, `workers` at a time; returns the sizes.
    Logs one progress line per plugin downloaded and a summary."""
    items = list(releases)
    done = 0
    lock = threading.Lock()
    t0 = time.monotonic()

    def one(r: Release | LockedFile) -> tuple[str, int]:
        nonlocal done
        size = r.size if isinstance(r, LockedFile) else None
        start = time.monotonic()
        path = download(r.url, sha256=r.sha256, size=size,
                        what=f"jenkins plugin {r.name} {r.version}")
        got = path.stat().st_size
        with lock:
            done += 1
            if time.monotonic() - start > 0.5:  # a real download, not a cache hit
                log.info("jenkins plugins: %d/%d %s %s (%s, %.1fs)", done, len(items),
                         r.name, r.version, human(got), time.monotonic() - start)
        return r.name, got

    with ThreadPoolExecutor(max_workers=workers) as ex:
        sizes = dict(ex.map(one, items))
    if time.monotonic() - t0 > 1:
        log.info("jenkins plugins: %d in the cache (%s, %.1fs)", len(items),
                 human(sum(sizes.values())), time.monotonic() - t0)
    return sizes


def resolve_into_lock(lock: Lock, download: Downloader, *, refresh: bool = False,
                      declared: Declared | None = None,
                      additions: Mapping[str, str | None] | None = None,
                      baseline: Lock | None = None, cached: Callable[[str], bool] | None = None,
                      offline: bool = False, fetch_plugins: bool = True
                      ) -> tuple[Lock, Resolution | None, list[str]]:
    """Resolve the effective request (the default list plus `additions`) into `lock`,
    replacing its `jenkins-plugin` files, its `jenkins:` section and the Jenkins base image.
    Returns the new lock, the resolution (None when the lock was already current: then no
    catalog is read) and a list of changes.

    With `additions`, every plugin of `baseline`'s closure (the packaged default lock) keeps
    its version unless the project pins it: additions adapt to the default set, never move
    it (docs/jenkins.md, "Conflicts")."""
    from mockyard.fetch.oci import parse_reference

    declared = declared or load_declared()
    additions = dict(additions or {})
    if additions and baseline is None:
        baseline = packaged_lock()
    if not refresh and lock_current(lock, declared, additions, baseline) is None:
        return lock, None, []
    request = effective_request(declared, additions)
    fixed: dict[str, str] = {}
    if additions and baseline is not None:
        fixed = {n: v for n, v in closure_versions(baseline).items()
                 if additions.get(n) is None}
    catalog, sha = fetch_catalog(download, known=catalog_shas(lock, baseline), cached=cached,
                                 refresh=refresh, offline=offline)
    res = resolve(Declared(declared.core, declared.image, request), catalog, fixed)
    sizes = download_plugins(download, res.plugins.values()) if fetch_plugins else {}
    old = closure_versions(lock)
    new_files = to_locked(res, sizes)
    changes = [f"jenkins plugin {f.name}: {old.get(f.name) or 'new'} -> {f.version}"
               for f in new_files if old.get(f.name) != f.version]
    changes += [f"jenkins plugin {n}: removed" for n in old if n not in res.plugins]
    base_ref = parse_reference(declared.image)
    images = [i for i in lock.images if not i.ref.startswith("docker.io/jenkins/jenkins:")]
    prev = next((i for i in lock.images if i.ref == base_ref.tagged), None)
    if prev is not None and prev.digest == base_ref.digest:
        images.append(prev)
    else:
        images.append(LockedImage(ref=base_ref.tagged, digest=base_ref.digest))
        changes.append(f"{base_ref.tagged}: {base_ref.digest}")
    files = [f for f in lock.files if f.purpose != PURPOSE and f.name != LEGACY_CATALOG_FILE]
    # `added`: what the project brings beyond the default closure (new plugins, other pins).
    default = closure_versions(baseline) if baseline is not None else {}
    added = sorted(n for n, v in additions.items()
                   if n not in default or (v is not None and v != default[n]))
    section = LockedJenkins(core=declared.core, requested=request, added=added, catalog=sha,
                            requires=res.requires)
    new = lock.model_copy(update={"images": images, "files": files + new_files,
                                  "jenkins": section})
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




def resolution_from_lock(lock: Lock, declared: Declared | None = None) -> Resolution:
    """The tree view of what the lock holds, from the lock alone (no catalog, no network)."""
    declared = declared or load_declared()
    if lock.jenkins is None:
        raise FetchError("the lock has no `jenkins:` section (written by an older Mockyard)",
                         hint="run `mockyard lock update` (with `-f <topology>` for a "
                         "project) once to rewrite it")
    plugins = {f.name: Release(name=f.name, version=f.version or "", url=f.url,
                               sha256=f.sha256 or "", required_core="")
               for f in sorted(lock.files_for(PURPOSE), key=lambda f: f.name)}
    requires = {n: [d for d in lock.jenkins.requires.get(n, []) if d in plugins]
                for n in plugins}
    return Resolution(lock.jenkins.core, plugins,
                      [n for n in lock.jenkins.requested if n in plugins], requires)


def names(files: Iterable[LockedFile]) -> list[str]:
    return sorted(f.name for f in files)
