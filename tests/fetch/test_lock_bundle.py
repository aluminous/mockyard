from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path

import pytest

from mockyard.fetch.bundle import MANIFEST_NAME, export_bundle, import_bundle
from mockyard.fetch.cache import Cache, sha256_bytes
from mockyard.fetch.errors import FetchError
from mockyard.fetch.fetcher import Fetcher
from mockyard.fetch.lock import (
    Lock,
    LockedFile,
    LockedImage,
    dump_lock,
    fetch_lock,
    load_lock,
    packaged_lock,
    save_lock,
    update_lock,
    verify_lock,
)
from mockyard.fetch.oci import RegistryClient

from .fakeregistry import FakeServer, add_image

PLATS = ["linux/arm64", "linux/amd64"]


@pytest.fixture
def env_lock(server: FakeServer) -> Lock:
    add_image(server.state, "team/app", "1.0")
    add_image(server.state, "team/db", "2", platforms=("linux/arm64",))
    server.state.files["tool-arm64"] = b"arm64 tool binary"
    server.state.files["plugin.hpi"] = b"plugin bytes"
    return Lock(
        images=[LockedImage(ref=f"{server.host}/team/app:1.0"),
                LockedImage(ref=f"{server.host}/team/db:2")],
        files=[LockedFile(name="tool", url=f"{server.url}/files/tool-arm64", purpose="tool",
                          platform="linux/arm64"),
               LockedFile(name="plugin", url=f"{server.url}/files/plugin.hpi",
                          sha256=sha256_bytes(b"plugin bytes"), purpose="jenkins-plugin")],
    )


def test_lock_round_trip(tmp_path: Path, env_lock: Lock):
    path = tmp_path / "mockyard.lock.yaml"
    save_lock(env_lock, path)
    again = load_lock(path)
    assert again == Lock.model_validate(again.model_dump())
    assert dump_lock(again) == dump_lock(env_lock)
    assert again.files_for("jenkins-plugin")[0].sha256 == sha256_bytes(b"plugin bytes")[7:]


def test_lock_validation_errors(tmp_path: Path):
    bad = tmp_path / "bad.yaml"
    bad.write_text("version: 1\nfiles:\n  - {name: x, url: ftp://h/x, purpose: nonsense}\n")
    with pytest.raises(FetchError) as e:
        load_lock(bad)
    assert "purpose" in e.value.message and "url" in e.value.message
    bad.write_text("version: 1\nimages:\n  - {ref: 'nginx:1@sha256:" + "a" * 64 + "'}\n")
    with pytest.raises(FetchError, match="digest"):
        load_lock(bad)


def test_packaged_lock_is_fully_pinned():
    lock = packaged_lock()
    assert lock.images and all(i.digest and set(PLATS) <= set(i.platforms) for i in lock.images)
    from mockyard.fetch.jenkins_plugins import CATALOG_NAME, load_declared, lock_current

    plugins = {f.name for f in lock.files_for("jenkins-plugin")}
    assert set(load_declared().plugins) <= plugins and len(plugins) > len(load_declared().plugins)
    assert all(f.size for f in lock.files_for("jenkins-plugin"))
    # The resolution input is recorded in the `jenkins:` section, not as a file to fetch (the
    # upstream catalog changes every few hours: its old sha256 can never be downloaded).
    assert not any(f.name == CATALOG_NAME for f in lock.files)
    assert lock.jenkins is not None and lock.jenkins.catalog
    assert lock_current(lock, load_declared(), {}) is None  # in step with jenkins-plugins.yaml
    assert set(lock.jenkins.requires) == plugins
    assert all(f.sha256 for f in lock.files)


def test_update_fetch_verify(env_lock: Lock, client: RegistryClient, server: FakeServer):
    new, report = update_lock(env_lock, client, platforms=PLATS)
    app = new.image(f"{server.host}/team/app:1.0")
    assert app and app.digest and set(app.platforms) == set(PLATS)
    assert new.files[0].sha256 == sha256_bytes(b"arm64 tool binary")[7:]
    assert any("team/db:2: no linux/amd64" in p for p in report.problems)
    # Up to date: a second update changes nothing.
    again, r2 = update_lock(new, client, platforms=["linux/arm64"])
    assert again == new and r2.changed == []

    fresh = RegistryClient(Fetcher(Cache(client.cache.root.parent / "c2"), offline=False),
                           mirrors={})
    rep = fetch_lock(new, fresh, platforms=["linux/arm64"])
    assert rep.problems == [] and rep.bytes_downloaded > 0
    v = verify_lock(new, fresh.cache, platforms=["linux/arm64"])
    assert v.problems == [] and v.ok
    # Corrupt one blob: verify reports it.
    victim = fresh.cache.path(app.platforms["linux/arm64"])
    victim.write_bytes(b"{}")
    v = verify_lock(new, fresh.cache, platforms=["linux/arm64"])
    assert any("corrupt" in p for p in v.problems)
    missing = verify_lock(new, fresh.cache, platforms=["linux/amd64"], deep=False)
    assert any("not in the cache" in p for p in missing.problems)


