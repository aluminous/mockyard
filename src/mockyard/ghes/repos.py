"""Repository metadata and the bare repositories on disk.

Layout under the data directory::

    <data>/repos/<owner>/<name>.git    bare repositories (GIT_PROJECT_ROOT for http-backend)
    <data>/hooks/post-receive          shared hook (core.hooksPath)
    <data>/tmp/                        index files, push files

Metadata (ids, visibility, default branch, ...) lives in memory; git data lives on disk.
"""

from __future__ import annotations

import asyncio
import base64
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from mockyard.ghes.gitexec import Git, GitBinary, run_git_plain
from mockyard.ghes.plumbing import SHA_RE, Change, GitRepo, Person

OwnerType = Literal["User", "Organization"]

SEED_PERSON = ("Mockyard Seed", "seed@mockyard.invalid")


def legacy_node_id(type_name: str, ident: str | int) -> str:
    """GitHub's legacy global node id: base64 of ``0<len>:<Type><id>`` (``MDQ6VXNlcjE=``)."""
    raw = f"0{len(type_name)}:{type_name}{ident}"
    return base64.b64encode(raw.encode()).decode()


@dataclass
class RepoMeta:
    id: int
    owner: str
    owner_id: int
    owner_type: OwnerType
    name: str
    visibility: str
    default_branch: str
    created_at: str
    updated_at: str
    pushed_at: str
    description: str | None = None
    homepage: str | None = None
    topics: list[str] = field(default_factory=list)
    archived: bool = False
    has_issues: bool = True
    has_projects: bool = True
    has_wiki: bool = True

    @property
    def private(self) -> bool:
        return self.visibility != "public"

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"

    @property
    def key(self) -> str:
        return self.full_name.lower()

    @property
    def node_id(self) -> str:
        return legacy_node_id("Repository", self.id)

    def summary(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "node_id": self.node_id,
            "full_name": self.full_name,
            "owner": self.owner,
            "name": self.name,
            "private": self.private,
            "visibility": self.visibility,
            "default_branch": self.default_branch,
            "description": self.description,
            "archived": self.archived,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "pushed_at": self.pushed_at,
        }


REPO_CONFIG = """[http]
\treceivepack = true
[core]
\thooksPath = {hooks}
\tlogAllRefUpdates = true
[uploadpack]
\tallowFilter = true
\tallowAnySHA1InWant = true
[receive]
\tadvertisePushOptions = true
\tautogc = false
[gc]
\tauto = 0
\tautoDetach = false
[maintenance]
\tauto = false
"""
"""Appended to a live repository's ``git init`` config. Automatic housekeeping is off: a live
repository borrows the baseline's objects (alternates) and is thrown away on reset, so there is
nothing to collect, and a detached ``gc --auto`` must never race a reset."""

STORE_CONFIG = """[core]
\thooksPath = /dev/null
\trepositoryformatversion = 1
[extensions]
\tpreciousObjects = true
[gc]
\tauto = 0
[maintenance]
\tauto = false
"""
"""Appended to a baseline object store's config once it is built: no hooks, no automatic
housekeeping, and ``preciousObjects``: git refuses ``prune`` and ``repack -d`` in it, and a
manual ``gc`` there deletes nothing."""

BUNDLE_SIGNATURES = (b"# v2 git bundle\n", b"# v3 git bundle\n")
BUNDLE_REF_PREFIXES = ("refs/heads/", "refs/tags/")
_MAX_BUNDLE_HEADER = 64 * 1024 * 1024


class BundleError(ValueError):
    """A seed bundle is missing, unreadable or not usable as a seed."""


@dataclass(frozen=True)
class BundleHeader:
    path: Path
    version: int
    refs: dict[str, str]
    """Every ``refs/heads/*`` and ``refs/tags/*`` the bundle carries (name -> object id)."""
    ignored: tuple[str, ...]
    """Other refs in the bundle (``HEAD``, ``refs/remotes/*``, ...): not imported."""

    @property
    def branches(self) -> list[str]:
        return sorted(r[len("refs/heads/"):] for r in self.refs if r.startswith("refs/heads/"))


