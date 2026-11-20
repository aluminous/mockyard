"""Lock file: every pinned artifact an environment needs (YAML).

```yaml
version: 1
images:
  - ref: docker.io/library/nginx:1.27.5-alpine
    digest: sha256:65645c...          # what the tag resolved to (index or manifest)
    platforms:                        # platform -> platform manifest digest
      linux/arm64: sha256:63ffc0...
      linux/amd64: sha256:62223d...
files:
  - name: kubectl
    url: https://dl.k8s.io/release/v1.31.14/bin/linux/arm64/kubectl
    sha256: 3abb0c...
    size: 56885400
    purpose: tool                     # see FILE_PURPOSES
    platform: linux/arm64             # omitted when platform-independent
    version: v1.31.14
git:                                  # GHES `source:` repositories (docs/fetch.md, "Git sources")
  - repository: acme/templates
    source: git@git.example.com:acme/templates.git
    patterns: {branches: [main, 'release/.*'], tags: ['v\\d+'], unpinned: ['release/.*']}
    branches: {main: 1f0c..., release/2.x: 77aa...}
    tags:
      v1: {object: 9e21..., commit: 1f0c...}   # annotated: the tag object and its commit
    unpinned: [release/2.x]
```

`update_lock` pins what is not pinned yet (tags to digests, platforms to manifest digests,
unpinned files to sha256). `fetch_lock` puts everything into the cache, `verify_lock` checks
the cache against the lock, `lock_blobs` lists the cache blobs a lock needs (for bundles).
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from mockyard.fetch.cache import Cache, normalize_digest, sha256_file
from mockyard.fetch.errors import FetchError
from mockyard.fetch.gitsource import LockedGitRepo, cached_bundle, verify_entry
from mockyard.fetch.oci import RegistryClient, parse_platform, parse_reference

FILE_PURPOSES = (
    "kind-binary",
    "helm-chart",
    "manifest",
    "jenkins-plugin",
    "python-wheel",
    "os-package",
    "tool",
    "other",
)
VERSIONED_PURPOSES = frozenset({"kind-binary", "helm-chart", "manifest"})
"""Files whose version is part of their identity (see `LockedFile.key`)."""
LEGACY_CATALOG_FILE = "jenkins-plugin-versions"
"""Locks written before the `jenkins:` section listed the update-site catalog as a file. The
upstream document is replaced daily, so its pinned sha256 cannot be fetched again: such an
entry is ignored by fetch, verify and bundles."""
DEFAULT_LOCK_NAME = "mockyard.lock.yaml"
PACKAGED_LOCK = Path(__file__).with_name("data") / "default.lock.yaml"


class LockedImage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ref: str
    digest: str | None = None
    platforms: dict[str, str] = Field(default_factory=dict)
    only_platforms: list[str] | None = None
    """Node platforms this image is needed for (None: every platform of the lock). Istio
    1.10's official images exist for linux/amd64 only; the published pilot image that
    replaces them is only needed on linux/arm64."""

    @field_validator("only_platforms")
    @classmethod
    def _only(cls, v: list[str] | None) -> list[str] | None:
        return sorted({str(parse_platform(p)) for p in v}) if v is not None else None

    def wanted(self, platform: str) -> bool:
        return self.only_platforms is None or platform in self.only_platforms

    @field_validator("ref")
    @classmethod
    def _ref(cls, v: str) -> str:
        r = parse_reference(v)
        if r.digest:
            raise ValueError("put the digest in `digest`, not in `ref`")
        return r.tagged

    @field_validator("digest")
    @classmethod
    def _digest(cls, v: str | None) -> str | None:
        return normalize_digest(v) if v else None

    @field_validator("platforms")
    @classmethod
    def _platforms(cls, v: dict[str, str]) -> dict[str, str]:
        return {str(parse_platform(k)): normalize_digest(d) for k, d in sorted(v.items())}

    @property
    def pinned_ref(self) -> str:
        return f"{self.ref}@{self.digest}" if self.digest else self.ref


class LockedFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    url: str
    sha256: str | None = None
    size: int | None = None
    purpose: str = "other"
    platform: str | None = None
    host_platform: str | None = None
    """For host binaries (the Kind CLI): `<os>-<arch>` of the machine running mockyard."""
    version: str | None = None

    @field_validator("host_platform")
    @classmethod
    def _host(cls, v: str | None) -> str | None:
        if v is not None and not re.match(r"^[a-z0-9]+-[a-z0-9_]+$", v):
            raise ValueError("host_platform must look like darwin-arm64 or linux-amd64")
        return v

    @field_validator("sha256")
    @classmethod
    def _sha(cls, v: str | None) -> str | None:
        return normalize_digest(v)[7:] if v else None

    @field_validator("purpose")
    @classmethod
    def _purpose(cls, v: str) -> str:
        if v not in FILE_PURPOSES:
            raise ValueError(f"purpose must be one of {', '.join(FILE_PURPOSES)}")
        return v

    @field_validator("platform")
    @classmethod
    def _platform(cls, v: str | None) -> str | None:
        return str(parse_platform(v)) if v else None

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        if not v.startswith(("https://", "http://")):
            raise ValueError("url must be http(s)")
        return v

    @property
    def digest(self) -> str | None:
        return f"sha256:{self.sha256}" if self.sha256 else None

    def key(self) -> tuple[str, str]:
        # A mixed modern/legacy topology needs two Kind CLIs, two Rollouts install.yaml, ...:
        # same name, different versions. Their version is part of the key.
        versioned = self.purpose in VERSIONED_PURPOSES and self.version
        name = f"{self.name}@{self.version}" if versioned else self.name
        return name, self.platform or self.host_platform or ""

    @property
    def label(self) -> str:
        where = self.platform or self.host_platform
        return self.name + (f" {self.version}" if self.version else "") + (
            f" ({where})" if where else "")


class LockedDerived(BaseModel):
    """An image Mockyard builds from cached inputs (recipes): the digest a rebuild must give."""

    model_config = ConfigDict(extra="forbid")

    recipe: str
    name: str
    platform: str
    manifest_digest: str

    @field_validator("manifest_digest")
    @classmethod
    def _digest(cls, v: str) -> str:
        return normalize_digest(v)

    @field_validator("platform")
    @classmethod
    def _platform(cls, v: str) -> str:
        return str(parse_platform(v))


class LockedJenkins(BaseModel):
    """What the lock's `jenkins-plugin` files were resolved from (docs/jenkins.md): the
    effective top-level request (Mockyard's default list plus the project's additions), the
    closure's dependency edges (so reviewing the closure needs no catalog) and the sha256 of
    the update-site catalog the resolution used (informational: upstream replaces it)."""

    model_config = ConfigDict(extra="forbid")

    core: str
    requested: dict[str, str | None]
    """Top-level plugin -> pinned version (None: the newest compatible one)."""
    added: list[str] = Field(default_factory=list)
    """The project's own additions (topology `jenkins.plugins` / `plugins_file`)."""
    catalog: str | None = None
    requires: dict[str, list[str]] = Field(default_factory=dict)


