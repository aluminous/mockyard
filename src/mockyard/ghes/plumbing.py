"""Git plumbing over one bare repository: no working trees, every call async.

Writes build trees in a throw-away index file (``GIT_INDEX_FILE``), create commits with
``commit-tree`` and move refs with a compare-and-swap ``update-ref``, so concurrent pushes can
never be overwritten silently.
"""

from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

from mockyard.ghes.gitexec import ZERO_SHA, Git, GitBinary, GitError

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
ABBREV_RE = re.compile(r"^[0-9a-f]{7,40}$")


class RefConflict(Exception):
    """A compare-and-swap ref update lost against a concurrent change."""


@dataclass(frozen=True)
class Person:
    name: str
    email: str
    date: str
    """ISO 8601 UTC, ``2026-01-01T00:00:00Z``."""

    def git_env(self, role: str) -> dict[str, str]:
        return {
            f"GIT_{role}_NAME": self.name,
            f"GIT_{role}_EMAIL": self.email,
            f"GIT_{role}_DATE": iso_to_git(self.date),
        }


@dataclass(frozen=True)
class CommitData:
    sha: str
    tree: str
    parents: tuple[str, ...]
    author: Person
    committer: Person
    message: str

    @property
    def subject(self) -> str:
        return self.message.split("\n", 1)[0]


@dataclass(frozen=True)
class RefInfo:
    name: str
    sha: str
    type: str
    target: str
    """Peeled commit SHA for annotated tags, else ``sha``."""
    subject: str


@dataclass(frozen=True)
class TreeEntry:
    mode: str
    type: str
    sha: str
    size: int | None
    path: str


@dataclass(frozen=True)
class FileDiff:
    status: str
    path: str
    old_path: str | None
    old_sha: str | None
    new_sha: str | None
    additions: int
    deletions: int
    binary: bool
    patch: str | None


@dataclass(frozen=True)
class Change:
    """One index change: ``content`` bytes to write, ``sha`` of an existing object, or delete
    (both ``None``)."""

    path: str
    mode: str = "100644"
    content: bytes | None = None
    sha: str | None = None


def iso_to_git(value: str) -> str:
    moment = parse_iso(value)
    return f"{int(moment.timestamp())} +0000"


def parse_iso(value: str) -> datetime:
    v = value.strip()
    if v.endswith("Z"):
        v = v[:-1] + "+00:00"
    moment = datetime.fromisoformat(v)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment


def git_to_iso(stamp: str, tz: str) -> str:
    """``1700000000`` + ``+0900`` -> ``2023-11-14T22:13:20Z`` (UTC, as GitHub reports)."""
    del tz
    moment = datetime.fromtimestamp(int(stamp), UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def format_iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


_PERSON_RE = re.compile(r"^(?P<name>.*?) <(?P<email>[^>]*)> (?P<ts>-?\d+) (?P<tz>[+-]\d{4})$")


def parse_person(line: str) -> Person:
    m = _PERSON_RE.match(line)
    if not m:
        return Person(line, "", "1970-01-01T00:00:00Z")
    return Person(m["name"], m["email"], git_to_iso(m["ts"], m["tz"]))


def parse_commit(sha: str, raw: bytes) -> CommitData:
    header, _, message = raw.partition(b"\n\n")
    tree = ""
    parents: list[str] = []
    author = committer = Person("", "", "1970-01-01T00:00:00Z")
    for line in header.decode("utf-8", "replace").split("\n"):
        key, _, value = line.partition(" ")
        if key == "tree":
            tree = value
        elif key == "parent":
            parents.append(value)
        elif key == "author":
            author = parse_person(value)
        elif key == "committer":
            committer = parse_person(value)
    return CommitData(
        sha, tree, tuple(parents), author, committer, message.decode("utf-8", "replace")
    )


def utc_tz() -> timezone:
    return timezone(timedelta(0))


class GitRepo:
    """Async plumbing for one bare repository."""

    def __init__(self, binary: GitBinary, path: Path, tmp_dir: Path) -> None:
        self.path = path
        self.git = Git(binary, path)
        self.tmp_dir = tmp_dir

    # ------------------------------------------------------------------------------- reads

    async def refs(self, prefix: str = "refs/") -> list[RefInfo]:
        fmt = "%(refname)%00%(objectname)%00%(objecttype)%00%(*objectname)%00%(subject)"
        out = await self.git.text("for-each-ref", f"--format={fmt}", "--sort=refname", prefix)
        refs = []
        for line in out.splitlines():
            parts = line.split("\0")
            if len(parts) < 5:
                continue
            name, sha, typ, peeled, subject = parts[:5]
            refs.append(RefInfo(name, sha, typ, peeled or sha, subject))
        return refs

    async def ref_sha(self, ref: str) -> str | None:
        code, out, _ = await self.git.run_full(
            "rev-parse", "--verify", "--quiet", "--end-of-options", ref
        )
        return out.decode().strip() if code == 0 else None

    async def is_empty(self) -> bool:
        return not await self.refs()

    async def resolve_commit(self, rev: str) -> str | None:
        """Resolve a branch, tag, full or abbreviated SHA, or ``refs/...`` to a commit SHA."""
        if not rev or rev.startswith("-") or "\0" in rev or ".." in rev:
            return None
        candidates = []
        if rev.startswith("refs/"):
            candidates.append(rev)
        else:
            candidates += [f"refs/heads/{rev}", f"refs/tags/{rev}"]
            if ABBREV_RE.match(rev):
                candidates.append(rev)
        for c in candidates:
            code, out, _ = await self.git.run_full(
                "rev-parse", "--verify", "--quiet", "--end-of-options", f"{c}^{{commit}}"
            )
            if code == 0:
                return out.decode().strip()
        return None

    async def resolve_tree(self, rev: str) -> str | None:
        if SHA_RE.match(rev) and await self.object_type(rev) == "tree":
            return rev
        commit = await self.resolve_commit(rev)
        if commit is None:
            return None
        return (await self.read_commit(commit)).tree

    async def object_type(self, sha: str) -> str | None:
        if not ABBREV_RE.match(sha):
            return None
        code, out, _ = await self.git.run_full("cat-file", "-t", sha)
        return out.decode().strip() if code == 0 else None

    async def read_commits(self, shas: list[str]) -> list[CommitData]:
        if not shas:
            return []
        out = await self.git.run(
            "cat-file", "--batch", input=("\n".join(shas) + "\n").encode()
        )
        commits: list[CommitData] = []
        pos = 0
        for _ in shas:
            nl = out.index(b"\n", pos)
            header = out[pos:nl].decode().split(" ")
            if len(header) != 3 or header[1] != "commit":
                raise GitError(["cat-file"], 1, f"not a commit: {' '.join(header)}")
            size = int(header[2])
            body = out[nl + 1 : nl + 1 + size]
            pos = nl + 1 + size + 1
            commits.append(parse_commit(header[0], body))
        return commits

    async def read_commit(self, sha: str) -> CommitData:
        return (await self.read_commits([sha]))[0]

    async def read_object(self, sha: str) -> tuple[str, bytes] | None:
        typ = await self.object_type(sha)
        if typ is None:
            return None
        return typ, await self.git.run("cat-file", typ, sha)

    async def rev_list(self, *args: str) -> list[str]:
        out = await self.git.text("rev-list", *args)
        return [line for line in out.splitlines() if line]

    async def count(self, *args: str) -> int:
        return int((await self.git.text("rev-list", "--count", *args)).strip() or 0)

    async def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        code, _, _ = await self.git.run_full("merge-base", "--is-ancestor", ancestor, descendant)
        return code == 0

    async def merge_base(self, a: str, b: str) -> str | None:
        code, out, _ = await self.git.run_full("merge-base", a, b)
        return out.decode().strip() if code == 0 else None

    async def ls_tree(
        self, treeish: str, path: str = "", *, recursive: bool = False, trees: bool = True
    ) -> list[TreeEntry]:
        """Entries of ``treeish`` (or of the directory ``path`` inside it, with full paths)."""
        args = ["ls-tree", "-z", "-l", "--full-tree"]
        if recursive:
            args.append("-r")
            if trees:
                args.append("-t")
        spec = treeish if not path else f"{treeish}:{path}"
        args += ["--end-of-options", spec]
        out = await self.git.run(*args)
        entries = []
        for item in out.split(b"\0"):
            if not item:
                continue
            meta, _, name = item.partition(b"\t")
            mode, typ, sha, size = meta.decode().split(None, 3)
            rel = name.decode("utf-8", "surrogateescape")
            full = f"{path.rstrip('/')}/{rel}" if path else rel
            entries.append(TreeEntry(mode, typ, sha, None if size == "-" else int(size), full))
        return entries

    async def entry_at(self, commit: str, path: str) -> TreeEntry | None:
        """The tree entry for ``path`` in ``commit`` (``path`` "" is the root tree)."""
        path = path.strip("/")
        if not path:
            tree = (await self.read_commit(commit)).tree
            return TreeEntry("040000", "tree", tree, None, "")
        parent, _, name = path.rpartition("/")
        try:
            entries = await self.ls_tree(commit, parent)
        except GitError:
            return None
        for e in entries:
            if e.path == path:
                return e
        del name
        return None

    async def entry_at_tree(self, tree: str, path: str) -> TreeEntry | None:
        parent, _, _ = path.strip("/").rpartition("/")
        try:
            entries = await self.ls_tree(tree, parent)
        except GitError:
            return None
        return next((e for e in entries if e.path == path.strip("/")), None)

    async def cat_blob(self, sha: str) -> bytes:
        return await self.git.run("cat-file", "blob", sha)

    async def diff(self, base: str | None, head: str) -> list[FileDiff]:
        """Changes from ``base`` (``None``: empty tree) to ``head`` (commit or tree SHAs)."""
        a = base or EMPTY_TREE
        raw = await self.git.run("diff-tree", "-r", "-z", "-M", "--raw", a, head)
        num = await self.git.run("diff-tree", "-r", "-z", "-M", "--numstat", a, head)
        patch = await self.git.run(
            "diff-tree", "-r", "-M", "-p", "--no-color", "--no-ext-diff", a, head
        )
        counts: list[tuple[int, int, bool]] = []
        items = num.split(b"\0")
        i = 0
        while i < len(items):
            item = items[i]
            if not item:
                i += 1
                continue
            add, dele, rest = item.decode("utf-8", "surrogateescape").split("\t", 2)
            if rest == "":
                i += 2  # rename: old and new path follow
            binary = add == "-"
            counts.append((0 if binary else int(add), 0 if binary else int(dele), binary))
            i += 1
        patches = _split_patches(patch.decode("utf-8", "replace"))
        diffs: list[FileDiff] = []
        tokens = raw.split(b"\0")
        j = 0
        while j < len(tokens):
            tok = tokens[j]
            if not tok.startswith(b":"):
                j += 1
                continue
            old_mode, new_mode, old_sha, new_sha, status = tok[1:].decode().split(" ")
            code = status[0]
            if code in "RC":
                old_path = tokens[j + 1].decode("utf-8", "surrogateescape")
                path = tokens[j + 2].decode("utf-8", "surrogateescape")
                j += 3
            else:
                old_path = None
                path = tokens[j + 1].decode("utf-8", "surrogateescape")
                j += 2
            k = len(diffs)
            add, dele, binary = counts[k] if k < len(counts) else (0, 0, False)
            diffs.append(
                FileDiff(
                    status={
                        "A": "added",
                        "D": "removed",
                        "M": "modified",
                        "R": "renamed",
                        "C": "copied",
                        "T": "changed",
                    }.get(code, "modified"),
                    path=path,
                    old_path=old_path,
                    old_sha=None if old_sha == ZERO_SHA else old_sha,
                    new_sha=None if new_sha == ZERO_SHA else new_sha,
                    additions=add,
                    deletions=dele,
                    binary=binary,
                    patch=None if binary else patches.get(path),
                )
            )
            del old_mode, new_mode
        return diffs

    async def text_diff(self, base: str | None, head: str) -> str:
        out = await self.git.run(
            "diff-tree", "-r", "-M", "-p", "--no-color", "--no-ext-diff", base or EMPTY_TREE, head
        )
        return out.decode("utf-8", "replace")

    async def format_patch(self, commits: list[str]) -> str:
        parts = []
        for sha in commits:
            out = await self.git.run(
                "format-patch", "-1", "--stdout", "--no-color", "--no-signature", sha
            )
            parts.append(out.decode("utf-8", "replace"))
        return "".join(parts)

    # ------------------------------------------------------------------------------ writes

    async def hash_object(self, data: bytes, typ: str = "blob") -> str:
        out = await self.git.run("hash-object", "-w", "-t", typ, "--stdin", input=data)
        return out.decode().strip()

    async def hash_files(self, files: list[Path]) -> list[str]:
        if not files:
            return []
        out = await self.git.run(
            "hash-object",
            "-w",
            "--no-filters",
            "--stdin-paths",
            input=("\n".join(str(f) for f in files) + "\n").encode(),
        )
        return out.decode().split()

    async def build_tree(self, base_tree: str | None, changes: list[Change]) -> str:
        """Apply ``changes`` on top of ``base_tree`` (``None``: empty) and write the tree."""
        fd, index = tempfile.mkstemp(prefix="index-", dir=self.tmp_dir)
        os.close(fd)
        os.unlink(index)  # git wants to create it
        env = {"GIT_INDEX_FILE": index}
        try:
            if base_tree:
                await self.git.run("read-tree", base_tree, env=env)
            existing: list[str] = []
            if base_tree:
                listed = await self.git.run("ls-files", "-z", env=env)
                existing = [p.decode("utf-8", "surrogateescape") for p in listed.split(b"\0") if p]
            present = set(existing)
            additions: list[str] = []
            subtrees: list[tuple[str, str]] = []
            doomed: set[str] = set()

            def remove(path: str) -> None:
                # The path itself, everything below it, and any parent that is a file.
                if path in present:
                    doomed.add(path)
                prefix = path + "/"
                doomed.update(p for p in existing if p.startswith(prefix))
                parts = path.split("/")
                doomed.update(
                    "/".join(parts[:i]) for i in range(1, len(parts))
                    if "/".join(parts[:i]) in present
                )

            for ch in changes:
                path = ch.path.strip("/")
                remove(path)
                if ch.content is None and ch.sha is None:
                    continue
                sha = ch.sha or await self.hash_object(ch.content or b"")
                if ch.mode in ("040000", "40000"):
                    subtrees.append((path, sha))
                else:
                    additions.append(f"{ch.mode} {sha}\t{path}")
            lines = [f"0 {ZERO_SHA}\t{p}" for p in sorted(doomed)]
            lines += additions
            for prefix, sha in subtrees:  # a whole tree placed at ``prefix``
                for e in await self.ls_tree(sha, recursive=True, trees=False):
                    lines.append(f"{e.mode} {e.sha}\t{prefix}/{e.path}")
            if lines:
                data = "".join(line + "\n" for line in lines).encode("utf-8", "surrogateescape")
                await self.git.run("update-index", "--index-info", input=data, env=env)
            return (await self.git.text("write-tree", env=env)).strip()
        finally:
            if os.path.exists(index):
                os.unlink(index)

    async def commit_tree(
        self, tree: str, parents: list[str], message: str, author: Person, committer: Person
    ) -> str:
        args = ["commit-tree", tree]
        for p in parents:
            args += ["-p", p]
        env = {**author.git_env("AUTHOR"), **committer.git_env("COMMITTER")}
        out = await self.git.run(*args, input=message.encode(), env=env)
        return out.decode().strip()

    async def update_ref(self, ref: str, new: str, old: str | None) -> None:
        """Compare-and-swap: ``old`` ``None`` means "must not exist"."""
        code, _, err = await self.git.run_full(
            "update-ref", "--no-deref", "-m", "mockyard", ref, new, old or ZERO_SHA
        )
        if code != 0:
            raise RefConflict(err.decode("utf-8", "replace").strip())

    async def delete_ref(self, ref: str, old: str) -> None:
        code, _, err = await self.git.run_full("update-ref", "--no-deref", "-d", ref, old)
        if code != 0:
            raise RefConflict(err.decode("utf-8", "replace").strip())

    async def check_ref_format(self, ref: str) -> bool:
        code, _, _ = await self.git.run_full("check-ref-format", ref)
        return code == 0


def _split_patches(text: str) -> dict[str, str]:
    """Split ``diff --git`` output into per-file hunks (GitHub's ``patch``: from ``@@``)."""
    out: dict[str, str] = {}
    blocks = re.split(r"^diff --git ", text, flags=re.M)
    for block in blocks[1:]:
        lines = block.split("\n")
        old = new = renamed = None
        for line in lines[1:]:
            if line.startswith("@@"):
                break
            if line.startswith("+++ b/"):
                new = line[6:]
            elif line.startswith("--- a/"):
                old = line[6:]
            elif line.startswith("rename to "):
                renamed = line[len("rename to ") :]
        path = new or renamed or old
        start = next((i for i, line in enumerate(lines) if line.startswith("@@")), None)
        if path is None or start is None:
            continue
        hunk = "\n".join(lines[start:]).rstrip("\n")
        out[path] = hunk
    return out
