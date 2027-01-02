from __future__ import annotations

import base64
import json
import tarfile
from pathlib import Path

import pytest

from mockyard.fetch.cache import Cache
from mockyard.fetch.errors import DigestMismatchError, FetchError, OfflineMissError
from mockyard.fetch.fetcher import Fetcher
from mockyard.fetch.layout import read_archive
from mockyard.fetch.oci import RegistryClient, load_auth_file, parse_reference, select_platform
from mockyard.fetch.sources import CurlOciImageSource

from .fakeregistry import TOKEN, FakeServer, RecordingRunner, add_image, all_argv_text


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("nginx", "docker.io/library/nginx:latest"),
        ("nginx:1.27", "docker.io/library/nginx:1.27"),
        ("istio/pilot:1.25.5", "docker.io/istio/pilot:1.25.5"),
        ("index.docker.io/library/nginx:1", "docker.io/library/nginx:1"),
        ("quay.io/argoproj/argo-rollouts:v1.8.3", "quay.io/argoproj/argo-rollouts:v1.8.3"),
        ("localhost:5000/a/b:c", "localhost:5000/a/b:c"),
        ("ghcr.io/astral-sh/uv@sha256:" + "a" * 64, "ghcr.io/astral-sh/uv@sha256:" + "a" * 64),
    ],
)
def test_parse_reference(raw: str, expected: str):
    assert str(parse_reference(raw)) == expected


def test_parse_reference_rejects_bad_input():
    for bad in ("nginx@sha256:xyz", "Upper/Case:1", "nginx:bad tag"):
        with pytest.raises(FetchError):
            parse_reference(bad)


def test_token_flow_and_platform_selection(server: FakeServer, client: RegistryClient,
                                           runner: RecordingRunner):
    server.state.require_token = True
    img = add_image(server.state, "team/app", "1.0")
    for plat in ("linux/arm64", "linux/amd64"):
        pulled = client.pull(f"{server.host}/team/app:1.0", plat)
        assert pulled.manifest_digest == img.platforms[plat]
        assert pulled.digest == img.index_digest
        assert pulled.config["architecture"] == plat.split("/")[1]
    tokens = server.requests("/token")
    assert tokens and "scope=repository%3Ateam%2Fapp%3Apull" in tokens[0].path
    authed = [r for r in server.requests("/v2/team/app") if "authorization" in r.headers]
    assert authed and all(r.headers["authorization"] == f"Bearer {TOKEN}" for r in authed)
    assert TOKEN not in all_argv_text(runner)
    # Attestation manifests are never fetched.
    fetched = {r.path.rsplit("/", 1)[1] for r in server.requests("/v2/team/app/manifests/")}
    assert fetched == {"1.0", *img.platforms.values()}


def test_missing_platform_lists_available(server: FakeServer, client: RegistryClient):
    add_image(server.state, "team/app", "1.0", platforms=("linux/amd64",))
    with pytest.raises(FetchError, match=r"linux/arm64 is not in the image index.*linux/amd64"):
        client.pull(f"{server.host}/team/app:1.0", "linux/arm64")


def test_select_platform_prefers_matching_variant():
    index = {"manifests": [
        {"digest": "a", "platform": {"os": "linux", "architecture": "arm", "variant": "v6"}},
        {"digest": "b", "platform": {"os": "linux", "architecture": "arm", "variant": "v7"}},
        {"digest": "c", "platform": {"os": "linux", "architecture": "arm64", "variant": "v8"}},
        {"digest": "d", "platform": {"os": "unknown", "architecture": "unknown"}},
    ]}
    assert select_platform(index, "linux/arm/v7")["digest"] == "b"
    assert select_platform(index, "linux/arm64")["digest"] == "c"
    assert select_platform(index, "linux/arm64/v8")["digest"] == "c"


def test_blob_redirect_to_cdn_carries_no_credentials(server: FakeServer, cdn: FakeServer,
                                                     client: RegistryClient):
    server.state.require_token = True
    server.state.cdn = cdn.url
    img = add_image(server.state, "team/app", "1.0", big=200_000)
    cdn.state.blobs.update(img.blobs)
    client.pull(f"{server.host}/team/app:1.0", "linux/arm64")
    assert cdn.requests("/cdn/")
    assert all("authorization" not in r.headers for r in cdn.requests())
    assert client.fetcher.stats.redirect_hosts == {"127.0.0.1"}


def test_blob_resume_through_redirect(server: FakeServer, cdn: FakeServer,
                                      client: RegistryClient):
    server.state.cdn = cdn.url
    img = add_image(server.state, "team/app", "1.0", big=400_000, platforms=("linux/arm64",))
    cdn.state.blobs.update(img.blobs)
    manifest = json.loads(server.state.manifests[("team/app", img.platforms["linux/arm64"])][1])
    layer = manifest["layers"][0]["digest"]
    cdn.state.cut_after[f"/cdn/{layer}"] = 100_000
    client.pull(f"{server.host}/team/app:1.0", "linux/arm64")
    hits = cdn.requests(f"/cdn/{layer}")
    assert len(hits) == 2 and hits[1].headers["range"] == "bytes=100000-"
    # The retry asked the registry again for a fresh redirect.
    assert len(server.requests(f"/v2/team/app/blobs/{layer}")) == 2


