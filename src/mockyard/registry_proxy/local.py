"""Local images: exported from the host runtime's image store and converted to OCI images.

The runtime API (Podman's libpod API or Docker's Engine API) is reached through its Unix
socket, mounted into the proxy container. Per manifest request the proxy inspects the local
name once (`GET .../images/<name>/json`, about 2 ms); only a new image ID causes an export
(`GET .../images/<id>/get`), which is read as a stream: every archive member is hashed while it
is written into the store, so nothing is read twice.

Two archive shapes are understood:

* **docker-archive** (Podman; Docker with the classic image store): `manifest.json` names the
  config and the layer tars. The layers stay uncompressed (`application/vnd.oci.image.layer.
  v1.tar`, digest = diff_id, which containerd checks on unpack) and an OCI manifest is written
  over them. The config digest must equal the image ID.
* **OCI layout** (`index.json`, Docker 25+ with the containerd image store): the image's own
  manifest and blobs are served as they are (layers may be compressed). The image ID is the
  digest of that manifest (or of the index holding it).

Store layout (`<store>/`): `blobs/sha256/<hex>`, `exports/<image id>.json` (local names,
manifest digest, every blob digest, export time), `tmp/`.

Clean-up rule: after every export, per local source name only the `keep` most recent exports
(default 3) are kept; blobs no kept export names are deleted. The current build is therefore
always served, and a workload pinned to one of the two previous builds (`mockyard reload`) can
still be pulled again.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import platform
import socket
import tarfile
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
OCI_CONFIG = "application/vnd.oci.image.config.v1+json"
OCI_LAYER_TAR = "application/vnd.oci.image.layer.v1.tar"
DOCKER_LIST = "application/vnd.docker.distribution.manifest.list.v2+json"
DEFAULT_KEEP = 3

API_PREFIX = {"podman": "/v4.0.0/libpod", "docker": "/v1.41"}
"""Path prefix of the image endpoints per runtime API flavour."""


class LocalImageError(RuntimeError):
    pass


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float = 600) -> None:
        super().__init__("localhost", timeout=timeout)
        self.socket_path = path

    def connect(self) -> None:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self.socket_path)
        self.sock = s


class RuntimeAPI:
    """The two image calls the proxy makes, nothing else (inspect and export)."""

    def __init__(self, socket_path: str, flavour: str = "podman") -> None:
        if flavour not in API_PREFIX:
            raise ValueError(f"unknown runtime API {flavour!r}")
        self.socket_path = socket_path
        self.prefix = API_PREFIX[flavour]

    def _get(self, path: str) -> tuple[UnixHTTPConnection, http.client.HTTPResponse]:
        conn = UnixHTTPConnection(self.socket_path)
        conn.request("GET", self.prefix + path)
        return conn, conn.getresponse()

    def image_id(self, name: str) -> str | None:
        """The image ID (hex, without `sha256:`) behind a local name; None when absent."""
        conn, resp = self._get(f"/images/{urllib.parse.quote(name, safe='')}/json")
        try:
            body = resp.read()
        finally:
            conn.close()
        if resp.status == 404:
            return None
        if resp.status != 200:
            raise LocalImageError(f"inspect {name}: HTTP {resp.status} {body[:200]!r}")
        return str(json.loads(body)["Id"]).removeprefix("sha256:")

    @contextmanager
    def export(self, image_id: str) -> Iterator[BinaryIO]:
        if self.prefix.endswith("libpod"):
            path = f"/images/{image_id}/get?format=docker-archive"
        else:  # Docker refuses a bare 64-digit ID ("invalid repository name")
            path = f"/images/sha256:{image_id}/get"
        conn, resp = self._get(path)
        try:
            if resp.status != 200:
                raise LocalImageError(f"export {image_id[:12]}: HTTP {resp.status} "
                                      f"{resp.read()[:200]!r}")
            yield resp  # type: ignore[misc]
        finally:
            conn.close()


@dataclass
class Export:
    image_id: str
    sources: list[str]
    manifest: str
    blobs: list[str]
    time: float
    bytes: int = 0

    def to_json(self) -> str:
        return json.dumps({"image_id": self.image_id, "sources": sorted(self.sources),
                           "manifest": self.manifest, "blobs": self.blobs, "time": self.time,
                           "bytes": self.bytes}, sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> Export:
        d = json.loads(text)
        return cls(d["image_id"], list(d["sources"]), d["manifest"], list(d["blobs"]),
                   float(d["time"]), int(d.get("bytes", 0)))


def oci_manifest(config: tuple[str, int], layers: list[tuple[str, int]]) -> bytes:
    """The OCI manifest over a docker-archive's config and uncompressed layers, serialised
    deterministically (so the digest only depends on the image's content)."""
    doc = {
        "schemaVersion": 2,
        "mediaType": OCI_MANIFEST,
        "config": {"mediaType": OCI_CONFIG, "digest": config[0], "size": config[1]},
        "layers": [{"mediaType": OCI_LAYER_TAR, "digest": d, "size": s} for d, s in layers],
    }
    return json.dumps(doc, separators=(",", ":")).encode()


def _node_arch() -> str:
    m = platform.machine().lower()
    return {"x86_64": "amd64", "aarch64": "arm64"}.get(m, m)


class LocalStore:
    def __init__(self, root: Path, api: RuntimeAPI | None, *, keep: int = DEFAULT_KEEP,
                 log: Callable[[dict[str, Any]], None] | None = None) -> None:
        self.root = Path(root)
        self.api = api
        self.keep = max(1, keep)
        self.log = log or (lambda _e: None)
        self.blobs = self.root / "blobs" / "sha256"
        self.exports_dir = self.root / "exports"
        self.tmp = self.root / "tmp"
        for d in (self.blobs, self.exports_dir, self.tmp):
            d.mkdir(parents=True, exist_ok=True)
        for leftover in self.tmp.iterdir():  # an export interrupted by a restart
            leftover.unlink(missing_ok=True)
        self._lock = threading.Lock()  # exports and clean-up, one at a time

    # -- reading ---------------------------------------------------------------------------
    def blob_path(self, digest: str) -> Path:
        return self.blobs / digest.removeprefix("sha256:")

    def exports(self) -> list[Export]:
        out = []
        for p in self.exports_dir.glob("*.json"):
            try:
                out.append(Export.from_json(p.read_text()))
            except (OSError, ValueError, KeyError):
                continue
        return sorted(out, key=lambda e: e.time)

    def export_for(self, image_id: str) -> Export | None:
        p = self.exports_dir / f"{image_id}.json"
        try:
            return Export.from_json(p.read_text())
        except (OSError, ValueError, KeyError):
            return None

    def allowed(self, sources: set[str], digest: str) -> bool:
        """Is `digest` part of a kept export of one of these local names?"""
        return any(digest in e.blobs for e in self.exports() if sources & set(e.sources)) and \
            self.blob_path(digest).is_file()

    # -- the request path ------------------------------------------------------------------
    def manifest(self, source: str) -> tuple[str, dict[str, Any]] | None:
        """(manifest digest, details) of the image currently behind `source`; exports it
        when its image ID is new. None when the runtime has no such image."""
        if self.api is None:
            raise LocalImageError("no runtime API socket is mounted (no local images declared)")
        t0 = time.monotonic()
        image_id = self.api.image_id(source)
        if image_id is None:
            return None
        info: dict[str, Any] = {"image_id": image_id[:12],
                                "inspect_s": round(time.monotonic() - t0, 4)}
        done = self.export_for(image_id)
        if done is not None and source in done.sources and self.blob_path(done.manifest).is_file():
            return done.manifest, {**info, "exported": False}
        with self._lock:
            done = self.export_for(image_id)
            if done is not None and self.blob_path(done.manifest).is_file():
                if source not in done.sources:  # a second local name for the same image
                    done.sources.append(source)
                    self._write_export(done)
                return done.manifest, {**info, "exported": False}
            t1 = time.monotonic()
            exp = self._export(source, image_id)
            info.update(exported=True, export_s=round(time.monotonic() - t1, 3),
                        bytes=exp.bytes)
            self.log({"event": "local-export", "source": source, "manifest": exp.manifest,
                      **info})
            self._cleanup()
        return exp.manifest, info

    # -- export ----------------------------------------------------------------------------
    def _put_stream(self, f: BinaryIO) -> tuple[str, int]:
        h = hashlib.sha256()
        tmp = self.tmp / f"{threading.get_ident()}.part"
        size = 0
        with open(tmp, "wb") as out:
            while chunk := f.read(1 << 20):
                h.update(chunk)
                out.write(chunk)
                size += len(chunk)
        digest = "sha256:" + h.hexdigest()
        os.replace(tmp, self.blob_path(digest))
        return digest, size

    def _put_bytes(self, data: bytes) -> str:
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        p = self.blob_path(digest)
        if not p.is_file():
            tmp = self.tmp / f"{threading.get_ident()}.part"
            tmp.write_bytes(data)
            os.replace(tmp, p)
        return digest

    def _export(self, source: str, image_id: str) -> Export:
        assert self.api is not None
        members: dict[str, tuple[str, int]] = {}
        small: dict[str, bytes] = {}
        total = 0
        with self.api.export(image_id) as stream, tarfile.open(fileobj=stream, mode="r|") as tf:
            for m in tf:
                if not m.isfile():
                    continue
                f = tf.extractfile(m)
                if f is None:
                    continue
                if m.name in ("manifest.json", "index.json", "oci-layout", "repositories"):
                    small[m.name] = f.read()
                    continue
                digest, size = self._put_stream(f)
                members[m.name] = (digest, size)
                total += size
        if "index.json" in small:
            manifest, blobs = self._from_oci_layout(json.loads(small["index.json"]), members)
        elif "manifest.json" in small:
            manifest, blobs = self._from_docker_archive(json.loads(small["manifest.json"]),
                                                        members, image_id)
        else:
            raise LocalImageError(f"export of {source} ({image_id[:12]}) has neither "
                                  "manifest.json nor index.json")
        exp = Export(image_id, [source], manifest, sorted(set(blobs) | {manifest}), time.time(),
                     total)
        self._write_export(exp)
        return exp

    def _write_export(self, exp: Export) -> None:
        tmp = self.tmp / f"{exp.image_id}.json"
        tmp.write_text(exp.to_json())
        os.replace(tmp, self.exports_dir / f"{exp.image_id}.json")

    def _from_docker_archive(self, entries: list[dict[str, Any]],
                             members: dict[str, tuple[str, int]],
                             image_id: str) -> tuple[str, list[str]]:
        entry = entries[0]
        config = members[entry["Config"]]
        if config[0].removeprefix("sha256:") != image_id:
            raise LocalImageError(f"config digest {config[0]} is not the image ID {image_id}")
        layers = [members[name] for name in entry["Layers"]]
        manifest = self._put_bytes(oci_manifest(config, layers))
        return manifest, [config[0], *(d for d, _ in layers)]

    def _from_oci_layout(self, index: dict[str, Any],
                         members: dict[str, tuple[str, int]]) -> tuple[str, list[str]]:
        stored = {d for d, _ in members.values()}
        desc = (index.get("manifests") or [{}])[0]
        digest = desc.get("digest", "")
        if digest not in stored:
            raise LocalImageError(f"OCI layout names {digest or 'no manifest'}, not in the archive")
        doc = json.loads(self.blob_path(digest).read_bytes())
        if doc.get("mediaType") in (OCI_INDEX, DOCKER_LIST) or "manifests" in doc:
            arch = _node_arch()
            pick = [m for m in doc.get("manifests", [])
                    if (m.get("platform") or {}).get("architecture") == arch
                    and m.get("digest") in stored]
            if not pick:
                raise LocalImageError(f"no linux/{arch} manifest in the exported index {digest}")
            digest = pick[0]["digest"]
            doc = json.loads(self.blob_path(digest).read_bytes())
        blobs = [doc["config"]["digest"], *(layer["digest"] for layer in doc.get("layers", []))]
        lost = [b for b in blobs if b not in stored]
        if lost:
            raise LocalImageError(f"exported manifest {digest} names {lost[0]}, not in the archive")
        return digest, blobs

    # -- clean-up --------------------------------------------------------------------------
    def _cleanup(self) -> None:
        """Keep the `keep` newest exports per source; delete blobs none of them names."""
        by_source: dict[str, list[Export]] = {}
        exports = self.exports()
        for e in exports:
            for src in e.sources:
                by_source.setdefault(src, []).append(e)
        kept_ids: set[str] = set()
        for exps in by_source.values():
            exps.sort(key=lambda e: e.time, reverse=True)
            kept_ids.update(e.image_id for e in exps[: self.keep])
        keep: set[str] = set()
        dropped = 0
        for e in exports:
            if e.image_id in kept_ids:
                keep.update(e.blobs)
            else:
                (self.exports_dir / f"{e.image_id}.json").unlink(missing_ok=True)
                dropped += 1
        freed = 0
        for p in self.blobs.iterdir():
            if "sha256:" + p.name not in keep:
                try:
                    freed += p.stat().st_size
                    p.unlink()
                except OSError:
                    pass
        if dropped or freed:
            self.log({"event": "local-cleanup", "exports_dropped": dropped,
                      "bytes_freed": freed})
