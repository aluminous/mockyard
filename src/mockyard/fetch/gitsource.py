"""Git sources: named refs of a real git repository, locked, fetched and bundled.

A GHES repository with ``source:`` and ``refs:`` (docs/ghes.md) becomes a ``git:`` entry of the
lock (``LockedGitRepo``): the branches and tags its patterns matched at ``lock update`` with
their object ids. ``ensure_bundle`` puts exactly those objects into the cache and produces a
git bundle with exactly those refs, which the emulator seeds from.

Cache layout (docs/fetch.md, "Git sources")::

    git/<key>.git          bare repository per source location (key: sha256 of the location),
                           the objects fetched from it; each fetched id is kept by a ref
                           ``refs/keep/<id>`` (no gc: nothing fetched is ever collected)
    blobs/sha256/<hex>     the bundle built for one state of a lock entry
    index.json "git"       state key -> bundle digest (the state key hashes the entry's
                           repository, source, pinned refs with their ids and unpinned names)

Every git process is the host's own ``git`` with the user's configuration (so credential
helpers, ``insteadOf`` rules and SSH keys work as they do for the user), plus
``GIT_TERMINAL_PROMPT=0`` (a missing credential fails instead of waiting for input), SSH in
batch mode unless the user configured an SSH command, no hooks (``core.hooksPath=/dev/null``),
no submodule recursion and no automatic gc. Nothing from the source repository runs: fetching
transfers objects only, and nothing is checked out (no LFS smudge, no filters).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from mockyard.fetch.cache import Cache
from mockyard.fetch.errors import FetchError

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
LOCK_HINT = "mockyard lock update"


class GitPatterns(BaseModel):
    """The ``refs:`` patterns the entry was resolved from (to detect a changed config)."""

    model_config = ConfigDict(extra="forbid")

    branches: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    unpinned: list[str] = Field(default_factory=list)


class LockedGitTag(BaseModel):
    model_config = ConfigDict(extra="forbid")

    object: str
    """What ``refs/tags/<name>`` points at: the tag object (annotated) or the commit."""
    commit: str | None = None
    """For an annotated tag: the commit it peels to."""

    @field_validator("object", "commit")
    @classmethod
    def _sha(cls, v: str | None) -> str | None:
        if v is not None and not SHA_RE.match(v):
            raise ValueError(f"not a SHA-1 object id: {v!r}")
        return v


class LockedGitRepo(BaseModel):
    """One ``source:`` repository: what ``lock update`` resolved its patterns to."""

    model_config = ConfigDict(extra="forbid")

    repository: str
    """``owner/name`` in the emulator."""
    source: str
    """As configured (a URL, or a local path relative to the folder holding ``ghes.yaml``)."""
    patterns: GitPatterns = Field(default_factory=GitPatterns)
    branches: dict[str, str] = Field(default_factory=dict)
    """Branch short name -> commit id."""
    tags: dict[str, LockedGitTag] = Field(default_factory=dict)
    unpinned: list[str] = Field(default_factory=list)
    """Branches that follow the source's tip at fetch time; their id above is the one seen at
    ``lock update`` (for information)."""

    @field_validator("branches")
    @classmethod
    def _branches(cls, v: dict[str, str]) -> dict[str, str]:
        for name, sha in v.items():
            if not SHA_RE.match(sha):
                raise ValueError(f"branch {name}: not a SHA-1 object id: {sha!r}")
        return dict(sorted(v.items()))

    @property
    def resolved(self) -> bool:
        return bool(self.branches)

    @property
    def label(self) -> str:
        return f"git {self.repository}"

    def same_request(self, other: LockedGitRepo) -> bool:
        """Same repository, source and patterns (so a lock entry still covers the config)."""
        return (self.repository.lower(), self.source, self.patterns) == (
            other.repository.lower(), other.source, other.patterns)

    def pinned_refs(self) -> dict[str, str]:
        """Full ref name -> object id for every pinned ref (unpinned branches excluded)."""
        out = {f"refs/heads/{b}": sha for b, sha in self.branches.items()
               if b not in self.unpinned}
        out.update({f"refs/tags/{t}": tag.object for t, tag in sorted(self.tags.items())})
        return out

    def all_refs(self) -> dict[str, str]:
        out = {f"refs/heads/{b}": sha for b, sha in self.branches.items()}
        out.update({f"refs/tags/{t}": tag.object for t, tag in sorted(self.tags.items())})
        return out

    def state_key(self) -> str:
        """Identifies the fetched state: unpinned ids are left out (they follow the tip)."""
        doc = {"repository": self.repository.lower(), "source": self.source,
               "pinned": self.pinned_refs(), "unpinned": sorted(self.unpinned)}
        return hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest()


def wanted(repository: str, source: str, branches: Sequence[str], tags: Sequence[str],
           unpinned: Sequence[str]) -> LockedGitRepo:
    """An unresolved entry (what the config asks for)."""
    return LockedGitRepo(repository=repository, source=source,
                         patterns=GitPatterns(branches=list(branches), tags=list(tags),
                                              unpinned=list(unpinned)))


# ------------------------------------------------------------------------------- running git


def git_env() -> dict[str, str]:
    """The user's environment plus: no prompts, no LFS smudge, SSH in batch mode (unless an
    SSH command is configured, which is then used as it is)."""
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_LFS_SKIP_SMUDGE"] = "1"
    env.setdefault("LC_ALL", "C")
    if not env.get("GIT_SSH_COMMAND") and not env.get("GIT_SSH") and not _ssh_configured(env):
        env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes"
    return env


def _ssh_configured(env: Mapping[str, str]) -> bool:
    try:
        res = subprocess.run(["git", "config", "--get", "core.sshCommand"], env=dict(env),
                             capture_output=True, text=True, timeout=30,
                             stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return bool(res.stdout.strip())


SAFE = ("-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0", "-c", "maintenance.auto=false",
        "-c", "fetch.recurseSubmodules=false", "-c", "submodule.recurse=false")


@dataclass
class HostGit:
    """The host's ``git`` (user config kept), with the safety settings above."""

    executable: str = "git"
    timeout: float = 1800.0
    _env: dict[str, str] | None = None

    @property
    def env(self) -> dict[str, str]:
        if self._env is None:
            self._env = git_env()
        return self._env

    def run(self, *args: str, git_dir: Path | None = None, check: bool = True,
            input: str | None = None) -> subprocess.CompletedProcess[str]:
        cmd = [self.executable, *SAFE]
        if git_dir is not None:
            cmd += ["--git-dir", str(git_dir)]
        cmd += list(args)
        try:
            res = subprocess.run(cmd, env=self.env, capture_output=True, text=True,
                                 timeout=self.timeout, input=input,
                                 stdin=None if input is not None else subprocess.DEVNULL)
        except FileNotFoundError:
            raise FetchError("git is not installed (needed for `source:` repositories)",
                             hint="install git >= 2.29") from None
        except subprocess.TimeoutExpired:
            raise FetchError(f"git {args[0]} timed out after {self.timeout:.0f}s") from None
        if check and res.returncode != 0:
            raise FetchError(f"git {args[0]} failed: {_last_line(res.stderr, res.returncode)}")
        return res


