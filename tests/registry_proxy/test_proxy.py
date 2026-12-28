"""The registry proxy against a temporary fetch cache and a fake runtime API on a Unix socket."""

from __future__ import annotations

import hashlib
import http.client
import http.server
import io
import json
import os
import socketserver
import tarfile
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from mockyard.registry_proxy.local import (
    OCI_LAYER_TAR,
    LocalImageError,
    LocalStore,
    RuntimeAPI,
    oci_manifest,
)
from mockyard.registry_proxy.server import Handler, Proxy, split_name

NODE = "my-t-main-control-plane"


def sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


# -- a fetch cache with one multi-platform image ------------------------------------------------
@pytest.fixture
def cache(tmp_path: Path) -> dict[str, Any]:
    blobs = tmp_path / "cache"
    blobs.mkdir()

    def put(data: bytes) -> str:
        d = sha(data)
        (blobs / d[7:]).write_bytes(data)
        return d

    layer = put(b"layer-bytes" * 100)
    config = put(json.dumps({"architecture": "arm64"}).encode())
    manifest = put(json.dumps({
        "schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {"digest": config, "size": 1}, "layers": [{"digest": layer, "size": 1100}],
    }).encode())
    index = put(json.dumps({
        "schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json",
        "manifests": [{"digest": manifest, "platform": {"architecture": "arm64",
                                                         "os": "linux"}}],
    }).encode())
    stray = put(b"not part of any declared image")
    return {"dir": blobs, "index": index, "manifest": manifest, "config": config,
            "layer": layer, "stray": stray}


# -- a fake Podman API ----------------------------------------------------------------------------
def docker_archive(files: dict[str, bytes]) -> tuple[bytes, str, list[str]]:
    """A docker-archive (as `podman save` writes it) of one image with these layer files."""
    layers = []
    for name, data in files.items():
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
        layers.append(buf.getvalue())
    diff_ids = [sha(layer) for layer in layers]
    config = json.dumps({"architecture": "arm64", "os": "linux",
                         "rootfs": {"type": "layers", "diff_ids": diff_ids}}).encode()
    image_id = sha(config)[7:]
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tf:
        def add(name: str, data: bytes) -> None:
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
        for d, data in zip(diff_ids, layers, strict=True):
            add(f"{d[7:]}.tar", data)
        add(f"{image_id}.json", config)
        add("manifest.json", json.dumps([{"Config": f"{image_id}.json", "RepoTags": [],
                                          "Layers": [f"{d[7:]}.tar" for d in diff_ids]}]).encode())
    return out.getvalue(), image_id, diff_ids


class FakeRuntime:
    def __init__(self) -> None:
        self.images: dict[str, tuple[bytes, str]] = {}  # name -> (archive, id)
        self.calls: list[str] = []

    def build(self, name: str, content: bytes) -> str:
        archive, image_id, _ = docker_archive({"app/version": content})
        self.images[name] = (archive, image_id)
        return image_id