class Lock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = 1
    images: list[LockedImage] = Field(default_factory=list)
    files: list[LockedFile] = Field(default_factory=list)
    derived: list[LockedDerived] = Field(default_factory=list)
    git: list[LockedGitRepo] = Field(default_factory=list)
    """GHES repositories seeded from a real git repository (`source:` in ghes.yaml)."""
    jenkins: LockedJenkins | None = None
    """How the `jenkins-plugin` files were resolved (None: a lock without Jenkins)."""

    @field_validator("version")
    @classmethod
    def _version(cls, v: int) -> int:
        if v != 1:
            raise ValueError("only lock version 1 is supported")
        return v

    def files_for(self, purpose: str) -> list[LockedFile]:
        return [f for f in self.files if f.purpose == purpose]

    def image(self, ref: str) -> LockedImage | None:
        tagged = parse_reference(ref).tagged
        return next((i for i in self.images if i.ref == tagged), None)

    def git_repo(self, repository: str) -> LockedGitRepo | None:
        key = repository.lower()
        return next((g for g in self.git if g.repository.lower() == key), None)

    def derived_for(self, recipe: str, platform: str) -> LockedDerived | None:
        return next((d for d in self.derived if d.recipe == recipe and d.platform == platform),
                    None)

    def merge(self, other: Lock) -> Lock:
        """Add entries of `other` that this lock does not have (same ref / name+platform)."""
        refs = {i.ref for i in self.images}
        keys = {f.key() for f in self.files}
        dkeys = {(d.recipe, d.platform) for d in self.derived}
        images = self.images + [i for i in other.images if i.ref not in refs]
        files = self.files + [f for f in other.files if f.key() not in keys]
        derived = self.derived + [d for d in other.derived if (d.recipe, d.platform) not in dkeys]
        repos = {g.repository.lower() for g in self.git}
        git = self.git + [g for g in other.git if g.repository.lower() not in repos]
        return Lock(images=images, files=files, derived=derived, git=git,
                    jenkins=self.jenkins or other.jenkins)


