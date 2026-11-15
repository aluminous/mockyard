"""Read-only registry proxy for Kind nodes (PoC, standard library only).

Serves the Distribution API subset containerd uses for pulls:
  GET/HEAD /v2/
  GET/HEAD /v2/<name>/manifests/<tag|digest>
  GET/HEAD /v2/<name>/blobs/<digest>      (Range supported)

Sources, in this order:
  1. "cached": refs declared in the config (pinned tag -> digest from Mockyard's lock / index),
     served straight from Mockyard's fetch cache (<cache>/blobs/sha256/<hex>), no copies.
  2. "local": refs declared as local images, exported on demand from the Podman store through
     the API socket (docker-archive), converted to an OCI manifest with UNCOMPRESSED layers
     (blob digest = diff_id), memoised by image ID in <store>.
  3. everything else: 404 and one JSON line in the request log.

Which registry a request is for: containerd sends `?ns=<registry host>` to mirror hosts
(hosts.toml). Without `ns`, the first path component is taken as the host if it contains a dot
or colon or is `localhost` (override_path style), else docker.io.

Config (JSON, re-read when its mtime changes):
  {"cache": "/cache", "store": "/store", "log": "/out/requests.jsonl",
   "podman_socket": "/run/podman/podman.sock",
   "cached": {"docker.io/library/python:3.12-alpine": "sha256:..."},
   "local": {"localhost/poc-app:dev": "localhost/poc-app:dev",
             "registry.corp.example/team/app:1.2.3": "localhost/poc-app:dev"},
   "node_names": {"10.89.1.2": "my-poc-reg-m-control-plane"}}

Every outbound connection attempt by this process is logged (audit hook on socket.connect),
which is how the PoC shows the proxy never reaches a registry.
"""

from __future__ import annotations

import hashlib
import http.client
import http.server
import json
import os
import re
import socket
import sys
import tarfile
import threading
import time
import urllib.parse
from pathlib import Path

OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
OCI_CONFIG = "application/vnd.oci.image.config.v1+json"
OCI_LAYER_TAR = "application/vnd.oci.image.layer.v1.tar"
DOCKER_LIST = "application/vnd.docker.distribution.manifest.list.v2+json"
DOCKER_MANIFEST = "application/vnd.docker.distribution.manifest.v2+json"
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
PATH_RE = re.compile(r"^/v2/(?P<name>.+)/(?P<kind>manifests|blobs)/(?P<ref>[^/]+)$")

CONFIG_PATH = Path(sys.argv[1] if len(sys.argv) > 1 else "/poc/config.json")
_cfg: dict = {}
_cfg_mtime = 0.0
_cfg_lock = threading.Lock()
_log_lock = threading.Lock()
_export_locks: dict[str, threading.Lock] = {}
_closure: dict[str, set[str]] = {}  # allowed digests per declared cached ref


def log(event: dict) -> None:
    event = {"t": round(time.time(), 3), **event}
    line = json.dumps(event, sort_keys=True)
    print(line, flush=True)
    path = _cfg.get("log")
    if path:
        with _log_lock, open(path, "a") as f:
            f.write(line + "\n")


def _audit(name: str, args: tuple) -> None:
    if name == "socket.connect":
        addr = args[1]
        log({"event": "outbound-connect", "address": str(addr)})


sys.addaudithook(_audit)


def cfg() -> dict:
    global _cfg, _cfg_mtime
    m = CONFIG_PATH.stat().st_mtime
    if m != _cfg_mtime:
        with _cfg_lock:
            _cfg = json.loads(CONFIG_PATH.read_text())
            _cfg_mtime = m
            _closure.clear()
    return _cfg


# -- cached images (Mockyard fetch cache) ------------------------------------------------------
def cache_path(digest: str) -> Path:
    return Path(cfg()["cache"]) / "blobs" / "sha256" / digest[7:]


def media_type(body: bytes) -> str:
    doc = json.loads(body)
    if doc.get("mediaType"):
        return doc["mediaType"]
    return OCI_INDEX if "manifests" in doc else OCI_MANIFEST


def closure(ref: str, digest: str) -> set[str]:
    """Digests reachable from a declared image that are present in the cache."""
    if ref in _closure:
        return _closure[ref]
    out: set[str] = set()
    todo = [digest]
    while todo:
        d = todo.pop()
        p = cache_path(d)
        if d in out or not p.is_file():
            continue
        out.add(d)
        if p.stat().st_size > 4 << 20:
            continue  # a layer, not a manifest
        try:
            doc = json.loads(p.read_bytes())
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(doc, dict):
            continue
        for m in doc.get("manifests", []):
            todo.append(m["digest"])
        if "config" in doc:
            out.add(doc["config"]["digest"])
            for layer in doc.get("layers", []):
                out.add(layer["digest"])
    _closure[ref] = out
    return out