def read_bundle_header(path: Path) -> BundleHeader:
    """Parse a ``git bundle`` header (v2 or v3) without running git.

    Raises :class:`BundleError` for a missing or unreadable file, a file that is not a bundle,
    an incremental bundle (prerequisite commits) and a v3 bundle with a ``filter`` (partial)
    or a non-SHA-1 ``object-format`` capability."""
    if not path.is_file():
        raise BundleError(f"seed bundle {path} does not exist or is not a file")
    try:
        with path.open("rb") as fh:
            first = fh.readline(64)
            if first not in BUNDLE_SIGNATURES:
                raise BundleError(f"seed bundle {path} is not a git bundle (v2 or v3)")
            version = 2 if first == BUNDLE_SIGNATURES[0] else 3
            refs: dict[str, str] = {}
            ignored: list[str] = []
            read = len(first)
            while True:
                line = fh.readline()
                read += len(line)
                if not line or read > _MAX_BUNDLE_HEADER:
                    raise BundleError(f"seed bundle {path}: truncated header")
                if line == b"\n":
                    break
                text = line.decode("utf-8", "surrogateescape").rstrip("\n")
                if text.startswith("@"):
                    key, _, value = text[1:].partition("=")
                    if key == "object-format" and value != "sha1":
                        raise BundleError(
                            f"seed bundle {path}: object format {value} is not supported (sha1)"
                        )
                    if key == "filter":
                        raise BundleError(
                            f"seed bundle {path}: a filtered (partial) bundle cannot seed a "
                            "repository"
                        )
                    continue
                if text.startswith("-"):
                    raise BundleError(
                        f"seed bundle {path} needs prerequisite commits (an incremental "
                        "bundle); create it with complete history"
                    )
                sha, _, name = text.partition(" ")
                if not SHA_RE.match(sha) or not name:
                    raise BundleError(f"seed bundle {path}: malformed header line {text!r}")
                if name.startswith(BUNDLE_REF_PREFIXES):
                    refs[name] = sha
                else:
                    ignored.append(name)
    except OSError as exc:
        raise BundleError(f"seed bundle {path} cannot be read: {exc}") from exc
    return BundleHeader(path, version, refs, tuple(ignored))


def check_bundle(path: Path, default_branch: str) -> BundleHeader:
    """:func:`read_bundle_header`, plus: ``default_branch`` must be one of its branches."""
    header = read_bundle_header(path)
    if default_branch not in header.branches:
        listed = ", ".join(header.branches) if header.branches else "none"
        raise BundleError(
            f"default_branch {default_branch!r} is not a branch of seed bundle {path} "
            f"(its branches: {listed})"
        )
    return header


async def seed_from_bundle(
    binary: GitBinary, git_dir: Path, bundle: Path, *, default_branch: str
) -> dict[str, str]:
    """Import every branch and tag of ``bundle`` into the bare repository ``git_dir`` (made by
    ``git init --bare``, still empty), with their real object ids and full history; annotated
    tags stay tag objects. Other refs in the bundle are ignored. ``HEAD`` is pointed at
    ``default_branch``, which must be one of the bundle's branches.

    Runs ``git fetch`` from the bundle file with the emulator's isolated environment (no
    user/system config); a bundle carries no hooks or config, and the target repository runs
    none. Returns the imported refs (name -> object id). Raises :class:`BundleError`."""
    header = check_bundle(bundle, default_branch)
    git = Git(binary, git_dir)
    if header.refs:
        code, _, err = await git.run_full(
            "-c", "core.hooksPath=/dev/null",
            "-c", "fetch.fsckObjects=false",
            "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--update-head-ok",
            "--no-auto-gc", "--no-auto-maintenance", "--no-recurse-submodules",
            "--end-of-options", str(bundle.resolve()),
            "refs/heads/*:refs/heads/*", "refs/tags/*:refs/tags/*",
        )
        if code != 0:
            message = err.decode("utf-8", "replace").strip().splitlines()
            raise BundleError(
                f"seed bundle {bundle} could not be imported: "
                f"{message[-1] if message else f'git fetch exit {code}'}"
            )
    await git.run("symbolic-ref", "HEAD", f"refs/heads/{default_branch}")
    out = await git.text("for-each-ref", "--format=%(refname) %(objectname)", "refs/heads/",
                         "refs/tags/")
    refs = {name: sha for name, sha in (line.split(" ", 1) for line in out.splitlines() if line)}
    if refs != header.refs:
        raise BundleError(f"seed bundle {bundle}: imported refs differ from its header")
    return refs


