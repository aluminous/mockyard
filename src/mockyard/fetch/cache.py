"""Content-addressed cache shared by every fetched or derived artifact.

Layout (all under one root, `<workspace>/.tools/cache` unless `MOCKYARD_CACHE` is set):

    blobs/sha256/<hex>     every byte that came from outside or was derived: OCI manifests,
                           indexes, configs, layers, release binaries, wheels, plugins.
                           A file only appears here after its sha256 was checked.
    index.json             small lookup tables: url -> digest (for unpinned first fetches),
                           image reference -> digest (tags seen while online) and git state
                           key -> digest of its bundle (docs/fetch.md, "Git sources").
    git/<key>.git          bare repository per git source: the objects fetched from it.
    archives/<key>.tar     image archives written from blobs (derived, safe to delete).
    derived/               memo files of derive.py (layer keys, base directory metadata).
    tmp/                   partial downloads (resumed) and files being written.

Writes are atomic: content goes to `tmp/` and is renamed into place after verification.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from mockyard.fetch.errors import DigestMismatchError, FetchError

CACHE_ENV = "MOCKYARD_CACHE"
_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_CHUNK = 1 << 20


def default_cache_dir(workspace: Path | None = None) -> Path:
    env = os.environ.get(CACHE_ENV)
    if env:
        return Path(env).expanduser()
    return (workspace or Path.cwd()) / ".tools" / "cache"


def normalize_digest(value: str) -> str:
    """Accept `sha256:<hex>` or a bare hex string; return `sha256:<hex>` (lowercase)."""
    v = value.strip().lower()
    if not v.startswith("sha256:"):
        v = "sha256:" + v
    if not _HEX_RE.match(v[7:]):
        raise FetchError(f"not a sha256 digest: {value!r}", hint="expected sha256:<64 hex>")
    return v


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(_CHUNK), b""):
            h.update(chunk)
    return "sha256:" + h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


class Cache:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.blobs_dir = self.root / "blobs" / "sha256"
        self.tmp_dir = self.root / "tmp"
        self.archives_dir = self.root / "archives"
        self.derived_dir = self.root / "derived"
        self.index_path = self.root / "index.json"
        for d in (self.blobs_dir, self.tmp_dir, self.archives_dir, self.derived_dir):
            d.mkdir(parents=True, exist_ok=True)
        self._index_lock = threading.Lock()

    # -- blobs ------------------------------------------------------------------------------
    def path(self, digest: str) -> Path:
        return self.blobs_dir / normalize_digest(digest)[7:]

    def has(self, digest: str) -> bool:
        return self.path(digest).is_file()

    def read_bytes(self, digest: str) -> bytes:
        return self.path(digest).read_bytes()

    def read_json(self, digest: str) -> Any:
        return json.loads(self.read_bytes(digest))

    def size(self, digest: str) -> int:
        return self.path(digest).stat().st_size

    def verify(self, digest: str) -> bool:
        """True when the blob exists and still hashes to its name."""
        p = self.path(digest)
        return p.is_file() and sha256_file(p) == normalize_digest(digest)

    def put_file(
        self, src: Path, digest: str | None = None, *, size: int | None = None, what: str = ""
    ) -> str:
        """Move `src` into the cache after checking its sha256 (and size). Returns the digest.

        On a mismatch `src` is deleted and nothing is stored."""
        actual = sha256_file(src)
        label = what or str(src.name)
        if digest is not None and actual != normalize_digest(digest):
            src.unlink(missing_ok=True)
            raise DigestMismatchError(label, expected=normalize_digest(digest), actual=actual)
        if size is not None and src.stat().st_size != size:
            got = src.stat().st_size
            src.unlink(missing_ok=True)
            raise FetchError(f"size mismatch for {label}: expected {size} bytes, got {got}")
        dest = self.path(actual)
        if dest.is_file():
            src.unlink(missing_ok=True)
        else:
            src.chmod(0o644)
            os.replace(src, dest)
        return actual

    def put_bytes(self, data: bytes) -> str:
        digest = sha256_bytes(data)
        dest = self.path(digest)
        if not dest.is_file():
            with self.temp_file(suffix=".new") as tmp:
                tmp.write_bytes(data)
                tmp.chmod(0o644)
                os.replace(tmp, dest)
        return digest

    def copy_out(self, digest: str, dest: Path, *, mode: int = 0o644) -> Path:
        """Atomically place a copy of a blob at `dest`."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        # Unique per process and thread: several threads may place the same blob at once.
        tmp = dest.with_name(f".{dest.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        shutil.copyfile(self.path(digest), tmp)
        tmp.chmod(mode)
        os.replace(tmp, dest)
        return dest

    def all_digests(self) -> list[str]:
        return sorted("sha256:" + p.name for p in self.blobs_dir.iterdir() if _HEX_RE.match(p.name))

    # -- temp files -------------------------------------------------------------------------
    @contextlib.contextmanager
    def temp_file(self, suffix: str = "") -> Iterator[Path]:
        fd, name = tempfile.mkstemp(dir=self.tmp_dir, suffix=suffix)
        os.close(fd)
        path = Path(name)
        try:
            yield path
        finally:
            path.unlink(missing_ok=True)

    def partial_path(self, key: str) -> Path:
        return self.tmp_dir / f"{key}.partial"

    @contextlib.contextmanager
    def file_lock(self, key: str) -> Iterator[None]:
        """Cross-process lock for one artifact (concurrent `mockyard` runs share a cache)."""
        path = self.tmp_dir / f"{key}.lock"
        with path.open("a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    # -- index ------------------------------------------------------------------------------
    def _read_index(self) -> dict[str, dict[str, str]]:
        try:
            data = json.loads(self.index_path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            data = {}
        return {"urls": dict(data.get("urls", {})), "refs": dict(data.get("refs", {})),
                "git": dict(data.get("git", {}))}

    def _update_index(self, table: str, updates: dict[str, str]) -> None:
        with self._index_lock, self.file_lock("index"):
            data = self._read_index()
            data[table].update(updates)
            tmp = self.index_path.with_name(f".index.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
            os.replace(tmp, self.index_path)

    def lookup_url(self, url: str) -> str | None:
        return self._read_index()["urls"].get(url)

    def record_url(self, url: str, digest: str) -> None:
        self._update_index("urls", {url: normalize_digest(digest)})

    def lookup_ref(self, ref: str) -> str | None:
        return self._read_index()["refs"].get(ref)

    def record_ref(self, ref: str, digest: str) -> None:
        self._update_index("refs", {ref: normalize_digest(digest)})

    def lookup_git(self, key: str) -> str | None:
        """Digest of the git bundle last built for a git state key (see `gitsource`)."""
        return self._read_index()["git"].get(key)

    def record_git(self, key: str, digest: str) -> None:
        self._update_index("git", {key: normalize_digest(digest)})

    @property
    def git_dir(self) -> Path:
        return self.root / "git"

    def index_tables(self) -> dict[str, dict[str, str]]:
        return self._read_index()

    def merge_index(self, urls: dict[str, str], refs: dict[str, str],
                    git: dict[str, str] | None = None) -> None:
        if urls:
            self._update_index("urls", {k: normalize_digest(v) for k, v in urls.items()})
        if refs:
            self._update_index("refs", {k: normalize_digest(v) for k, v in refs.items()})
        if git:
            self._update_index("git", {k: normalize_digest(v) for k, v in git.items()})
