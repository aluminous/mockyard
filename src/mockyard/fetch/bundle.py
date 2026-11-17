"""Offline bundle: the part of the cache a lock names, as one tar.

Format (an uncompressed tar; layers are already gzip):

    mockyard-bundle.json   first member: {"format": "mockyard-bundle", "version": 1,
                           "platforms": [...], "blobs": [{"digest", "size"}, ...],
                           "urls": {url: digest}, "refs": {image ref: digest},
                           "git": {git state key: bundle digest}}
    lock.yaml              the lock the bundle was made from
    blobs/sha256/<hex>     one member per blob, sorted

Import is strict: only those member names, only regular files (no links, devices or
directories), no duplicates, every blob hashed while it is extracted and compared with its
name and with the size in the manifest. A blob is renamed into the cache only after it
verified. After an import, `fetch --lock` and the image recipes work with `--offline`.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import tarfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

from mockyard.fetch.cache import Cache, normalize_digest
from mockyard.fetch.errors import FetchError
from mockyard.fetch.gitsource import cached_bundle
from mockyard.fetch.lock import Lock, dump_lock, image_ref_map, lock_blobs

FORMAT = "mockyard-bundle"
MANIFEST_NAME = "mockyard-bundle.json"
LOCK_NAME = "lock.yaml"
SMALL_JSON = 256 << 10
_BLOB_RE = re.compile(r"^blobs/sha256/([0-9a-f]{64})$")


@dataclass
class BundleReport:
    path: str
    blobs: int = 0
    bytes: int = 0
    platforms: list[str] = field(default_factory=list)
    host_platforms: list[str] = field(default_factory=list)
    imported: int = 0
    already_present: int = 0
    seconds: float = 0.0
    lock_text: str = ""
    digests: set[str] = field(default_factory=set)
    """Every blob the bundle carries (verified)."""
    small_json: dict[str, Any] = field(default_factory=dict)
    """Blobs under 256 KiB that parse as JSON (manifests, indexes, configs), by digest."""
    git_index: dict[str, str] = field(default_factory=dict)
    """Git state key -> bundle digest (the git sources the bundle carries)."""

    def to_dict(self) -> dict[str, Any]:
        return {"ok": True, "path": self.path, "blobs": self.blobs, "bytes": self.bytes,
                "platforms": self.platforms, "host_platforms": self.host_platforms,
                "imported": self.imported,
                "already_present": self.already_present, "seconds": round(self.seconds, 2)}


def _add_bytes(tf: tarfile.TarFile, name: str, data: bytes) -> None:
    ti = tarfile.TarInfo(name)
    ti.size, ti.mtime, ti.mode, ti.uid, ti.gid = len(data), 0, 0o644, 0, 0
    tf.addfile(ti, io.BytesIO(data))


def export_bundle(lock: Lock, cache: Cache, out: Path, *, platforms: list[str],
                  hosts: list[str] | None = None) -> BundleReport:
    """Write the blobs `lock` names for node `platforms` and host platforms `hosts` (host
    binaries such as Kind; None: every host platform the lock pins)."""
    start = time.monotonic()
    blobs, _ = lock_blobs(lock, cache, platforms=platforms, strict=True, hosts=hosts)
    digests = sorted(blobs)
    urls = {u: d for u, d in cache.index_tables()["urls"].items() if d in blobs}
    urls.update({f.url: f"sha256:{f.sha256}" for f in lock.files if f.sha256
                 and f"sha256:{f.sha256}" in blobs})
    manifest = {
        "format": FORMAT,
        "version": 1,
        "platforms": sorted(platforms),
        "host_platforms": sorted(hosts) if hosts is not None else sorted(
            {f.host_platform for f in lock.files if f.host_platform}),
        "blobs": [{"digest": d, "size": cache.size(d)} for d in digests],
        "urls": dict(sorted(urls.items())),
        "refs": dict(sorted(image_ref_map(lock).items())),
        "git": {g.state_key(): d for g in lock.git if (d := cached_bundle(g, cache))},
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f".{out.name}.{os.getpid()}.tmp")
    total = 0
    try:
        with tarfile.open(tmp, "w", format=tarfile.PAX_FORMAT) as tf:
            _add_bytes(tf, MANIFEST_NAME, json.dumps(manifest, indent=1).encode())
            _add_bytes(tf, LOCK_NAME, dump_lock(lock).encode())
            for d in digests:
                path = cache.path(d)
                ti = tarfile.TarInfo(f"blobs/sha256/{d[7:]}")
                ti.size, ti.mtime, ti.mode, ti.uid, ti.gid = path.stat().st_size, 0, 0o644, 0, 0
                total += ti.size
                with path.open("rb") as f:
                    tf.addfile(ti, f)
        os.replace(tmp, out)
    finally:
        tmp.unlink(missing_ok=True)
    return BundleReport(str(out), blobs=len(digests), bytes=total, platforms=sorted(platforms),
                        host_platforms=manifest["host_platforms"],
                        seconds=time.monotonic() - start, lock_text=dump_lock(lock))


def _check_member(ti: tarfile.TarInfo, seen: set[str]) -> str:
    name = ti.name
    if name.startswith("/") or "\\" in name or any(p in ("..", "") for p in name.split("/")):
        raise FetchError(f"bundle rejected: unsafe member path {name!r}",
                         hint="the bundle was not made by `mockyard bundle export` or was altered")
    if not ti.isreg():
        kind = "link" if (ti.issym() or ti.islnk()) else "non-regular file"
        raise FetchError(f"bundle rejected: member {name!r} is a {kind}",
                         hint="bundles only contain regular files")
    if name not in (MANIFEST_NAME, LOCK_NAME) and not _BLOB_RE.match(name):
        raise FetchError(f"bundle rejected: unexpected member {name!r}")
    if name in seen:
        raise FetchError(f"bundle rejected: member {name!r} appears twice")
    seen.add(name)
    return name


def _stream_verify(src: IO[bytes], dst: IO[bytes] | None) -> tuple[str, int]:
    h = hashlib.sha256()
    n = 0
    for chunk in iter(lambda: src.read(1 << 20), b""):
        h.update(chunk)
        n += len(chunk)
        if dst is not None:
            dst.write(chunk)
    return "sha256:" + h.hexdigest(), n


def import_bundle(path: Path, cache: Cache, *, verify_only: bool = False) -> BundleReport:
    """Verify a bundle and (unless `verify_only`) add its blobs and index to the cache."""
    start = time.monotonic()
    report = BundleReport(str(path))
    seen: set[str] = set()
    manifest: dict[str, Any] | None = None
    sizes: dict[str, int] = {}
    try:
        tf = tarfile.open(path, "r:*")
    except (OSError, tarfile.TarError) as e:
        raise FetchError(f"cannot read bundle {path}: {e}") from None
    with tf:
        for ti in tf:
            name = _check_member(ti, seen)
            f = tf.extractfile(ti)
            assert f is not None
            if manifest is None:
                if name != MANIFEST_NAME:
                    raise FetchError(f"bundle rejected: first member must be {MANIFEST_NAME}")
                try:
                    manifest = json.loads(f.read(16 << 20))
                except json.JSONDecodeError:
                    raise FetchError("bundle rejected: manifest is not JSON") from None
                if manifest.get("format") != FORMAT or manifest.get("version") != 1:
                    raise FetchError("bundle rejected: not a mockyard bundle (version 1)")
                for b in manifest.get("blobs", []):
                    sizes[normalize_digest(b["digest"])] = int(b["size"])
                report.platforms = list(manifest.get("platforms", []))
                report.host_platforms = list(manifest.get("host_platforms", []))
                report.git_index = {str(k): normalize_digest(str(v))
                                    for k, v in dict(manifest.get("git", {})).items()}
                continue
            if name == LOCK_NAME:
                report.lock_text = f.read(16 << 20).decode()
                continue
            m = _BLOB_RE.match(name)
            assert m
            digest = f"sha256:{m.group(1)}"
            if digest not in sizes:
                raise FetchError(f"bundle rejected: {name} is not listed in the manifest")
            if sizes[digest] <= SMALL_JSON:
                data = f.read(SMALL_JSON + 1)
                try:
                    report.small_json[digest] = json.loads(data)
                except (ValueError, UnicodeDecodeError):
                    pass
                f = io.BytesIO(data)
            if verify_only or cache.has(digest):
                actual, n = _stream_verify(f, None)
                if cache.has(digest) and not verify_only:
                    report.already_present += 1
            else:
                with cache.temp_file(".import") as tmp:
                    with tmp.open("wb") as out:
                        actual, n = _stream_verify(f, out)
                    if actual == digest and n == sizes[digest]:
                        tmp.chmod(0o644)
                        os.replace(tmp, cache.path(digest))
                        report.imported += 1
            if actual != digest:
                raise FetchError(
                    f"bundle rejected: {name} has sha256 {actual}, expected {digest}",
                    hint="the bundle is corrupt or was tampered with; blobs imported before "
                    "this one were verified and stay in the cache",
                )
            if n != sizes[digest]:
                raise FetchError(f"bundle rejected: {name} is {n} bytes, manifest says "
                                 f"{sizes[digest]}")
            report.blobs += 1
            report.bytes += n
            report.digests.add(digest)
    if manifest is None:
        raise FetchError("bundle rejected: it is empty")
    missing = sorted(set(sizes) - {f"sha256:{n[13:]}" for n in seen if n.startswith("blobs/")})
    if missing:
        raise FetchError(f"bundle rejected: {len(missing)} listed blob(s) missing, first "
                         f"{missing[0]}")
    if not verify_only:
        git = {k: v for k, v in report.git_index.items() if v in report.digests}
        cache.merge_index(dict(manifest.get("urls", {})), dict(manifest.get("refs", {})), git)
    report.seconds = time.monotonic() - start
    return report
