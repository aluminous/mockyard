"""Derive images by appending layers to a cached base image, without a container build.

Layers are plain tar + gzip written in Python, reproducibly: entries sorted by path, one fixed
mtime (0 unless given), explicit modes and numeric ownership, no user or group names, gzip
with mtime 0 and no file name. Parent directories that the layer has to contain are written
with the metadata they already have in the base image (so appending `/usr/local/bin/kubectl`
does not reset `/usr/local`), and a layer that would write through a symlink in the base is
refused. The config gets the new diff_ids, history entries and the requested Env /
Entrypoint / Cmd / WorkingDir / Labels / User; the manifest gets the new layer descriptors
with the layer media type that matches the base manifest (OCI or Docker v2).

Identical inputs give identical bytes, so the output digest is a function of the inputs.
(It does depend on the zlib build used for gzip; the same machine always agrees with itself.)
"""

from __future__ import annotations

import copy
import gzip
import hashlib
import json
import os
import shutil
import tarfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

from mockyard.fetch.cache import Cache, sha256_bytes, sha256_file
from mockyard.fetch.errors import FetchError
from mockyard.fetch.oci import DOCKER_MANIFEST, OCI_MANIFEST

LAYER_MEDIA_TYPES = {
    OCI_MANIFEST: "application/vnd.oci.image.layer.v1.tar+gzip",
    DOCKER_MANIFEST: "application/vnd.docker.image.rootfs.diff.tar.gzip",
}
EPOCH = "1970-01-01T00:00:00Z"
_LAYER_FORMAT_VERSION = 1  # bump when the layer writer changes its output

Kind = Literal["file", "dir", "symlink"]


@dataclass(frozen=True)
class Entry:
    """One path in a layer. `path` is relative to `/`; content is `data` or a `source` file."""

    path: str
    kind: Kind = "file"
    data: bytes | None = None
    source: Path | None = None
    mode: int | None = None
    uid: int = 0
    gid: int = 0
    target: str = ""

    def normalized(self) -> Entry:
        path = self.path.strip("/")
        if not path or any(p in ("", ".", "..") for p in path.split("/")):
            raise FetchError(f"invalid path in layer: {self.path!r}")
        mode = self.mode
        if mode is None:
            mode = {"file": 0o644, "dir": 0o755, "symlink": 0o777}[self.kind]
        if self.kind == "file" and (self.data is None) == (self.source is None):
            raise FetchError(f"layer file {path}: give exactly one of data or source")
        return Entry(path, self.kind, self.data, self.source, mode, self.uid, self.gid,
                     self.target)

    def content_digest(self) -> str:
        if self.kind != "file":
            return ""
        if self.data is not None:
            return sha256_bytes(self.data)
        assert self.source is not None
        return sha256_file(self.source)


def file_entry(path: str, data: bytes, mode: int = 0o644, uid: int = 0, gid: int = 0) -> Entry:
    return Entry(path, "file", data=data, mode=mode, uid=uid, gid=gid)


def source_entry(path: str, source: Path, mode: int = 0o644, uid: int = 0, gid: int = 0) -> Entry:
    return Entry(path, "file", source=source, mode=mode, uid=uid, gid=gid)


def dir_entry(path: str, mode: int = 0o755, uid: int = 0, gid: int = 0) -> Entry:
    return Entry(path, "dir", mode=mode, uid=uid, gid=gid)


def symlink_entry(path: str, target: str, uid: int = 0, gid: int = 0) -> Entry:
    return Entry(path, "symlink", target=target, uid=uid, gid=gid)


@dataclass(frozen=True)
class Layer:
    entries: tuple[Entry, ...]
    comment: str


@dataclass
class ConfigChanges:
    env: dict[str, str] = field(default_factory=dict)
    entrypoint: list[str] | None = None
    cmd: list[str] | None = None
    workdir: str | None = None
    labels: dict[str, str] = field(default_factory=dict)
    user: str | None = None


@dataclass(frozen=True)
class LayerBlob:
    digest: str
    diff_id: str
    size: int
    media_type: str


class BaseImage(Protocol):
    manifest_digest: str
    manifest: dict[str, Any]
    config: dict[str, Any]
    platform: str


@dataclass
class DerivedImage:
    manifest_digest: str
    config_digest: str
    manifest: dict[str, Any]
    config: dict[str, Any]
    platform: str
    base_manifest_digest: str
    layers: list[LayerBlob]

    @property
    def size(self) -> int:
        return int(self.manifest["config"]["size"]) + sum(
            int(d["size"]) for d in self.manifest["layers"]
        )


@dataclass(frozen=True)
class PathMeta:
    kind: str  # dir, file, symlink, hardlink, other
    mode: int
    uid: int
    gid: int
    target: str = ""


# ----------------------------------------------------------------------- base image metadata


def _member_kind(ti: tarfile.TarInfo) -> str:
    if ti.isdir():
        return "dir"
    if ti.issym():
        return "symlink"
    if ti.islnk():
        return "hardlink"
    return "file" if ti.isreg() else "other"