def _pinned(env_lock: Lock, client: RegistryClient) -> Lock:
    lock, _ = update_lock(env_lock, client, platforms=["linux/arm64"])
    fetch_lock(lock, client, platforms=["linux/arm64"])
    return lock


def test_bundle_export_import_then_offline(env_lock: Lock, client: RegistryClient,
                                           server: FakeServer, tmp_path: Path):
    lock = _pinned(env_lock, client)
    out = tmp_path / "bundle.tar"
    rep = export_bundle(lock, client.cache, out, platforms=["linux/arm64"])
    assert rep.blobs > 0 and out.is_file()
    other = Cache(tmp_path / "airgapped")
    imp = import_bundle(out, other)
    assert imp.imported == rep.blobs and imp.lock_text.startswith("version: 1")
    assert verify_lock(lock, other, platforms=["linux/arm64"]).problems == []
    offline = RegistryClient(Fetcher(other, offline=True), mirrors={})
    before = len(server.requests())
    assert fetch_lock(lock, offline, platforms=["linux/arm64"]).problems == []
    # The tag resolves offline too (refs index travelled with the bundle).
    offline.pull(f"{server.host}/team/app:1.0", "linux/arm64")
    tool = Fetcher(other, offline=True).download(f"{server.url}/files/tool-arm64")
    assert tool.read_bytes() == b"arm64 tool binary"
    assert len(server.requests()) == before
    # Importing again is a no-op; verify-only writes nothing.
    assert import_bundle(out, other).already_present == rep.blobs
    third = Cache(tmp_path / "third")
    assert import_bundle(out, third, verify_only=True).blobs == rep.blobs
    assert third.all_digests() == []


def test_bundle_export_needs_a_complete_cache(env_lock: Lock, client: RegistryClient,
                                              tmp_path: Path):
    lock, _ = update_lock(env_lock, client, platforms=["linux/arm64"])
    with pytest.raises(FetchError, match="missing"):
        export_bundle(lock, Cache(tmp_path / "empty"), tmp_path / "b.tar",
                      platforms=["linux/arm64"])


def _rewrite(src: Path, dst: Path, mutate) -> None:  # type: ignore[no-untyped-def]
    with tarfile.open(src) as tin, tarfile.open(dst, "w") as tout:
        members = [(m, tin.extractfile(m).read() if m.isfile() else b"")  # type: ignore[union-attr]
                   for m in tin.getmembers()]
        for m, data in mutate(members):
            tout.addfile(m, io.BytesIO(data) if m.isfile() else None)


def test_bundle_tamper_is_rejected(env_lock: Lock, client: RegistryClient, tmp_path: Path):
    lock = _pinned(env_lock, client)
    good = tmp_path / "good.tar"
    export_bundle(lock, client.cache, good, platforms=["linux/arm64"])
    bad = tmp_path / "bad.tar"

    def flip(members):  # type: ignore[no-untyped-def]
        out = []
        for m, data in members:
            if m.name.startswith("blobs/") and len(data) > 10:
                data = data[:5] + bytes([data[5] ^ 1]) + data[6:]
            out.append((m, data))
        return out

    _rewrite(good, bad, flip)
    target = Cache(tmp_path / "t")
    with pytest.raises(FetchError, match="tampered|has sha256"):
        import_bundle(bad, target)
    assert all(target.verify(d) for d in target.all_digests())


@pytest.mark.parametrize("evil", ["../escape", "/etc/passwd", "blobs/sha256/../../x", "link"])
def test_bundle_rejects_traversal_and_links(evil: str, env_lock: Lock, client: RegistryClient,
                                            tmp_path: Path):
    lock = _pinned(env_lock, client)
    good = tmp_path / "good.tar"
    export_bundle(lock, client.cache, good, platforms=["linux/arm64"])
    bad = tmp_path / "evil.tar"

    def add_evil(members):  # type: ignore[no-untyped-def]
        if evil == "link":
            ti = tarfile.TarInfo("blobs/sha256/" + "e" * 64)
            ti.type, ti.linkname = tarfile.SYMTYPE, "/etc/passwd"
            return [*members, (ti, b"")]
        ti = tarfile.TarInfo(evil)
        ti.size = 4
        return [*members, (ti, b"evil")]

    _rewrite(good, bad, add_evil)
    with pytest.raises(FetchError, match="unsafe member path|is a link|unexpected member"):
        import_bundle(bad, Cache(tmp_path / "t"))
    assert not (tmp_path / "escape").exists()


def test_bundle_manifest_must_come_first(tmp_path: Path):
    bad = tmp_path / "b.tar"
    with tarfile.open(bad, "w") as tf:
        data = b"version: 1\n"
        ti = tarfile.TarInfo("lock.yaml")
        ti.size = len(data)
        tf.addfile(ti, io.BytesIO(data))
        man = json.dumps({"format": "mockyard-bundle", "version": 1, "blobs": []}).encode()
        ti = tarfile.TarInfo(MANIFEST_NAME)
        ti.size = len(man)
        tf.addfile(ti, io.BytesIO(man))
    with pytest.raises(FetchError, match="first member"):
        import_bundle(bad, Cache(tmp_path / "t"))