class RepoStore:
    def __init__(self, binary: GitBinary, data_dir: Path) -> None:
        self.binary = binary
        self.data_dir = data_dir
        self.root = data_dir / "repos"
        self.hooks_dir = data_dir / "hooks"
        self.tmp_dir = data_dir / "tmp"
        self._repos: dict[str, RepoMeta] = {}
        self._locks: dict[int, asyncio.Lock] = {}

    # -------------------------------------------------------------------------- metadata

    def get(self, owner: str, name: str) -> RepoMeta | None:
        if name.endswith(".git"):
            name = name[:-4]
        return self._repos.get(f"{owner}/{name}".lower())

    def all(self) -> list[RepoMeta]:
        return sorted(self._repos.values(), key=lambda r: r.id)

    def lock(self, repo: RepoMeta) -> asyncio.Lock:
        lock = self._locks.get(repo.id)
        if lock is None:
            lock = self._locks[repo.id] = asyncio.Lock()
        return lock

    def path(self, repo: RepoMeta) -> Path:
        return self.root / repo.owner / f"{repo.name}.git"

    def git(self, repo: RepoMeta) -> GitRepo:
        return GitRepo(self.binary, self.path(repo), self.tmp_dir)

    # ------------------------------------------------------------------------------ disk

    async def wipe(self) -> None:
        """Remove every repository (and temp files) from disk and forget all metadata."""
        self._repos.clear()
        self._locks.clear()
        await asyncio.to_thread(_rmtree, self.root)
        await asyncio.to_thread(_rmtree, self.tmp_dir)
        await asyncio.to_thread(self.root.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(self.tmp_dir.mkdir, parents=True, exist_ok=True)

    async def _init_bare(self, path: Path, default_branch: str) -> str:
        """``git init --bare`` (removing whatever is at ``path``); returns its config text."""
        if path.exists():
            await asyncio.to_thread(_rmtree, path)
        await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
        await run_git_plain(
            self.binary,
            "init",
            "--bare",
            "--quiet",
            f"--initial-branch={default_branch}",
            str(path),
        )
        return await asyncio.to_thread((path / "config").read_text)

    def _live_config(self, base: str) -> str:
        return base + REPO_CONFIG.format(hooks=str(self.hooks_dir.resolve()))

    async def create(self, meta: RepoMeta) -> GitRepo:
        """A new, empty live repository (not seeded: created through the API)."""
        path = self.path(meta)
        base = await self._init_bare(path, meta.default_branch)

        def write() -> None:
            (path / "config").write_text(self._live_config(base))
            # A fresh bare repo's description file is the gitweb placeholder; keep it empty.
            (path / "description").write_text("")

        await asyncio.to_thread(write)
        self._repos[meta.key] = meta
        return self.git(meta)

    # ------------------------------------------------------------------------ baseline

    async def init_baseline_repo(
        self, baseline: Baseline, owner: str, name: str, default_branch: str
    ) -> tuple[GitRepo, str]:
        """Create the (empty) object-store repository of one seeded repository in a baseline
        that is being built. Returns it and its ``git init`` config, for
        :meth:`finish_baseline_repo`."""
        path = baseline.store_path(owner, name)
        base = await self._init_bare(path, default_branch)
        return GitRepo(self.binary, path, self.tmp_dir), base

    async def finish_baseline_repo(
        self, baseline: Baseline, owner: str, name: str, base_config: str
    ) -> None:
        """Seal a seeded object-store repository and write the skeleton its live copies start
        from.

        The store gets its objects in one pack (with a commit-graph), its refs packed, and a
        config without hooks or housekeeping and with ``extensions.preciousObjects`` (git then
        refuses to delete objects from it: no prune, no ``repack -d``). The skeleton
        (``<baseline>/live/<owner>/<name>.git``) has ``HEAD``, the live config, an empty
        description, the refs, and ``objects/info/alternates`` pointing (relative path) from
        ``<data>/repos/<owner>/<name>.git/objects`` to the store's objects: a reset copies only
        this skeleton."""
        store = baseline.store_path(owner, name)
        git = Git(self.binary, store)
        has_refs = bool((await git.text("for-each-ref", "--count=1")).strip())
        if has_refs:
            await git.run("repack", "-a", "-d", "-q", "--no-write-bitmap-index")
            await git.run("commit-graph", "write", "--reachable", "--no-progress")
        await git.run("pack-refs", "--all", "--prune")
        await asyncio.to_thread(
            _write_skeleton,
            store,
            baseline.live_path(owner, name),
            self.root / owner / f"{name}.git" / "objects",
            self._live_config(base_config),
        )
        await asyncio.to_thread(_append, store / "config", STORE_CONFIG)

    async def restore(self, meta: RepoMeta, baseline: Baseline) -> None:
        """(Re)create a seeded live repository from the baseline's skeleton: a few small files,
        no objects (they are borrowed from the baseline's store)."""
        src = baseline.live_path(meta.owner, meta.name)
        dst = self.path(meta)

        def copy() -> None:
            if dst.exists():
                shutil.rmtree(dst)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src, dst, symlinks=True)

        await asyncio.to_thread(copy)
        self._repos[meta.key] = meta

    def register(self, meta: RepoMeta) -> None:
        """Track a repository whose directory already exists."""
        self._repos[meta.key] = meta

    async def delete(self, meta: RepoMeta) -> None:
        self._repos.pop(meta.key, None)
        self._locks.pop(meta.id, None)
        await asyncio.to_thread(_rmtree, self.path(meta))

    async def rename(self, meta: RepoMeta, new_name: str) -> None:
        old_path = self.path(meta)
        self._repos.pop(meta.key, None)
        meta.name = new_name
        await asyncio.to_thread(old_path.rename, self.path(meta))
        self._repos[meta.key] = meta

    async def set_head(self, meta: RepoMeta, branch: str) -> None:
        await self.git(meta).git.run("symbolic-ref", "HEAD", f"refs/heads/{branch}")

    async def seed_tree(
        self,
        repo: GitRepo,
        default_branch: str,
        seed_dir: Path | None,
        message: str,
        branches: list[str],
        date: str,
        files: dict[str, bytes] | None = None,
    ) -> str | None:
        """Create the initial commit from a directory tree (deterministic: fixed identity,
        date and modes). Returns the commit SHA, or ``None`` when there is nothing to seed."""
        changes: list[Change] = []
        if seed_dir is not None:
            entries = await asyncio.to_thread(_walk, seed_dir)
            regular = [(rel, p, mode) for rel, p, mode, link in entries if link is None]
            shas = await repo.hash_files([p for _, p, _ in regular])
            changes += [
                Change(rel, mode, sha=sha)
                for (rel, _, mode), sha in zip(regular, shas, strict=True)
            ]
            for rel, _, _, link in entries:
                if link is not None:
                    changes.append(Change(rel, "120000", content=link.encode()))
        for rel, data in sorted((files or {}).items()):
            changes.append(Change(rel, "100644", content=data))
        if not changes:
            return None
        tree = await repo.build_tree(None, changes)
        person = Person(SEED_PERSON[0], SEED_PERSON[1], date)
        message = message if message.endswith("\n") else message + "\n"
        commit = await repo.commit_tree(tree, [], message, person, person)
        await repo.update_ref(f"refs/heads/{default_branch}", commit, None)
        for b in branches:
            if b != default_branch:
                await repo.update_ref(f"refs/heads/{b}", commit, None)
        return commit