@pytest.fixture
def runtime() -> Iterator[tuple[FakeRuntime, str]]:
    fake = FakeRuntime()

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a: Any) -> None:
            pass

        def do_GET(self) -> None:  # noqa: N802
            fake.calls.append(self.path)
            parts = self.path.split("?")[0].split("/")
            from urllib.parse import unquote

            name = unquote(parts[-2])
            by_id = {i: a for a, i in fake.images.values()}
            if parts[-1] == "json" and name in fake.images:
                body = json.dumps({"Id": fake.images[name][1]}).encode()
            elif parts[-1] == "get" and name in by_id:
                body = by_id[name]
            else:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class S(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True

        def get_request(self) -> Any:
            req, _ = super().get_request()
            return req, ("127.0.0.1", 0)

    # AF_UNIX paths are short: use a short temp dir
    d = tempfile.mkdtemp(prefix="myrt", dir="/tmp")
    path = os.path.join(d, "s")
    srv = S(path, H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield fake, path
    finally:
        srv.shutdown()
        srv.server_close()
        os.unlink(path)
        os.rmdir(d)


# -- the proxy over HTTP ---------------------------------------------------------------------
@pytest.fixture
def proxy(tmp_path: Path, cache: dict[str, Any], runtime: tuple[FakeRuntime, str]
          ) -> Iterator[dict[str, Any]]:
    _, sock = runtime
    cfg = {
        "schema": 1, "port": 0, "cache": str(cache["dir"]), "store": str(tmp_path / "store"),
        "log": str(tmp_path / "requests.jsonl"),
        "runtime": {"api": "podman", "socket": sock},
        "cached": {"docker.io/library/python:3.12-alpine": cache["index"]},
        "declared": ["docker.io/library/redis:7"],
        "local": {
            "localhost/app:dev": {"source": "localhost/app:dev", "nodes": [NODE]},
            "registry.corp.example/team/app:1.2.3": {"source": "localhost/app:dev",
                                                     "nodes": None},
        },
        "nodes": {"127.0.0.1": NODE},
        "keep": 2,
    }
    path = tmp_path / "config.json"
    path.write_text(json.dumps(cfg))
    p = Proxy(path)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), type("B", (Handler,), {"proxy": p}))
    srv.daemon_threads = True
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield {"port": srv.server_address[1], "proxy": p, "log": tmp_path / "requests.jsonl",
               "config": path, "cfg": cfg, "store": tmp_path / "store"}
    finally:
        srv.shutdown()
        srv.server_close()


def request(port: int, method: str, path: str, headers: dict[str, str] | None = None
            ) -> tuple[int, dict[str, str], bytes]:
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request(method, path, headers=headers or {})
    r = c.getresponse()
    body = r.read()
    c.close()
    return r.status, {k.lower(): v for k, v in r.getheaders()}, body