# -- local images (Podman API socket) ----------------------------------------------------------
class UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path: str) -> None:
        super().__init__("localhost", timeout=600)
        self.path_ = path

    def connect(self) -> None:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(self.path_)
        self.sock = s


def podman(method: str, url: str):
    c = UnixHTTP(cfg()["podman_socket"])
    c.request(method, url)
    return c, c.getresponse()


def store() -> Path:
    p = Path(cfg()["store"])
    (p / "blobs" / "sha256").mkdir(parents=True, exist_ok=True)
    (p / "by-id").mkdir(parents=True, exist_ok=True)
    return p


def store_path(digest: str) -> Path:
    return store() / "blobs" / "sha256" / digest[7:]


def local_manifest(local_name: str) -> tuple[str, dict] | None:
    """(manifest digest, timing info) of the current image behind `local_name`, exporting it
    once per image ID. None when the store has no such image."""
    t0 = time.monotonic()
    q = urllib.parse.quote(local_name, safe="")
    c, r = podman("GET", f"/v4.0.0/libpod/images/{q}/json")
    body = r.read()
    c.close()
    if r.status == 404:
        return None
    if r.status != 200:
        raise RuntimeError(f"podman inspect {local_name}: {r.status} {body[:200]!r}")
    image_id = json.loads(body)["Id"]
    t_inspect = time.monotonic() - t0
    memo = store() / "by-id" / image_id
    if memo.is_file():
        return memo.read_text().strip(), {"image_id": image_id, "inspect_s": round(t_inspect, 3),
                                          "exported": False}
    lock = _export_locks.setdefault(image_id, threading.Lock())
    with lock:
        if memo.is_file():
            return memo.read_text().strip(), {"image_id": image_id, "exported": False}
        t1 = time.monotonic()
        digest, size = export(image_id)
        memo.write_text(digest + "\n")
        info = {"image_id": image_id, "inspect_s": round(t_inspect, 3), "exported": True,
                "export_s": round(time.monotonic() - t1, 3), "bytes": size}
        log({"event": "local-export", "name": local_name, **info, "manifest": digest})
        return digest, info


def export(image_id: str) -> tuple[str, int]:
    """Stream `podman save` (docker-archive) through the socket; every member is hashed while it
    is written. Layers stay uncompressed: their digest is the diff_id."""
    c, r = podman("GET", f"/v4.0.0/libpod/images/{image_id}/get?format=docker-archive")
    if r.status != 200:
        raise RuntimeError(f"podman export {image_id}: {r.status}")
    tmpdir = store() / "tmp"
    tmpdir.mkdir(exist_ok=True)
    members: dict[str, tuple[str, int]] = {}  # member name -> (digest, size)
    manifest_json = None
    total = 0
    with tarfile.open(fileobj=r, mode="r|") as tf:
        for m in tf:
            if not m.isfile():
                continue
            f = tf.extractfile(m)
            if m.name == "manifest.json":
                manifest_json = json.loads(f.read())
                continue
            h = hashlib.sha256()
            tmp = tmpdir / f"{threading.get_ident()}.part"
            with open(tmp, "wb") as out:
                while chunk := f.read(1 << 20):
                    h.update(chunk)
                    out.write(chunk)
            d = "sha256:" + h.hexdigest()
            os.replace(tmp, store_path(d))
            members[m.name] = (d, m.size)
            total += m.size
    c.close()
    entry = manifest_json[0]
    cfg_digest, cfg_size = members[entry["Config"]]
    if cfg_digest[7:] != image_id:
        raise RuntimeError(f"config digest {cfg_digest} != image id {image_id}")
    layers = [members[name] for name in entry["Layers"]]
    manifest = {
        "schemaVersion": 2,
        "mediaType": OCI_MANIFEST,
        "config": {"mediaType": OCI_CONFIG, "digest": cfg_digest, "size": cfg_size},
        "layers": [{"mediaType": OCI_LAYER_TAR, "digest": d, "size": s} for d, s in layers],
    }
    body = json.dumps(manifest, separators=(",", ":")).encode()
    md = "sha256:" + hashlib.sha256(body).hexdigest()
    store_path(md).write_bytes(body)
    return md, total


def local_digests() -> set[str]:
    out: set[str] = set()
    for memo in (store() / "by-id").iterdir():
        md = memo.read_text().strip()
        out.add(md)
        doc = json.loads(store_path(md).read_bytes())
        out.add(doc["config"]["digest"])
        out.update(layer["digest"] for layer in doc["layers"])
    return out