def _last_line(stderr: str, code: int) -> str:
    lines = [ln for ln in stderr.strip().splitlines() if ln.strip()]
    return lines[-1].strip() if lines else f"exit {code}"


def ls_remote(git: HostGit, location: str, *, what: str) -> tuple[dict[str, str], dict[str, str]]:
    """Branches and tags of a source: (full ref name -> id, tag ref -> peeled commit id)."""
    res = git.run("ls-remote", "--heads", "--tags", location, check=False)
    if res.returncode != 0:
        raise FetchError(
            f"{what}: cannot list the refs of {location}: {_last_line(res.stderr, res.returncode)}",
            hint="check the URL or path and that `git ls-remote <source>` works in this shell "
            "(Mockyard uses git's own credential helpers and SSH keys and never prompts)",
        )
    refs: dict[str, str] = {}
    peeled: dict[str, str] = {}
    for line in res.stdout.splitlines():
        sha, _, name = line.partition("\t")
        if not SHA_RE.match(sha) or not name:
            continue
        if name.endswith("^{}"):
            peeled[name[:-3]] = sha
        elif name.startswith(("refs/heads/", "refs/tags/")):
            refs[name] = sha
    return refs, peeled


# ------------------------------------------------------------------------------- resolution


def resolve(entry: LockedGitRepo, location: str, *, default_branch: str,
            git: HostGit | None = None) -> LockedGitRepo:
    """Resolve the entry's patterns against the source (``git ls-remote``): the lock entry."""
    git = git or HostGit()
    what = f"repository {entry.repository}"
    refs, peeled = ls_remote(git, location, what=what)
    p = entry.patterns

    def match(patterns: list[str], name: str) -> bool:
        return any(re.fullmatch(x, name) for x in patterns)

    branches = {r[len("refs/heads/"):]: sha for r, sha in refs.items()
                if r.startswith("refs/heads/") and match(p.branches, r[len("refs/heads/"):])}
    tags: dict[str, LockedGitTag] = {}
    for r, sha in refs.items():
        if r.startswith("refs/tags/") and match(p.tags, r[len("refs/tags/"):]):
            commit = peeled.get(r)
            tags[r[len("refs/tags/"):]] = LockedGitTag(
                object=sha, commit=commit if commit and commit != sha else None)
    if default_branch not in branches:
        listed = ", ".join(sorted(branches)) or "none"
        raise FetchError(
            f"{what}: default_branch {default_branch!r} is not a branch of {location} that "
            f"refs.branches matches (matched: {listed})",
            hint="fix default_branch or refs.branches in ghes.yaml, or create the branch in the "
            "source",
        )
    unpinned = sorted(b for b in branches if match(p.unpinned, b))
    return entry.model_copy(update={"branches": dict(sorted(branches.items())),
                                    "tags": dict(sorted(tags.items())), "unpinned": unpinned})