def load_lock(path: Path) -> Lock:
    try:
        raw = yaml.safe_load(path.read_text()) or {}
    except FileNotFoundError:
        raise FetchError(f"lock file {path} does not exist",
                         hint="create it with `mockyard lock update --lock <file>`") from None
    except yaml.YAMLError as e:
        raise FetchError(f"lock file {path} is not valid YAML: {e}") from None
    try:
        return Lock.model_validate(raw)
    except ValidationError as e:
        problems = "; ".join(f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}"
                             for err in e.errors())
        raise FetchError(f"invalid lock file {path}: {problems}",
                         hint="a lock written by another Mockyard version may carry entries "
                         "this one does not know: remove them (or the file) and run `mockyard "
                         "lock update` again") from None


def dump_lock(lock: Lock) -> str:
    data: dict[str, Any] = {"version": lock.version, "images": [], "files": []}
    if lock.derived:
        data["derived"] = [d.model_dump() for d in
                           sorted(lock.derived, key=lambda x: (x.recipe, x.platform))]
    for i in sorted(lock.images, key=lambda x: x.ref):
        data["images"].append(i.model_dump(exclude_none=True, exclude_defaults=False))
    for f in sorted(lock.files, key=lambda x: (x.purpose, x.name, x.platform or "",
                                               x.host_platform or "")):
        data["files"].append(f.model_dump(exclude_none=True, exclude_defaults=True))
    if lock.git:
        data["git"] = [g.model_dump(exclude_none=True) for g in
                       sorted(lock.git, key=lambda g: g.repository.lower())]
    if lock.jenkins is not None:
        j = lock.jenkins.model_dump(exclude_none=True)
        j["requested"] = dict(sorted(j["requested"].items()))
        j["requires"] = {k: sorted(v) for k, v in sorted(j["requires"].items())}
        data["jenkins"] = j
    return yaml.safe_dump(data, sort_keys=False, default_flow_style=False, width=200)