# -- HTTP ----------------------------------------------------------------------------------------
def split_name(name: str, ns: str | None) -> tuple[str, str]:
    if ns:
        return ns, name
    first, _, rest = name.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost"):
        return first, rest
    return "docker.io", name


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "mockyard-registry-proxy/poc"

    def log_message(self, *a) -> None:  # replaced by JSON lines
        pass

    def do_HEAD(self) -> None:
        self.handle_req(head=True)

    def do_GET(self) -> None:
        self.handle_req(head=False)

    def _deny(self, code: int, method: str) -> None:
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def handle_req(self, head: bool) -> None:
        t0 = time.monotonic()
        conf = cfg()
        url = urllib.parse.urlsplit(self.path)
        qs = urllib.parse.parse_qs(url.query)
        ns = qs.get("ns", [None])[0]
        client = self.client_address[0]
        node = conf.get("node_names", {}).get(client, client)
        ev = {"event": "request", "method": self.command, "path": url.path, "ns": ns,
              "node": node, "ua": self.headers.get("User-Agent", "")}
        if url.path in ("/v2", "/v2/"):
            self.send_response(200)
            self.send_header("Docker-Distribution-API-Version", "registry/2.0")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        m = PATH_RE.match(url.path)
        if not m:
            self._deny(404, self.command)
            log({**ev, "status": 404, "reason": "unknown path"})
            return
        host, repo = split_name(m["name"], ns)
        ref = m["ref"]
        is_digest = bool(DIGEST_RE.match(ref))
        full = f"{host}/{repo}" + (f"@{ref}" if is_digest else f":{ref}")
        ev.update({"image": full, "kind": m["kind"]})
        try:
            found = self.resolve(conf, host, repo, ref, m["kind"], is_digest)
        except Exception as e:  # noqa: BLE001
            self._deny(500, self.command)
            log({**ev, "status": 500, "error": repr(e)})
            return
        if found is None:
            self._deny(404, self.command)
            log({**ev, "status": 404, "reason": "not declared", "undeclared": True})
            return
        digest, path, source, extra = found
        size = path.stat().st_size
        ctype = "application/octet-stream"
        if m["kind"] == "manifests":
            ctype = media_type(path.read_bytes())
        start, end, status = 0, size - 1, 200
        rng = self.headers.get("Range")
        if rng and m["kind"] == "blobs":
            mr = re.match(r"bytes=(\d*)-(\d*)$", rng)
            if mr:
                start = int(mr[1]) if mr[1] else size - int(mr[2])
                end = int(mr[2]) if mr[1] and mr[2] else size - 1
                status = 206
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Docker-Content-Digest", digest)
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if not head:
            self.wfile.flush()
            with open(path, "rb") as f:
                self.connection.sendfile(f, start, end - start + 1)
        log({**ev, "status": status, "source": source, "digest": digest, "bytes": size,
             "range": rng, "seconds": round(time.monotonic() - t0, 3), **extra})

    def resolve(self, conf, host, repo, ref, kind, is_digest):
        """(digest, file, source, extra) or None."""
        name = f"{host}/{repo}"
        cached = conf.get("cached", {})
        local = conf.get("local", {})
        # 1. cached images: tag -> pinned digest; digest must be in a declared image's closure
        for full, pinned in cached.items():
            n, _, tag = full.rpartition(":")
            if n != name:
                continue
            if kind == "manifests" and not is_digest and tag == ref:
                return pinned, cache_path(pinned), "cache", {}
            if is_digest and ref in closure(full, pinned):
                return ref, cache_path(ref), "cache", {}
        # 2. local images
        for full, src in local.items():
            n, _, tag = full.rpartition(":")
            if n != name:
                continue
            if kind == "manifests" and not is_digest and tag == ref:
                res = local_manifest(src)
                if res is None:
                    return None
                md, info = res
                return md, store_path(md), "local", {"local": src, **info}
            if is_digest and ref in local_digests() and store_path(ref).is_file():
                return ref, store_path(ref), "local", {}
        return None


def main() -> None:
    conf = cfg()
    port = int(conf.get("port", 5000))
    srv = http.server.ThreadingHTTPServer((conf.get("bind", "0.0.0.0"), port), Handler)
    srv.daemon_threads = True
    log({"event": "start", "port": port, "cached": len(conf.get("cached", {})),
         "local": len(conf.get("local", {}))})
    srv.serve_forever()


if __name__ == "__main__":
    main()