def base_path_metadata(
    cache: Cache, manifest: dict[str, Any], paths: Iterable[str]
) -> dict[str, PathMeta | None]:
    """Final metadata of `paths` in the merged base image (whiteouts honoured).

    Memoised per (manifest, paths) under `<cache>/derived/`, since scanning a large base
    reads every layer header."""
    wanted = sorted({p.strip("/") for p in paths})
    key = hashlib.sha256(json.dumps([manifest["config"]["digest"], wanted]).encode()).hexdigest()
    memo = cache.derived_dir / "pathmeta" / f"{key}.json"
    if memo.is_file():
        raw = json.loads(memo.read_text())
        return {k: PathMeta(**v) if v else None for k, v in raw.items()}
    state: dict[str, PathMeta | None] = {w: None for w in wanted}
    wanted_set = set(wanted)
    for desc in manifest.get("layers", []):
        with tarfile.open(cache.path(desc["digest"]), "r:*") as tf:
            for ti in tf:
                name = ti.name
                while name.startswith("./"):
                    name = name[2:]
                name = name.strip("/")
                parent, _, base = name.rpartition("/")
                if base.startswith(".wh."):
                    if base == ".wh..wh..opq":
                        prefix = parent + "/" if parent else ""
                        for w in wanted:
                            if w.startswith(prefix) and w != parent:
                                state[w] = None
                    else:
                        target = f"{parent}/{base[4:]}" if parent else base[4:]
                        for w in wanted:
                            if w == target or w.startswith(target + "/"):
                                state[w] = None
                    continue
                if name in wanted_set:
                    state[name] = PathMeta(_member_kind(ti), ti.mode & 0o7777, ti.uid, ti.gid,
                                           ti.linkname)
    memo.parent.mkdir(parents=True, exist_ok=True)
    tmp = memo.with_name(f".{memo.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({k: (v.__dict__ if v else None) for k, v in state.items()}))
    os.replace(tmp, memo)
    return state


# ------------------------------------------------------------------------------ layer writer


def _plan_entries(
    entries: Sequence[Entry], base_meta: dict[str, PathMeta | None]
) -> list[Entry]:
    explicit: dict[str, Entry] = {}
    for e in (x.normalized() for x in entries):
        prev = explicit.get(e.path)
        if prev is not None and prev != e:
            raise FetchError(f"layer has two different entries for /{e.path}")
        explicit[e.path] = e
    planned = dict(explicit)
    for path in list(explicit):
        parts = path.split("/")
        for i in range(1, len(parts)):
            parent = "/".join(parts[:i])
            meta = base_meta.get(parent)
            if meta is not None and meta.kind != "dir":
                raise FetchError(
                    f"cannot add /{path}: /{parent} is a {meta.kind} in the base image"
                    + (f" (-> {meta.target})" if meta.target else ""),
                    hint="write to the real directory instead",
                )
            if parent in planned:
                if planned[parent].kind != "dir":
                    raise FetchError(f"layer puts /{path} below the non-directory /{parent}")
                continue
            if meta is not None:
                planned[parent] = Entry(parent, "dir", mode=meta.mode, uid=meta.uid, gid=meta.gid)
            else:
                planned[parent] = Entry(parent, "dir", mode=0o755)
    return [planned[k] for k in sorted(planned)]


def _layer_key(planned: Sequence[Entry], media_type: str, mtime: int) -> str:
    spec = [
        _LAYER_FORMAT_VERSION,
        media_type,
        mtime,
        [[e.path, e.kind, e.mode, e.uid, e.gid, e.target, e.content_digest()] for e in planned],
    ]
    return hashlib.sha256(json.dumps(spec).encode()).hexdigest()


def build_layer(
    cache: Cache,
    entries: Sequence[Entry],
    *,
    media_type: str,
    base_meta: dict[str, PathMeta | None] | None = None,
    mtime: int = 0,
) -> LayerBlob:
    """Write one reproducible layer into the cache (memoised by its inputs)."""
    planned = _plan_entries(entries, base_meta or {})
    key = _layer_key(planned, media_type, mtime)
    memo = cache.derived_dir / "layers" / f"{key}.json"
    if memo.is_file():
        try:
            info = json.loads(memo.read_text())
            if cache.has(info["digest"]):
                return LayerBlob(info["digest"], info["diff_id"], info["size"], media_type)
        except (OSError, ValueError, KeyError, TypeError):
            pass  # unreadable memo: a miss, rebuilt below
    with cache.temp_file(".tar") as raw, cache.temp_file(".tar.gz") as gz:
        with tarfile.open(raw, "w", format=tarfile.PAX_FORMAT) as tf:
            for e in planned:
                ti = tarfile.TarInfo(e.path)
                ti.mtime, ti.uid, ti.gid, ti.uname, ti.gname = mtime, e.uid, e.gid, "", ""
                ti.mode = e.mode or 0
                if e.kind == "dir":
                    ti.type = tarfile.DIRTYPE
                    tf.addfile(ti)
                elif e.kind == "symlink":
                    ti.type, ti.linkname = tarfile.SYMTYPE, e.target
                    tf.addfile(ti)
                elif e.data is not None:
                    ti.size = len(e.data)
                    tf.addfile(ti, _BytesReader(e.data))
                else:
                    assert e.source is not None
                    ti.size = e.source.stat().st_size
                    with e.source.open("rb") as f:
                        tf.addfile(ti, f)
        diff_id = sha256_file(raw)
        with raw.open("rb") as src, gz.open("wb") as dst:
            with gzip.GzipFile(filename="", mode="wb", fileobj=dst, mtime=0,
                               compresslevel=6) as g:
                shutil.copyfileobj(src, g, 1 << 20)
        size = gz.stat().st_size
        digest = cache.put_file(gz)
    memo.parent.mkdir(parents=True, exist_ok=True)
    tmp = memo.with_name(f".{memo.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"digest": digest, "diff_id": diff_id, "size": size}))
    os.replace(tmp, memo)
    return LayerBlob(digest, diff_id, size, media_type)


class _BytesReader:
    def __init__(self, data: bytes) -> None:
        self._data = memoryview(data)
        self._pos = 0

    def read(self, n: int = -1) -> bytes:
        end = len(self._data) if n < 0 else min(len(self._data), self._pos + n)
        chunk = bytes(self._data[self._pos:end])
        self._pos = end
        return chunk


# ------------------------------------------------------------------------------------ derive


def derive(
    cache: Cache,
    base: BaseImage,
    layers: Sequence[Layer],
    changes: ConfigChanges | None = None,
    *,
    base_name: str | None = None,
    created: str = EPOCH,
    mtime: int = 0,
) -> DerivedImage:
    """Append `layers` to `base` and store the new layers, config and manifest in the cache."""
    changes = changes or ConfigChanges()
    mtype = base.manifest.get("mediaType") or OCI_MANIFEST
    if mtype not in LAYER_MEDIA_TYPES:
        raise FetchError(f"cannot derive from a {mtype} manifest")
    for d in base.manifest.get("layers", []):
        if "zstd" in d.get("mediaType", ""):
            raise FetchError("cannot derive from a base with zstd layers (scan not supported)")
    parents = set()
    for layer in layers:
        for e in layer.entries:
            parts = e.path.strip("/").split("/")
            parents.update("/".join(parts[:i]) for i in range(1, len(parts)))
    base_meta = base_path_metadata(cache, base.manifest, parents) if parents else {}
    blobs = [build_layer(cache, layer.entries, media_type=LAYER_MEDIA_TYPES[mtype],
                         base_meta=base_meta, mtime=mtime) for layer in layers]

    cfg = copy.deepcopy(base.config)
    cfg.setdefault("rootfs", {"type": "layers", "diff_ids": []})
    cfg["rootfs"].setdefault("diff_ids", []).extend(b.diff_id for b in blobs)
    history = cfg.setdefault("history", [])
    for layer in layers:
        history.append({"created": created, "created_by": layer.comment,
                        "comment": "mockyard derive"})
    cfg["created"] = created
    c = cfg.setdefault("config", {})
    if changes.env:
        env: dict[str, str] = {}
        for item in c.get("Env") or []:
            k, _, v = item.partition("=")
            env[k] = v
        env.update(changes.env)
        c["Env"] = [f"{k}={v}" for k, v in env.items()]
    if changes.entrypoint is not None:
        c["Entrypoint"] = changes.entrypoint
        c["Cmd"] = changes.cmd  # a new Entrypoint resets Cmd (Dockerfile semantics)
    elif changes.cmd is not None:
        c["Cmd"] = changes.cmd
    if changes.workdir is not None:
        c["WorkingDir"] = changes.workdir
    if changes.user is not None:
        c["User"] = changes.user
    if changes.labels:
        c["Labels"] = {**(c.get("Labels") or {}), **changes.labels}
    cfg_bytes = json.dumps(cfg, separators=(",", ":"), sort_keys=True).encode()
    cfg_digest = cache.put_bytes(cfg_bytes)

    m = copy.deepcopy(base.manifest)
    m["config"] = {**m["config"], "digest": cfg_digest, "size": len(cfg_bytes)}
    m["layers"] = [*m.get("layers", []),
                   *({"mediaType": b.media_type, "digest": b.digest, "size": b.size}
                     for b in blobs)]
    if mtype == OCI_MANIFEST:
        ann = dict(m.get("annotations") or {})
        if base_name:
            ann["org.opencontainers.image.base.name"] = base_name
        ann["org.opencontainers.image.base.digest"] = base.manifest_digest
        m["annotations"] = ann
    m_bytes = json.dumps(m, separators=(",", ":"), sort_keys=True).encode()
    m_digest = cache.put_bytes(m_bytes)
    return DerivedImage(m_digest, cfg_digest, m, cfg, base.platform, base.manifest_digest, blobs)