@dataclass(frozen=True)
class Baseline:
    """One seeded baseline on disk (``<data>/pristine/<id>/``), read-only once built::

        store/<owner>/<name>.git   bare repository holding the seeded objects and refs
        live/<owner>/<name>.git    skeleton a reset copies to <data>/repos/<owner>/<name>.git

    Live repositories borrow the store's objects through ``objects/info/alternates``; a new
    baseline is built in a new directory, and an old one is removed only after no live
    repository refers to it any more."""

    root: Path

    def store_path(self, owner: str, name: str) -> Path:
        return self.root / "store" / owner / f"{name}.git"

    def live_path(self, owner: str, name: str) -> Path:
        return self.root / "live" / owner / f"{name}.git"


_SKELETON_SKIP = {"objects", "logs", "hooks", "info", "config", "description", "FETCH_HEAD",
                  "ORIG_HEAD", "branches"}


def _write_skeleton(store: Path, skeleton: Path, live_objects: Path, config: str) -> None:
    if skeleton.exists():
        shutil.rmtree(skeleton)
    skeleton.mkdir(parents=True)
    for entry in store.iterdir():
        if entry.name in _SKELETON_SKIP:
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.copytree(entry, skeleton / entry.name, symlinks=True)
        else:
            shutil.copy2(entry, skeleton / entry.name, follow_symlinks=False)
    for sub in ("refs/heads", "refs/tags"):
        (skeleton / sub).mkdir(parents=True, exist_ok=True)
    (skeleton / "config").write_text(config)
    (skeleton / "description").write_text("")
    (skeleton / "objects" / "pack").mkdir(parents=True)
    (skeleton / "objects" / "info").mkdir()
    rel = os.path.relpath(store / "objects", live_objects)
    (skeleton / "objects" / "info" / "alternates").write_text(rel + "\n")


def _append(path: Path, text: str) -> None:
    with path.open("a") as fh:
        fh.write(text)


def _rmtree(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path)


def _walk(root: Path) -> list[tuple[str, Path, str, str | None]]:
    """Files under ``root``: (posix relative path, path, mode, symlink target or None).
    Skips ``.git`` directories. Sorted for determinism."""
    if not root.is_dir():
        raise FileNotFoundError(f"seed directory {root} does not exist")
    out: list[tuple[str, Path, str, str | None]] = []
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if ".git" in rel.parts:
            continue
        if p.is_symlink():
            out.append((rel.as_posix(), p, "120000", str(p.readlink())))
        elif p.is_file():
            mode = "100755" if p.stat().st_mode & 0o111 else "100644"
            out.append((rel.as_posix(), p, mode, None))
    return out