def changes(old: LockedGitRepo | None, new: LockedGitRepo) -> list[str]:
    """Human-readable differences between two resolutions of the same entry."""
    if old is None or not old.resolved:
        return [f"{new.label}: {len(new.branches)} branch(es), {len(new.tags)} tag(s) from "
                f"{new.source}"]
    a, b = old.all_refs(), new.all_refs()
    out = []
    for ref in sorted(set(a) | set(b)):
        if ref not in a:
            out.append(f"{new.label}: + {ref} {b[ref]}")
        elif ref not in b:
            out.append(f"{new.label}: - {ref} (was {a[ref]})")
        elif a[ref] != b[ref]:
            out.append(f"{new.label}: {ref} {a[ref]} -> {b[ref]}")
    if old.source != new.source:
        out.append(f"{new.label}: source {old.source} -> {new.source}")
    return out


# ------------------------------------------------------------------------------- fetching


@dataclass
class GitFetch:
    entry: LockedGitRepo
    digest: str
    path: Path
    refs: dict[str, str]
    """The refs in the bundle (full name -> id)."""
    fetched: bool = False
    """False: served from the cache (no git process touched the source)."""
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"repository": self.entry.repository, "digest": self.digest,
                "refs": len(self.refs), "fetched": self.fetched, "notes": self.notes}

    @property
    def summary(self) -> str:
        heads = sum(1 for r in self.refs if r.startswith("refs/heads/"))
        return (f"{self.entry.label}: {heads} branch(es), {len(self.refs) - heads} tag(s), "
                f"bundle {self.digest[:19]}... ({'fetched' if self.fetched else 'cached'})")


def mirror_path(cache: Cache, location: str) -> Path:
    return cache.git_dir / f"{hashlib.sha256(location.encode()).hexdigest()[:24]}.git"


def cached_bundle(entry: LockedGitRepo, cache: Cache) -> str | None:
    """Digest of the bundle the cache holds for the entry's current state, or None."""
    digest = cache.lookup_git(entry.state_key())
    return digest if digest and cache.has(digest) else None


