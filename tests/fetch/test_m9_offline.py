"""M9: the offline guard, host-platform files and bundle contents used by `bundle verify`."""

from __future__ import annotations

from pathlib import Path

import pytest

from mockyard.fetch.bundle import export_bundle, import_bundle
from mockyard.fetch.cache import Cache, sha256_bytes
from mockyard.fetch.curl import NetworkAttemptError, NoNetworkCurl
from mockyard.fetch.errors import OfflineMissError
from mockyard.fetch.fetcher import Fetcher
from mockyard.fetch.lock import Lock, LockedFile, file_wanted, lock_blobs


def test_offline_fetcher_uses_a_curl_that_refuses_everything(tmp_path: Path) -> None:
    f = Fetcher(Cache(tmp_path / "c"), offline=True)
    assert isinstance(f.curl, NoNetworkCurl)
    with pytest.raises(OfflineMissError, match="offline: thing"):
        f.download("https://example.test/x", sha256="ab" * 32, what="thing")
    with pytest.raises(NetworkAttemptError, match="refusing a network request to "
                       "https://example.test/y"):
        f.curl.get("https://example.test/y", tmp_path / "o")
    assert f.curl.attempts == ["https://example.test/y"]
    assert "curl" in f.curl.version()  # local, still allowed (doctor)


def _files() -> tuple[Lock, dict[str, bytes]]:
    data = {"kind-darwin": b"kind mac", "kind-linux": b"kind linux", "tool": b"tool arm64"}
    lock = Lock(files=[
        LockedFile(name="kind", url="https://x.test/kind-darwin-arm64", purpose="kind-binary",
                   host_platform="darwin-arm64", sha256=sha256_bytes(data["kind-darwin"])),
        LockedFile(name="kind", url="https://x.test/kind-linux-amd64", purpose="kind-binary",
                   host_platform="linux-amd64", sha256=sha256_bytes(data["kind-linux"])),
        LockedFile(name="kubectl", url="https://x.test/kubectl", purpose="tool",
                   platform="linux/arm64", sha256=sha256_bytes(data["tool"])),
    ])
    return lock, data


def test_host_platform_files_are_selected_by_host(tmp_path: Path) -> None:
    lock, data = _files()
    assert {f.key() for f in lock.files} == {("kind", "darwin-arm64"), ("kind", "linux-amd64"),
                                             ("kubectl", "linux/arm64")}
    mac, linux, tool = lock.files
    assert file_wanted(mac, ["linux/arm64"], ["darwin-arm64"])
    assert not file_wanted(linux, ["linux/arm64"], ["darwin-arm64"])
    assert file_wanted(linux, ["linux/arm64"], None) and not file_wanted(tool, ["linux/amd64"])
    cache = Cache(tmp_path / "c")
    for b in data.values():
        cache.put_bytes(b)
    blobs, missing = lock_blobs(lock, cache, platforms=["linux/arm64"], hosts=["darwin-arm64"])
    assert len(blobs) == 2 and missing == []
    out = tmp_path / "b.tar"
    rep = export_bundle(lock, cache, out, platforms=["linux/arm64"], hosts=["darwin-arm64"])
    assert rep.blobs == 2 and rep.host_platforms == ["darwin-arm64"]
    back = import_bundle(out, Cache(tmp_path / "fresh"), verify_only=True)
    assert back.host_platforms == ["darwin-arm64"] and back.platforms == ["linux/arm64"]
    assert back.digests == set(blobs)
    assert "kind-binary" in back.lock_text and back.small_json == {}