def records(log: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def test_split_name() -> None:
    assert split_name("library/python", "docker.io") == ("docker.io", "library/python")
    assert split_name("registry.corp.example/team/app", None) == ("registry.corp.example",
                                                                   "team/app")
    assert split_name("library/python", None) == ("docker.io", "library/python")


def test_api_root(proxy: dict[str, Any]) -> None:
    status, headers, _ = request(proxy["port"], "GET", "/v2/")
    assert status == 200 and headers["docker-distribution-api-version"] == "registry/2.0"


def test_cached_image_by_tag_digest_head_and_blobs(proxy: dict[str, Any],
                                                   cache: dict[str, Any]) -> None:
    port = proxy["port"]
    status, h, body = request(port, "GET", "/v2/library/python/manifests/3.12-alpine?ns=docker.io")
    assert status == 200 and h["docker-content-digest"] == cache["index"]
    assert h["content-type"] == "application/vnd.oci.image.index.v1+json"
    assert sha(body) == cache["index"]
    status, h, body = request(port, "HEAD",
                              f"/v2/library/python/manifests/{cache['manifest']}?ns=docker.io")
    assert status == 200 and body == b"" and h["docker-content-digest"] == cache["manifest"]
    assert int(h["content-length"]) > 0
    status, _, body = request(port, "GET", f"/v2/library/python/blobs/{cache['layer']}")
    assert status == 200 and sha(body) == cache["layer"]
    status, h, body = request(port, "GET", f"/v2/library/python/blobs/{cache['layer']}",
                              {"Range": "bytes=10-19"})
    assert status == 206 and len(body) == 10 and h["content-range"].startswith("bytes 10-19/")
    # a blob of the cache that no declared image names is not served
    status, _, _ = request(port, "GET", f"/v2/library/python/blobs/{cache['stray']}")
    assert status == 404
    # nor a declared digest under another repository
    status, _, _ = request(port, "GET", f"/v2/library/other/blobs/{cache['layer']}")
    assert status == 404


def test_undeclared_is_404_and_recorded_with_node(proxy: dict[str, Any]) -> None:
    port = proxy["port"]
    status, _, body = request(port, "GET", "/v2/library/nginx/manifests/1.27?ns=docker.io")
    assert status == 404 and body == b""
    rec = records(proxy["log"])[-1]
    assert rec["undeclared"] is True and rec["image"] == "docker.io/library/nginx:1.27"
    assert rec["registry"] == "docker.io" and rec["repository"] == "library/nginx"
    assert rec["reference"] == "1.27" and rec["node"] == NODE and rec["status"] == 404
    # an undeclared tag of a declared repository, and a declared-but-not-cached image
    request(port, "HEAD", "/v2/library/python/manifests/3.13?ns=docker.io")
    assert records(proxy["log"])[-1]["undeclared"] is True
    status, _, _ = request(port, "GET", "/v2/library/redis/manifests/7?ns=docker.io")
    rec = records(proxy["log"])[-1]
    assert status == 404 and "undeclared" not in rec and rec["reason"].startswith("declared")


def test_cached_image_limited_to_some_nodes(proxy: dict[str, Any],
                                           cache: dict[str, Any]) -> None:
    """An image only some clusters run is refused (and recorded as undeclared) for the other
    nodes, by tag and by digest; its blobs need a manifest first."""
    port = proxy["port"]
    cfg = proxy["cfg"]

    def limit(nodes: list[str]) -> None:
        cfg["cached_nodes"] = {"docker.io/library/python:3.12-alpine": nodes}
        proxy["config"].write_text(json.dumps(cfg))
        stamp = time.time() + len(nodes) + 5
        os.utime(proxy["config"], (stamp, stamp))

    limit(["my-t-hub-control-plane"])
    for ref in ("3.12-alpine", cache["index"], cache["manifest"]):
        status, _, _ = request(port, "HEAD", f"/v2/library/python/manifests/{ref}?ns=docker.io")
        rec = records(proxy["log"])[-1]
        assert status == 404 and rec["undeclared"] is True
        assert rec["reason"] == "declared for my-t-hub-control-plane only"
    limit(["my-t-hub-control-plane", NODE])
    status, h, _ = request(port, "HEAD", "/v2/library/python/manifests/3.12-alpine?ns=docker.io")
    assert status == 200 and h["docker-content-digest"] == cache["index"]


def test_canary_is_recorded_not_undeclared(proxy: dict[str, Any]) -> None:
    status, _, _ = request(proxy["port"], "HEAD",
                           "/v2/library/mockyard-canary/manifests/ctok?ns=docker.io")
    rec = records(proxy["log"])[-1]
    assert status == 404 and rec["event"] == "canary" and rec["reference"] == "ctok"


def test_local_image_converted_served_and_memoised(proxy: dict[str, Any],
                                                   runtime: tuple[FakeRuntime, str]) -> None:
    fake, _ = runtime
    image_id = fake.build("localhost/app:dev", b"v1\n")
    port = proxy["port"]
    status, h, body = request(port, "GET", "/v2/app/manifests/dev?ns=localhost")
    assert status == 200 and h["content-type"] == "application/vnd.oci.image.manifest.v1+json"
    doc = json.loads(body)
    assert doc["config"]["digest"] == "sha256:" + image_id
    assert [la["mediaType"] for la in doc["layers"]] == [OCI_LAYER_TAR]
    digest = h["docker-content-digest"]
    assert sha(body) == digest
    # blobs by digest, under the local name and under a production name mapped to it
    status, _, blob = request(port, "GET", f"/v2/app/blobs/{doc['layers'][0]['digest']}"
                              "?ns=localhost")
    assert status == 200 and sha(blob) == doc["layers"][0]["digest"]
    status, h2, _ = request(port, "GET", "/v2/team/app/manifests/1.2.3?ns=registry.corp.example")
    assert status == 200 and h2["docker-content-digest"] == digest
    status, _, _ = request(port, "GET", f"/v2/team/app/manifests/{digest}"
                           "?ns=registry.corp.example")
    assert status == 200
    exports = [r for r in records(proxy["log"]) if r.get("event") == "local-export"]
    assert len(exports) == 1  # unchanged image ID: the second request only inspected
    gets = [c for c in fake.calls if c.split("?")[0].endswith("/get")]
    assert len(gets) == 1
    served = [r for r in records(proxy["log"]) if r.get("source") == "local" and "exported" in r]
    assert served[-1]["exported"] is False and served[0]["exported"] is True


def test_local_image_rebuild_gives_new_digest_and_store_is_bounded(
        proxy: dict[str, Any], runtime: tuple[FakeRuntime, str]) -> None:
    fake, _ = runtime
    port = proxy["port"]
    digests = []
    for i in range(4):
        fake.build("localhost/app:dev", f"v{i}\n".encode())
        _, h, _ = request(port, "HEAD", "/v2/app/manifests/dev?ns=localhost")
        digests.append(h["docker-content-digest"])
        time.sleep(0.01)
    assert len(set(digests)) == 4
    store = LocalStore(proxy["store"], None)
    kept = store.exports()
    assert len(kept) == 2  # keep: 2 in this config
    assert {e.manifest for e in kept} == set(digests[-2:])
    on_disk = {"sha256:" + p.name for p in (proxy["store"] / "blobs" / "sha256").iterdir()}
    assert on_disk == {b for e in kept for b in e.blobs}
    # a dropped build's manifest is no longer served
    status, _, _ = request(port, "GET", f"/v2/app/manifests/{digests[0]}?ns=localhost")
    assert status == 404
    assert any(r.get("event") == "local-cleanup" for r in records(proxy["log"]))


def test_local_image_missing_and_node_restriction(proxy: dict[str, Any]) -> None:
    port = proxy["port"]
    status, _, _ = request(port, "HEAD", "/v2/app/manifests/dev?ns=localhost")
    rec = records(proxy["log"])[-1]
    assert status == 404 and rec["local_missing"] is True and rec["local"] == "localhost/app:dev"
    cfg = proxy["cfg"]
    cfg["local"]["localhost/app:dev"]["nodes"] = ["another-node"]
    proxy["config"].write_text(json.dumps(cfg))
    os.utime(proxy["config"], (time.time() + 5, time.time() + 5))
    request(port, "HEAD", "/v2/app/manifests/dev?ns=localhost")
    rec = records(proxy["log"])[-1]
    assert rec["undeclared"] is True and "another-node" in rec["reason"]


def test_runtime_api_paths(runtime: tuple[FakeRuntime, str]) -> None:
    fake, sock = runtime
    image_id = fake.build("localhost/x:1", b"x")
    api = RuntimeAPI(sock, "podman")
    assert api.image_id("localhost/x:1") == image_id
    assert api.image_id("localhost/nope:1") is None
    assert fake.calls[0] == "/v4.0.0/libpod/images/localhost%2Fx%3A1/json"


def test_docker_export_names_the_image_with_its_algorithm(
        runtime: tuple[FakeRuntime, str]) -> None:
    """Docker answers 500 "invalid repository name" to a bare 64-digit ID."""
    fake, sock = runtime
    image_id = fake.build("localhost/x:1", b"x")
    with pytest.raises(LocalImageError), RuntimeAPI(sock, "docker").export(image_id):
        pass  # the fake only knows bare IDs: the path is what matters
    assert fake.calls == [f"/v1.41/images/sha256:{image_id}/get"]


def test_oci_manifest_is_deterministic() -> None:
    a = oci_manifest(("sha256:" + "a" * 64, 10), [("sha256:" + "b" * 64, 20)])
    assert a == oci_manifest(("sha256:" + "a" * 64, 10), [("sha256:" + "b" * 64, 20)])
    assert b" " not in a


def test_config_change_keeps_the_local_store(proxy: dict[str, Any]) -> None:
    p: Proxy = proxy["proxy"]
    store = p.store
    assert store is not None
    in_progress = store.tmp / "export-in-progress"
    in_progress.write_bytes(b"partial")
    path: Path = proxy["config"]

    def rewrite(cfg: dict[str, Any]) -> None:
        path.write_text(json.dumps(cfg))
        st = path.stat()
        os.utime(path, (st.st_atime, st.st_mtime + 1))  # a new mtime, whatever the clock
        p.config()

    rewrite({**proxy["cfg"], "declared": ["docker.io/library/redis:8"], "keep": 4})
    assert p.store is store and store.keep == 4
    assert in_progress.exists()  # an export in progress survives a config change
    rewrite({**proxy["cfg"], "runtime": None})
    assert p.store is not store and p.store.api is None