def ensure_bundle(entry: LockedGitRepo, location: str, cache: Cache, *, offline: bool = False,
                  refresh: bool = False, git: HostGit | None = None,
                  lock_hint: str = LOCK_HINT) -> GitFetch:
    """The bundle of a locked entry, from the cache or fetched.

    The cache is used when it holds a bundle for the entry's state (same pinned ids and
    unpinned names), unless ``refresh`` and the entry has unpinned branches (then their
    current tips are fetched). Offline, a cache miss is an error. A pinned object the source
    no longer serves is an error naming the ref, the locked id and the source's current id:
    nothing is substituted."""
    if not entry.resolved:
        raise FetchError(f"{entry.label} is not resolved in the lock",
                         hint=f"run `{lock_hint}`")
    have = cached_bundle(entry, cache)
    if have is not None and not (refresh and entry.unpinned and not offline):
        refs = _bundle_refs(cache.path(have))
        return GitFetch(entry, have, cache.path(have), refs, fetched=False)
    if offline:
        raise FetchError(
            f"offline: {entry.label} (source {entry.source}) is not in the cache",
            hint="run `mockyard fetch -f <topology>` while online, or import a bundle that "
            "contains it (`mockyard bundle export` carries fetched git sources)",
        )
    git = git or HostGit()
    with cache.file_lock("git-" + entry.state_key()[:24]):
        return _fetch(entry, location, cache, git, lock_hint)


def _fetch(entry: LockedGitRepo, location: str, cache: Cache, git: HostGit,
           lock_hint: str) -> GitFetch:
    mirror = mirror_path(cache, location)
    _init_mirror(git, mirror)
    want = entry.pinned_refs()
    notes: list[str] = []
    remote: dict[str, str] | None = None
    if entry.unpinned:
        remote, _ = ls_remote(git, location, what=f"repository {entry.repository}")
        for b in entry.unpinned:
            ref = f"refs/heads/{b}"
            tip = remote.get(ref)
            locked = entry.branches[b]
            if tip is None:
                notes.append(f"unpinned branch {b} no longer exists in the source: using the "
                             f"locked {locked}")
                want[ref] = locked
            else:
                if tip != locked:
                    notes.append(f"unpinned branch {b} follows the source: {tip} (the lock "
                                 f"recorded {locked})")
                want[ref] = tip
    want = dict(sorted(want.items()))
    missing = {r: i for r, i in want.items() if not _has(git, mirror, i)}
    if missing:
        if remote is None:
            remote, _ = ls_remote(git, location, what=f"repository {entry.repository}")
        by_name = {r: i for r, i in missing.items() if remote.get(r) == i}
        if by_name:
            specs = [f"+{r}:refs/incoming/{r[len('refs/'):]}" for r in by_name]
            _git_fetch(git, mirror, location, specs, check=False)
        for i in missing.values():
            if not _has(git, mirror, i):
                _git_fetch(git, mirror, location, [i], check=False)  # by id, where served
        lost = {r: i for r, i in missing.items() if not _has(git, mirror, i)}
        if lost:
            lines = [f"{r} is locked at {i}, the source has "
                     f"{remote.get(r) or 'no such ref'}" for r, i in lost.items()]
            raise FetchError(
                f"repository {entry.repository}: the source {entry.source} no longer serves "
                f"{len(lost)} locked object(s): " + "; ".join(lines),
                hint=f"a pinned ref was moved (force-push) or deleted; run `{lock_hint}` to "
                "lock the source's current state (nothing was substituted). With a warm cache "
                "or an offline bundle no fetch is needed",
            )
        _delete_refs(git, mirror, "refs/incoming/")
    _keep(git, mirror, set(want.values()))
    have = cached_bundle(entry, cache)
    if have is not None and _bundle_refs(cache.path(have)) == want:
        # Same refs as the cached bundle (an unpinned tip that did not move): keep its bytes,
        # so the emulator sees no change.
        return GitFetch(entry, have, cache.path(have), want, fetched=True, notes=notes)
    digest = _build_bundle(git, mirror, want, cache)
    cache.record_git(entry.state_key(), digest)
    return GitFetch(entry, digest, cache.path(digest), want, fetched=True, notes=notes)