def save_lock(lock: Lock, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text("# mockyard lock file: pinned artifacts (written by `mockyard lock update`)\n"
                   + dump_lock(lock))
    os.replace(tmp, path)


def packaged_lock() -> Lock:
    return load_lock(PACKAGED_LOCK)


# ------------------------------------------------------------------------------ operations


@dataclass
class LockReport:
    ok: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    bytes_downloaded: int = 0
    seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {"ok": not self.problems, "verified": self.ok, "changed": self.changed,
                "problems": self.problems, "bytes_downloaded": self.bytes_downloaded,
                "seconds": round(self.seconds, 2)}


def _wanted(platforms: Sequence[str] | None, item_platform: str | None) -> bool:
    return item_platform is None or platforms is None or item_platform in platforms


def file_wanted(f: LockedFile, platforms: Sequence[str] | None,
                hosts: Sequence[str] | None = None) -> bool:
    """A file is needed for these node platforms and host platforms (None: all of them)."""
    if f.host_platform is not None:
        return hosts is None or f.host_platform in hosts
    return _wanted(platforms, f.platform)


def update_lock(
    lock: Lock,
    client: RegistryClient,
    *,
    platforms: Sequence[str],
    refresh: bool = False,
) -> tuple[Lock, LockReport]:
    """Pin what is unpinned: image tags -> digests (all of them with `refresh`), the platform
    manifests of `platforms`, unpinned files -> sha256 (downloads them)."""
    report = LockReport()
    images = []
    for img in lock.images:
        new = img.model_copy(deep=True)
        wanted = [p for p in platforms if img.wanted(p)]
        if refresh or not img.digest or any(p not in img.platforms for p in wanted):
            ref = parse_reference(img.ref if refresh or not img.digest else img.pinned_ref)
            resolved = client.resolve(ref)
            if new.digest != resolved.digest:
                report.changed.append(f"{img.ref}: {new.digest or 'unpinned'} -> "
                                      f"{resolved.digest}")
                new.digest = resolved.digest
                new.platforms = {}
            for p in wanted:
                if p in resolved.platforms:
                    if new.platforms.get(p) != resolved.platforms[p]:
                        new.platforms[p] = resolved.platforms[p]
                        report.changed.append(f"{img.ref} {p}: {resolved.platforms[p]}")
                else:
                    report.problems.append(f"{img.ref}: no {p} image (has "
                                           f"{', '.join(sorted(resolved.platforms))})")
            new.platforms = dict(sorted(new.platforms.items()))
        images.append(new)
    files = []
    for f in lock.files:
        new_f = f.model_copy(deep=True)
        if not f.sha256:
            path = client.fetcher.download(f.url, what=f.name, refresh=True)
            new_f.sha256 = sha256_file(path)[7:]
            new_f.size = path.stat().st_size
            report.changed.append(f"{f.name}: sha256 {new_f.sha256}")
        files.append(new_f)
    return Lock(images=images, files=files, derived=lock.derived, git=lock.git,
                jenkins=lock.jenkins), report


def fetch_lock(
    lock: Lock,
    client: RegistryClient,
    *,
    platforms: Sequence[str],
    purposes: Iterable[str] | None = None,
    hosts: Sequence[str] | None = None,
) -> LockReport:
    """Put every image (for `platforms`) and every file of the lock into the cache."""
    start = time.monotonic()
    _, before = client.fetcher.stats.snapshot()
    report = LockReport()
    for img in lock.images:
        if not img.digest:
            report.problems.append(f"{img.ref}: not pinned (run `mockyard lock update`)")
            continue
        for p in platforms:
            if not img.wanted(p):
                continue
            if p not in img.platforms:
                report.problems.append(f"{img.ref}: no pinned {p} manifest "
                                       "(run `mockyard lock update --platform ...`)")
                continue
            pulled = client.pull(img.pinned_ref, p)
            if pulled.manifest_digest != img.platforms[p]:
                report.problems.append(f"{img.ref} {p}: index points at "
                                       f"{pulled.manifest_digest}, lock says {img.platforms[p]}")
            else:
                report.ok.append(f"{img.ref} {p}")
    wanted_purposes = set(purposes) if purposes is not None else None
    for f in lock.files:
        if wanted_purposes is not None and f.purpose not in wanted_purposes:
            continue
        if not file_wanted(f, platforms, hosts) or f.name == LEGACY_CATALOG_FILE:
            continue
        if not f.sha256:
            report.problems.append(f"{f.name}: no sha256 (run `mockyard lock update`)")
            continue
        client.fetcher.download(f.url, sha256=f.sha256, size=f.size, what=f.label)
        report.ok.append(f.label)
    _, after = client.fetcher.stats.snapshot()
    report.bytes_downloaded = after - before
    report.seconds = time.monotonic() - start
    return report


def lock_blobs(
    lock: Lock, cache: Cache, *, platforms: Sequence[str], strict: bool = True,
    hosts: Sequence[str] | None = None,
) -> tuple[dict[str, str], list[str]]:
    """Cache blobs a lock needs: digest -> what it is. Also returns problems (missing)."""
    blobs: dict[str, str] = {}
    missing: list[str] = []

    def need(digest: str, what: str) -> bool:
        if cache.has(digest):
            blobs.setdefault(digest, what)
            return True
        missing.append(f"{what}: {digest} not in the cache")
        return False

    for img in lock.images:
        if not img.digest:
            missing.append(f"{img.ref}: not pinned")
            continue
        need(img.digest, f"{img.ref} index")
        for p in platforms:
            if not img.wanted(p):
                continue
            md = img.platforms.get(p)
            if not md:
                missing.append(f"{img.ref}: no pinned {p} manifest")
                continue
            if not need(md, f"{img.ref} {p} manifest"):
                continue
            try:
                manifest = cache.read_json(md)
                config = manifest["config"]["digest"]
            except (ValueError, KeyError, TypeError):
                missing.append(f"{img.ref} {p} manifest: {md} is corrupt (not a manifest)")
                continue
            need(config, f"{img.ref} {p} config")
            for i, layer in enumerate(manifest.get("layers", [])):
                need(layer["digest"], f"{img.ref} {p} layer {i}")
    for f in lock.files:
        if not file_wanted(f, platforms, hosts) or f.name == LEGACY_CATALOG_FILE:
            continue
        if not f.digest:
            missing.append(f"{f.name}: no sha256")
            continue
        need(f.digest, f.label)
    for g in lock.git:
        digest = cached_bundle(g, cache) if g.resolved else None
        if digest is None:
            missing.append(f"{g.label}: " + ("not resolved" if not g.resolved
                                              else "its git bundle is not in the cache"))
        else:
            blobs.setdefault(digest, f"{g.label} bundle")
    if strict and missing:
        raise FetchError(
            f"the cache is missing {len(missing)} artifact(s) of the lock, first: {missing[0]}",
            hint="run `mockyard fetch --lock <lock>` for the same platforms first",
        )
    return blobs, missing


def verify_lock(
    lock: Lock, cache: Cache, *, platforms: Sequence[str], deep: bool = True,
    hosts: Sequence[str] | None = None,
) -> LockReport:
    """Check that the cache holds every artifact of the lock and (deep) that each still hashes
    to its digest."""
    start = time.monotonic()
    report = LockReport()
    blobs, missing = lock_blobs(lock, cache, platforms=platforms, strict=False, hosts=hosts)
    report.problems.extend(missing)
    for g in lock.git:
        if cached_bundle(g, cache) is not None:
            problem = verify_entry(g, cache)
            if problem:
                report.problems.append(f"{g.label}: {problem}")
    for digest, what in sorted(blobs.items(), key=lambda kv: kv[1]):
        if deep and not cache.verify(digest):
            report.problems.append(f"{what}: {digest} is corrupt (hash differs)")
        else:
            report.ok.append(what)
    report.seconds = time.monotonic() - start
    return report


def blob_owner_map(lock: Lock) -> dict[str, str]:
    """url -> digest for every pinned file (bundle index)."""
    return {f.url: f"sha256:{f.sha256}" for f in lock.files if f.sha256}


def image_ref_map(lock: Lock) -> dict[str, str]:
    """tagged ref -> digest for every pinned image (bundle index)."""
    return {i.ref: i.digest for i in lock.images if i.digest}


def default_lock_path(workspace: Path) -> Path:
    return workspace / DEFAULT_LOCK_NAME


def new_lock_from(path: Path, seed: Lock | None = None) -> Lock:
    """The lock at `path`, or (if absent) a copy of the packaged default."""
    if path.is_file():
        return load_lock(path)
    return (seed or packaged_lock()).model_copy(deep=True)


__all__ = [
    "FILE_PURPOSES",
    "Lock",
    "LockReport",
    "LockedDerived",
    "LockedFile",
    "LockedImage",
    "LockedJenkins",
    "dump_lock",
    "file_wanted",
    "fetch_lock",
    "load_lock",
    "lock_blobs",
    "save_lock",
    "update_lock",
    "verify_lock",
]
