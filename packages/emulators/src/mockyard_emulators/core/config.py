"""The ``config/`` side of the contract: named sections, explicit reconcile, status entity."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from mockyard_emulators.core.client import EventSink
from mockyard_emulators.core.journal import entity_path

log = logging.getLogger(__name__)

GENERATION_FILE = ".generation"
STATUS_ENTITY = "config-status"

Loader = Callable[[Path], Any]
"""Called with the section's path (file or directory; it may not exist). Raise to reject.
A returned mapping is shown as ``detail`` in the status."""


@dataclass
class _Section:
    name: str
    rel_path: str
    loader: Loader
    seed_tree: bool = False
    seen_hash: str | None = None
    status: dict[str, Any] | None = None


LARGE_FILE = 1 << 20
"""Files from this size on are hashed once per (size, mtime_ns, inode, device), not per poll."""

_digests: dict[str, tuple[tuple[int, int, int, int], bytes]] = {}
_digests_lock = threading.Lock()


def _file_part(file: Path) -> bytes:
    """What a file contributes to :func:`content_hash`: its bytes, or for a large file the
    sha256 of its bytes, re-read only when its size, mtime, inode or device changed (a file
    replaced by rename always gets a new inode). Small files are always read in full."""
    st = file.stat()
    if st.st_size < LARGE_FILE:
        return file.read_bytes()
    key = str(file.resolve())
    stamp = (st.st_size, st.st_mtime_ns, st.st_ino, st.st_dev)
    with _digests_lock:
        hit = _digests.get(key)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    h = hashlib.sha256()
    with file.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    part = b"sha256:" + h.hexdigest().encode()
    with _digests_lock:
        _digests[key] = (stamp, part)
    return part


def content_hash(path: Path, *, seed_tree: bool = False) -> str:
    """sha256 over a file, or over a directory's non-hidden files (relative path + bytes;
    for files of ``LARGE_FILE`` bytes or more, their cached sha256 instead of the bytes).

    ``seed_tree`` hashes a directory the way the GHES seed import reads it
    (``mockyard_emulators.ghes.repos._walk``): hidden names count (``.github/``, ``.gitignore``, a
    repository named ``.github``), only ``.git`` directories are skipped, and each entry carries
    its git mode (the executable bit; a symlink by its target)."""
    if not path.exists():
        return "absent"
    h = hashlib.sha256()
    if path.is_file():
        h.update(b"file\0" + _file_part(path))
        return h.hexdigest()
    for file in sorted(path.rglob("*")):
        rel = file.relative_to(path)
        if seed_tree:
            if ".git" in rel.parts:
                continue
            if file.is_symlink():
                part = b"120000\0" + os.fsencode(file.readlink())
            elif file.is_file():
                mode = b"100755" if file.stat().st_mode & 0o111 else b"100644"
                part = mode + b"\0" + _file_part(file)
            else:
                continue
        elif not file.is_file() or any(name.startswith(".") for name in rel.parts):
            continue
        else:
            part = _file_part(file)
        h.update(rel.as_posix().encode() + b"\0" + part + b"\0")
    return h.hexdigest()


class ConfigRegistry:
    """Components register sections; :meth:`reconcile` applies changed ones and reports status.

    A section is re-applied when its content hash changes, or for every section when
    ``config/.generation`` changes. Each process has its own registry for its own sections; the
    result is emitted as the entity ``config-status/<component>`` (projected to
    ``state/config-status/<component>.yaml``).
    """

    def __init__(self, root: str | os.PathLike[str], sink: EventSink, component: str) -> None:
        self.root = Path(root)
        self.sink = sink
        self.component = component
        self.status_entity = entity_path(STATUS_ENTITY, component)
        self._sections: dict[str, _Section] = {}
        self._generation: str | None = None
        self._lock = threading.Lock()

    def register(
        self, name: str, rel_path: str, loader: Loader, *, seed_tree: bool = False
    ) -> None:
        """``rel_path`` is relative to the config root, e.g. ``ghes.yaml`` or ``spinnaker/x/``.
        ``seed_tree``: hash the section as :func:`content_hash` does with ``seed_tree``."""
        pure = PurePosixPath(rel_path)
        if pure.is_absolute() or ".." in pure.parts or not pure.parts:
            raise ValueError(f"invalid config section path {rel_path!r}")
        if name in self._sections:
            raise ValueError(f"config section {name!r} already registered")
        self._sections[name] = _Section(name, pure.as_posix(), loader, seed_tree)

    def status(self) -> dict[str, Any]:
        return {
            "component": self.component,
            "generation": self._generation,
            "sections": {n: s.status for n, s in sorted(self._sections.items())},
        }

    def reconcile(self, *, force: bool = False) -> dict[str, Any]:
        """Apply changed sections; emit the status entity if anything changed. Returns status."""
        with self._lock:
            gen_file = self.root / GENERATION_FILE
            generation = gen_file.read_text().strip() if gen_file.exists() else None
            forced = force or generation != self._generation
            self._generation = generation
            changed = False
            for section in self._sections.values():
                path = self.root / section.rel_path
                digest = content_hash(path, seed_tree=section.seed_tree)
                if not forced and digest == section.seen_hash:
                    continue
                section.seen_hash = digest
                section.status = self._apply(section, path, digest)
                changed = True
            status = self.status()
            if changed:
                self.sink.emit(
                    "control.config.reconciled",
                    {
                        "applied": sorted(
                            n
                            for n, s in status["sections"].items()
                            if s and s["status"] == "applied"
                        ),
                        "rejected": sorted(
                            n
                            for n, s in status["sections"].items()
                            if s and s["status"] == "rejected"
                        ),
                    },
                    entity=self.status_entity,
                    state=status,
                )
            return status

    @staticmethod
    def _apply(section: _Section, path: Path, digest: str) -> dict[str, Any]:
        base: dict[str, Any] = {"path": section.rel_path, "hash": digest}
        try:
            detail = section.loader(path)
        except Exception as exc:
            log.warning("config section %s rejected: %s", section.name, exc)
            return {"status": "rejected", **base, "error": f"{type(exc).__name__}: {exc}"}
        out = {"status": "applied", **base}
        if isinstance(detail, dict):
            out["detail"] = detail
        return out

    async def poll(self, interval: float = 5.0) -> None:
        """Slow poll loop (cancel to stop). Loaders run on a worker thread."""
        while True:
            try:
                await asyncio.to_thread(self.reconcile)
            except Exception:
                log.exception("config reconcile failed")
            await asyncio.sleep(interval)