def _init_mirror(git: HostGit, mirror: Path) -> None:
    if (mirror / "HEAD").is_file():
        return
    mirror.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".init-", dir=mirror.parent))
    try:
        git.run("init", "--bare", "--quiet", str(tmp / "repo.git"))
        with (tmp / "repo.git" / "config").open("a") as fh:
            fh.write("[gc]\n\tauto = 0\n[maintenance]\n\tauto = false\n"
                     "[fetch]\n\twriteCommitGraph = false\n")
        os.replace(tmp / "repo.git", mirror)
    except OSError:
        if not (mirror / "HEAD").is_file():
            raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _has(git: HostGit, mirror: Path, oid: str) -> bool:
    return git.run("cat-file", "-e", f"{oid}^{{object}}", git_dir=mirror,
                   check=False).returncode == 0


def _git_fetch(git: HostGit, mirror: Path, location: str, specs: list[str],
               *, check: bool) -> bool:
    res = git.run("fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--no-auto-gc",
                  "--no-auto-maintenance", "--no-recurse-submodules", "--end-of-options",
                  location, *specs, git_dir=mirror, check=check)
    return res.returncode == 0


def _delete_refs(git: HostGit, mirror: Path, prefix: str) -> None:
    out = git.run("for-each-ref", "--format=%(refname)", prefix, git_dir=mirror).stdout
    lines = "".join(f"delete {r}\n" for r in out.splitlines() if r)
    if lines:
        git.run("update-ref", "--stdin", git_dir=mirror, input=lines)


def _keep(git: HostGit, mirror: Path, oids: set[str]) -> None:
    lines = "".join(f"update refs/keep/{o} {o}\n" for o in sorted(oids))
    git.run("update-ref", "--stdin", git_dir=mirror, input=lines)


def _build_bundle(git: HostGit, mirror: Path, refs: Mapping[str, str], cache: Cache) -> str:
    """A bundle with exactly ``refs`` (built in a scratch repository that borrows the mirror's
    objects), moved into the cache's blobs; returns its digest."""
    work = Path(tempfile.mkdtemp(prefix="gitbundle-", dir=cache.tmp_dir))
    try:
        repo = work / "repo.git"
        git.run("init", "--bare", "--quiet", str(repo))
        (repo / "objects" / "info" / "alternates").write_text(
            str((mirror / "objects").resolve()) + "\n")
        git.run("update-ref", "--stdin", git_dir=repo,
                input="".join(f"create {r} {i}\n" for r, i in refs.items()))
        out = work / "out.bundle"
        git.run("bundle", "create", "--quiet", str(out), "--branches", "--tags", git_dir=repo)
        return cache.put_file(out, what="git bundle")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _bundle_refs(path: Path) -> dict[str, str]:
    from mockyard_emulators.ghes.repos import BundleError, read_bundle_header

    try:
        return dict(read_bundle_header(path).refs)
    except BundleError as exc:
        raise FetchError(f"cached git bundle {path} is unusable: {exc}",
                         hint="delete it and run `mockyard fetch -f <topology>` again") from None


def verify_entry(entry: LockedGitRepo, cache: Cache) -> str | None:
    """None when the cache holds the entry's bundle and its pinned refs match the lock;
    otherwise the problem."""
    if not entry.resolved:
        return "not resolved (run `mockyard lock update`)"
    digest = cached_bundle(entry, cache)
    if digest is None:
        return "not fetched (run `mockyard fetch -f <topology>`)"
    try:
        refs = _bundle_refs(cache.path(digest))
    except FetchError as exc:
        return exc.message
    wrong = [r for r, i in entry.pinned_refs().items() if refs.get(r) != i]
    names = {f"refs/heads/{b}" for b in entry.branches} | {f"refs/tags/{t}" for t in entry.tags}
    extra = sorted(set(refs) - names)
    if wrong:
        return f"bundle {digest} has {wrong[0]} at {refs.get(wrong[0])}, the lock pins " \
               f"{entry.pinned_refs()[wrong[0]]}"
    if extra:
        return f"bundle {digest} has refs the lock does not list: {', '.join(extra)}"
    return None


__all__ = [
    "GitFetch",
    "GitPatterns",
    "HostGit",
    "LockedGitRepo",
    "LockedGitTag",
    "cached_bundle",
    "changes",
    "ensure_bundle",
    "ls_remote",
    "resolve",
    "verify_entry",
    "wanted",
]
