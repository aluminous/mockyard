from __future__ import annotations

import gzip
import hashlib
import io
import tarfile
from pathlib import Path

import pytest

from mockyard.fetch.cache import Cache
from mockyard.fetch.derive import (
    ConfigChanges,
    Layer,
    derive,
    dir_entry,
    file_entry,
    source_entry,
    symlink_entry,
)
from mockyard.fetch.errors import FetchError
from mockyard.fetch.fetcher import Fetcher
from mockyard.fetch.oci import PulledImage, RegistryClient

from .fakeregistry import FakeServer, add_image


def _base(server: FakeServer, cache: Cache, **kw) -> PulledImage:
    add_image(server.state, "base/img", "1", platforms=("linux/arm64",), **kw)
    client = RegistryClient(Fetcher(cache, offline=False, backoff=0.01), mirrors={})
    return client.pull(f"{server.host}/base/img:1", "linux/arm64")


def _layers(tmp_path: Path) -> list[Layer]:
    src = tmp_path / "tool"
    src.write_bytes(b"#!/bin/sh\necho tool\n")
    return [
        Layer((source_entry("usr/local/bin/tool", src, 0o755),
               symlink_entry("usr/local/bin/t", "tool")), "tools"),
        Layer((file_entry("opt/app/b.py", b"print('b')\n"),
               file_entry("opt/app/a.py", b"print('a')\n"),
               dir_entry("opt/app/data", 0o750, uid=1000)), "app"),
    ]


CHANGES = ConfigChanges(env={"PYTHONPATH": "/opt/app", "LANG": "C.UTF-8"},
                        entrypoint=["python3", "/opt/app/a.py"], workdir="/opt/app",
                        labels={"x": "y"})


def _members(cache: Cache, digest: str) -> list[tarfile.TarInfo]:
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(cache.read_bytes(digest)))) as tf:
        return tf.getmembers()


def test_derive_is_reproducible_across_caches(server: FakeServer, tmp_path: Path):
    a = derive(Cache(tmp_path / "c1"), _base(server, Cache(tmp_path / "c1")), _layers(tmp_path),
               CHANGES, base_name="base/img:1")
    b = derive(Cache(tmp_path / "c2"), _base(server, Cache(tmp_path / "c2")), _layers(tmp_path),
               CHANGES, base_name="base/img:1")
    assert a.manifest_digest == b.manifest_digest
    assert [x.digest for x in a.layers] == [x.digest for x in b.layers]
    changed = derive(Cache(tmp_path / "c1"), _base(server, Cache(tmp_path / "c1")),
                     _layers(tmp_path), ConfigChanges(env={"LANG": "other"}))
    assert changed.manifest_digest != a.manifest_digest


def test_derive_updates_config_and_manifest(server: FakeServer, cache: Cache, tmp_path: Path):
    base = _base(server, cache)
    d = derive(cache, base, _layers(tmp_path), CHANGES, base_name="base/img:1")
    cfg = d.config
    assert cfg["rootfs"]["diff_ids"][:1] == base.config["rootfs"]["diff_ids"]
    for blob, diff_id in zip(d.layers, cfg["rootfs"]["diff_ids"][1:], strict=True):
        raw = gzip.decompress(cache.read_bytes(blob.digest))
        assert "sha256:" + hashlib.sha256(raw).hexdigest() == diff_id
    assert [h["created_by"] for h in cfg["history"][-2:]] == ["tools", "app"]
    c = cfg["config"]
    assert c["Env"] == ["PATH=/usr/bin:/bin", "LANG=C.UTF-8", "PYTHONPATH=/opt/app"]
    assert c["Entrypoint"] == ["python3", "/opt/app/a.py"] and c["Cmd"] is None
    assert c["WorkingDir"] == "/opt/app" and c["Labels"] == {"x": "y"}
    m = cache.read_json(d.manifest_digest)
    assert m["config"]["digest"] == d.config_digest
    assert len(m["layers"]) == 3
    assert m["layers"][-1]["mediaType"] == "application/vnd.oci.image.layer.v1.tar+gzip"
    assert m["annotations"]["org.opencontainers.image.base.digest"] == base.manifest_digest


def test_layer_tar_is_normalised(server: FakeServer, cache: Cache, tmp_path: Path):
    d = derive(cache, _base(server, cache), _layers(tmp_path))
    members = _members(cache, d.layers[1].digest)
    names = [m.name for m in members]
    assert names == sorted(names) == ["opt", "opt/app", "opt/app/a.py", "opt/app/b.py",
                                      "opt/app/data"]
    assert all(m.mtime == 0 and m.uname == "" and m.gname == "" for m in members)
    data = next(m for m in members if m.name == "opt/app/data")
    assert data.isdir() and data.mode == 0o750 and data.uid == 1000
    tools = {m.name: m for m in _members(cache, d.layers[0].digest)}
    assert tools["usr/local/bin/tool"].mode == 0o755
    assert tools["usr/local/bin/t"].issym() and tools["usr/local/bin/t"].linkname == "tool"
    assert gzip.decompress(cache.read_bytes(d.layers[0].digest))  # valid gzip
    assert cache.read_bytes(d.layers[0].digest)[4:8] == b"\0\0\0\0"  # gzip mtime 0


def test_parent_dirs_keep_base_metadata(server: FakeServer, cache: Cache, tmp_path: Path):
    base = _base(server, cache, dirs={"usr": (0o755, 0, 0), "usr/local": (0o2775, 0, 50),
                                      "usr/local/bin": (0o2775, 0, 50)})
    d = derive(cache, base, _layers(tmp_path)[:1])
    meta = {m.name: m for m in _members(cache, d.layers[0].digest)}
    assert (meta["usr/local"].mode, meta["usr/local"].gid) == (0o2775, 50)
    assert (meta["usr/local/bin"].mode, meta["usr/local/bin"].gid) == (0o2775, 50)


def test_writing_through_a_base_symlink_is_refused(server: FakeServer, cache: Cache):
    base = _base(server, cache, symlinks={"lib": "usr/lib"})
    with pytest.raises(FetchError, match="/lib is a symlink"):
        derive(cache, base, [Layer((file_entry("lib/x.so", b"x"),), "bad")])


def test_conflicting_entries_are_refused(server: FakeServer, cache: Cache):
    base = _base(server, cache)
    with pytest.raises(FetchError, match="two different entries"):
        derive(cache, base, [Layer((file_entry("a", b"1"), file_entry("a", b"2")), "x")])
    with pytest.raises(FetchError, match="invalid path"):
        derive(cache, base, [Layer((file_entry("../etc/passwd", b"1"),), "x")])


@pytest.mark.parametrize("damage", ['{"digest": "sha256:', '{"size": 1}', ""])
def test_an_unreadable_layer_memo_is_a_miss(cache: Cache, damage: str):
    import json

    from mockyard.fetch.derive import build_layer

    entries = [file_entry("opt/x.txt", b"x\n")]
    first = build_layer(cache, entries, media_type="application/vnd.oci.image.layer.v1.tar+gzip")
    folder = cache.derived_dir / "layers"
    [memo] = list(folder.glob("*.json"))
    memo.write_text(damage)  # e.g. a write cut short before the memo became atomic
    again = build_layer(cache, entries, media_type="application/vnd.oci.image.layer.v1.tar+gzip")
    assert again == first
    assert json.loads(memo.read_text())["digest"] == first.digest
    assert sorted(p.name for p in folder.iterdir()) == [memo.name]  # no temp file left
