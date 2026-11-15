"""Single-platform image archives in the combined format.

One tar holds both an OCI image layout (`oci-layout`, `index.json`, `blobs/sha256/*`) and a
docker-archive `manifest.json` that points at the same blobs. The PoC found this the only
format that every consumer here loads with the manifest digest intact:

- `ctr images import` (Kind's `kind load image-archive`) reads `index.json`. Each name is an
  index entry annotated `io.containerd.image.name`; extra `name@sha256:...` entries let pods
  that reference the image by digest start without a pull.
- `podman load` reads `index.json` when it has one entry and falls back to `manifest.json`
  (RepoTags) when it has several.
- `index.json` always points at the single platform manifest, never at a partial
  multi-platform index (ctr `--all-platforms` would fail on the missing blobs).

Archives are derived artifacts: `ensure_archive` caches them under `<cache>/archives/` keyed
by (manifest digest, platform, names), so a warm run writes nothing.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import tarfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from mockyard.fetch.cache import Cache
from mockyard.fetch.errors import FetchError
from mockyard.fetch.oci import OCI_INDEX, OCI_MANIFEST

OCI_LAYOUT = b'{"imageLayoutVersion":"1.0.0"}'


def _add_bytes(tf: tarfile.TarFile, name: str, data: bytes) -> None:
    ti = tarfile.TarInfo(name)
    ti.size, ti.mtime, ti.mode = len(data), 0, 0o644
    tf.addfile(ti, io.BytesIO(data))


def _add_file(tf: tarfile.TarFile, name: str, path: Path) -> None:
    ti = tarfile.TarInfo(name)
    ti.size, ti.mtime, ti.mode = path.stat().st_size, 0, 0o644
    with path.open("rb") as f:
        tf.addfile(ti, f)


def write_archive(cache: Cache, manifest_digest: str, names: Sequence[str], out: Path) -> Path:
    """Write the combined archive for one platform manifest (all blobs must be cached)."""
    mbody = cache.read_bytes(manifest_digest)
    manifest = json.loads(mbody)
    config = manifest["config"]["digest"]
    layers = [d["digest"] for d in manifest.get("layers", [])]
    missing = [d for d in [config, *layers] if not cache.has(d)]
    if missing:
        raise FetchError(f"cannot write archive: blob {missing[0]} is not in the cache")
    entries: list[dict[str, Any]] = []
    for name in names or [None]:
        desc: dict[str, Any] = {
            "mediaType": manifest.get("mediaType", OCI_MANIFEST),
            "digest": manifest_digest,
            "size": len(mbody),
        }
        if name:
            desc["annotations"] = {
                "io.containerd.image.name": name,
                "org.opencontainers.image.ref.name": name,
            }
        entries.append(desc)
    index = {"schemaVersion": 2, "mediaType": OCI_INDEX, "manifests": entries}
    docker = [{
        "Config": f"blobs/sha256/{config[7:]}",
        "RepoTags": [n for n in names if "@" not in n],
        "Layers": [f"blobs/sha256/{d[7:]}" for d in layers],
    }]
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f".{out.name}.{os.getpid()}.tmp")
    try:
        with tarfile.open(tmp, "w", format=tarfile.PAX_FORMAT) as tf:
            _add_bytes(tf, "oci-layout", OCI_LAYOUT)
            written: set[str] = set()
            for d in [manifest_digest, config, *layers]:
                if d not in written:
                    _add_file(tf, f"blobs/sha256/{d[7:]}", cache.path(d))
                    written.add(d)
            _add_bytes(tf, "index.json", json.dumps(index, indent=1).encode())
            _add_bytes(tf, "manifest.json", json.dumps(docker, indent=1).encode())
        os.replace(tmp, out)
    finally:
        tmp.unlink(missing_ok=True)
    return out


def archive_key(manifest_digest: str, platform: str, names: Sequence[str]) -> str:
    raw = json.dumps([manifest_digest, platform, list(names)]).encode()
    return hashlib.sha256(raw).hexdigest()[:24]


def ensure_archive(
    cache: Cache, manifest_digest: str, platform: str, names: Sequence[str]
) -> Path:
    """The cached archive for this (image, platform, names), written on first use."""
    path = cache.archives_dir / f"{archive_key(manifest_digest, platform, names)}.tar"
    if not path.is_file():
        write_archive(cache, manifest_digest, names, path)
    return path


def read_archive(path: Path) -> dict[str, Any]:
    """Inspect an archive: its index.json, manifest.json and member names (tests, doctor)."""
    with tarfile.open(path, "r:") as tf:
        members = tf.getnames()
        def load(name: str) -> Any:
            f = tf.extractfile(name)
            return json.loads(f.read()) if f else None
        return {"members": members, "index": load("index.json"),
                "manifest": load("manifest.json")}