def test_manifest_digest_mismatch(server: FakeServer, client: RegistryClient):
    img = add_image(server.state, "team/app", "1.0")
    server.state.tamper[f"/v2/team/app/manifests/{img.index_digest}"] = b'{"manifests": []}'
    with pytest.raises(DigestMismatchError) as e:
        client.pull(f"{server.host}/team/app@{img.index_digest}", "linux/arm64")
    assert img.index_digest in e.value.message


def test_blob_digest_mismatch(server: FakeServer, client: RegistryClient):
    img = add_image(server.state, "team/app", "1.0", platforms=("linux/arm64",))
    manifest = json.loads(server.state.manifests[("team/app", img.platforms["linux/arm64"])][1])
    layer = manifest["layers"][0]
    server.state.tamper[f"/v2/team/app/blobs/{layer['digest']}"] = b"x" * layer["size"]
    with pytest.raises(DigestMismatchError):
        client.pull(f"{server.host}/team/app:1.0", "linux/arm64")
    assert not client.cache.has(layer["digest"])


def test_auth_file_credentials_go_to_token_endpoint_only(server: FakeServer, tmp_path: Path,
                                                         fetcher: Fetcher,
                                                         runner: RecordingRunner):
    server.state.require_token = True
    server.state.basic_login = ("robot", "pa55word-very-secret")
    add_image(server.state, "private/app", "2")
    auth = tmp_path / "auth.json"
    auth.write_text(json.dumps({"auths": {server.host: {
        "auth": base64.b64encode(b"robot:pa55word-very-secret").decode()}}}))
    assert load_auth_file(auth)[server.host] == ("robot", "pa55word-very-secret")
    client = RegistryClient(fetcher, auth_file=auth, mirrors={})
    client.pull(f"{server.host}/private/app:2", "linux/amd64")
    assert server.requests("/token")[0].headers["authorization"].startswith("Basic ")
    assert "pa55word-very-secret" not in all_argv_text(runner)


def test_offline_uses_cache_and_names_misses(server: FakeServer, client: RegistryClient,
                                             cache: Cache):
    img = add_image(server.state, "team/app", "1.0")
    client.pull(f"{server.host}/team/app:1.0", "linux/arm64")
    offline = RegistryClient(Fetcher(cache, offline=True), mirrors={})
    before = len(server.requests())
    assert offline.pull(f"{server.host}/team/app:1.0", "linux/arm64").digest == img.index_digest
    assert offline.pull(f"{server.host}/team/app@{img.index_digest}", "linux/arm64")
    with pytest.raises(OfflineMissError, match="linux|blob|manifest"):
        offline.pull(f"{server.host}/team/app:1.0", "linux/amd64")
    with pytest.raises(OfflineMissError, match="team/app:2.0"):
        offline.pull(f"{server.host}/team/app:2.0", "linux/arm64")
    assert len(server.requests()) == before


def test_mirror_rewrites_endpoint_but_not_names(server: FakeServer, fetcher: Fetcher):
    add_image(server.state, "hub/library/nginx", "1")
    client = RegistryClient(fetcher, mirrors={"docker.io": f"{server.host}/hub"})
    src = CurlOciImageSource(client)
    archive = src.fetch("nginx:1", platform="linux/arm64")
    assert archive.names == ("docker.io/library/nginx:1",)
    assert server.requests("/v2/hub/library/nginx/manifests/1")


def test_archive_structure_and_names(server: FakeServer, client: RegistryClient):
    img = add_image(server.state, "team/app", "1.0")
    src = CurlOciImageSource(client)
    ref = f"{server.host}/team/app:1.0@{img.index_digest}"
    a = src.fetch(ref, platform="linux/arm64")
    name = f"{server.host}/team/app"
    assert a.ref == ref and a.platform == "linux/arm64" and a.digest == img.index_digest
    assert a.manifest_digest == img.platforms["linux/arm64"]
    assert a.names == (f"{name}:1.0", f"{name}@{img.index_digest}",
                       f"{name}@{img.platforms['linux/arm64']}")
    info = read_archive(a.path)
    assert {"oci-layout", "index.json", "manifest.json"} <= set(info["members"])
    entries = info["index"]["manifests"]
    assert {e["digest"] for e in entries} == {a.manifest_digest}
    assert [e["annotations"]["io.containerd.image.name"] for e in entries] == list(a.names)
    assert info["manifest"][0]["RepoTags"] == [f"{name}:1.0"]
    assert info["manifest"][0]["Config"] == f"blobs/sha256/{a.config_digest.split(':')[1]}"
    with tarfile.open(a.path) as tf:
        blobs = [m for m in tf.getnames() if m.startswith("blobs/sha256/")]
        assert len(blobs) == len(set(blobs)) == 3  # manifest, config, one layer
        assert all(m.mtime == 0 for m in tf.getmembers())
    # Cached: the same request returns the same file without rewriting it.
    mtime = a.path.stat().st_mtime_ns
    assert src.fetch(ref, platform="linux/arm64").path.stat().st_mtime_ns == mtime
    # By tag only: just the tag name.
    assert src.fetch(f"{server.host}/team/app:1.0", platform="linux/amd64").names == (
        f"{name}:1.0",)
