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
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from mockyard.ghes.gitexec import GitBinary, run_git_plain
from mockyard.ghes.plumbing import Change, GitRepo, Person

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
"""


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

    async def create(self, meta: RepoMeta) -> GitRepo:
        path = self.path(meta)
        if path.exists():
            await asyncio.to_thread(_rmtree, path)
        await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
        await run_git_plain(
            self.binary,
            "init",
            "--bare",
            "--quiet",
            f"--initial-branch={meta.default_branch}",
            str(path),
        )
        config = REPO_CONFIG.format(hooks=str(self.hooks_dir.resolve()))

        def append() -> None:
            with (path / "config").open("a") as fh:
                fh.write(config)
            # A fresh bare repo's description file is the gitweb placeholder; keep it empty.
            (path / "description").write_text("")

        await asyncio.to_thread(append)
        self._repos[meta.key] = meta
        return self.git(meta)

    def register(self, meta: RepoMeta) -> None:
        """Track a repository whose directory already exists (restored from a copy)."""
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

    async def seed(
        self,
        meta: RepoMeta,
        seed_dir: Path | None,
        message: str,
        branches: list[str],
        date: str,
        files: dict[str, bytes] | None = None,
    ) -> str | None:
        """Create the initial commit from a directory tree (deterministic: fixed identity,
        date and modes). Returns the commit SHA, or ``None`` when there is nothing to seed."""
        repo = self.git(meta)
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
        await repo.update_ref(f"refs/heads/{meta.default_branch}", commit, None)
        for b in branches:
            if b != meta.default_branch:
                await repo.update_ref(f"refs/heads/{b}", commit, None)
        return commit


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
