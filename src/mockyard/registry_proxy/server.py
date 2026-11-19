"""The HTTP side of the registry proxy: the Distribution API subset containerd pulls with.

    GET  /v2/                                 200
    GET|HEAD /v2/<name>/manifests/<tag|digest>
    GET|HEAD /v2/<name>/blobs/<digest>        (Range supported; served with sendfile)

Which registry a request is for: containerd adds `?ns=<registry host>` to every request to a
mirror (also to the `server` when it differs from the upstream host). Without `ns`, the first
path component is the host when it has a dot or a colon or is `localhost`, else `docker.io`.

Config (JSON, written by `mockyard up`, re-read when its mtime changes):

    {"schema": 1, "port": 5000,
     "cache": "/cache/blobs",            Mockyard's fetch cache blobs (read-only)
     "store": "/registry/store",         converted local images (read-write)
     "log": "/registry/requests.jsonl",  request records (read-write)
     "runtime": {"api": "podman", "socket": "/run/mockyard/runtime.sock"} or null,
     "cached": {"docker.io/library/python:3.12-alpine": "sha256:..."},
     "cached_nodes": {"registry.k8s.io/kubectl:v1.31.14": ["my-x-hub-control-plane"]},
                                         nodes allowed to pull a cached image (absent: all)
     "declared": ["..."],                declared but not servable from the cache
     "local": {"registry.corp.example/team/app:1.2.3":
               {"source": "localhost/app:dev", "nodes": ["my-x-main-control-plane"]}},
     "nodes": {"10.89.0.3": "my-x-main-control-plane"},
     "keep": 3}

Records (one JSON line each in `log`): every manifest request (served, refused, failed), the
canary requests `up` makes, local exports and clean-ups. Served blobs are not recorded.
"""

from __future__ import annotations

import http.server
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

from mockyard.registry_proxy import CANARY_REPOSITORY, CONFIG_SCHEMA, DEFAULT_PORT
from mockyard.registry_proxy.local import (
    OCI_INDEX,
    OCI_MANIFEST,
    LocalImageError,
    LocalStore,
    RuntimeAPI,
)

DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
PATH_RE = re.compile(r"^/v2/(?P<name>.+)/(?P<kind>manifests|blobs)/(?P<ref>[^/]+)$")
MANIFEST_MAX = 4 << 20
"""Blobs larger than this are layers, never parsed as manifests."""
LOG_ROTATE_BYTES = 4 << 20


def split_name(name: str, ns: str | None) -> tuple[str, str]:
    """(registry host, repository) of a request path's name."""
    if ns:
        return ns, name
    first, _, rest = name.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost"):
        return first, rest
    return "docker.io", name


def normalize_name(ref_name: str) -> str:
    """`python` and `docker.io/python` -> `docker.io/library/python`; `istio/pilot` ->
    `docker.io/istio/pilot`."""
    first, _, rest = ref_name.partition("/")
    if not rest:
        return f"docker.io/library/{ref_name}"
    if first == "docker.io" and "/" not in rest:
        return f"docker.io/library/{rest}"
    if "." in first or ":" in first or first == "localhost":
        return ref_name
    return f"docker.io/{ref_name}"


def split_ref(ref: str) -> tuple[str, str]:
    """`<name>:<tag>` -> (normalized name, tag)."""
    name, _, tag = ref.rpartition(":")
    return normalize_name(name), tag


def media_type(body: bytes) -> str:
    doc = json.loads(body)
    if doc.get("mediaType"):
        return str(doc["mediaType"])
    return OCI_INDEX if "manifests" in doc else OCI_MANIFEST


class Proxy:
    """Configuration, resolution and records; independent of the HTTP server (tests use it
    directly)."""

    def __init__(self, config_path: Path) -> None:
        self.config_path = Path(config_path)
        self._cfg: dict[str, Any] = {}
        self._mtime = -1.0
        self._cfg_lock = threading.Lock()
        self._log_lock = threading.Lock()
        self._closure: dict[str, set[str]] = {}
        self._names: dict[str, str] = {}
        self.store: LocalStore | None = None
        self._store_key: tuple[str, str] | None = None
        self.config()

    # -- configuration ---------------------------------------------------------------------
    def config(self) -> dict[str, Any]:
        try:
            m = self.config_path.stat().st_mtime
        except OSError:
            return self._cfg
        if m != self._mtime:
            with self._cfg_lock:
                if m != self._mtime:
                    cfg = json.loads(self.config_path.read_text())
                    if cfg.get("schema") != CONFIG_SCHEMA:
                        raise ValueError(f"registry proxy config schema {cfg.get('schema')!r}; "
                                         f"this proxy reads {CONFIG_SCHEMA}")
                    self._cfg = cfg
                    self._mtime = m
                    self._closure.clear()
                    rt = cfg.get("runtime") or None
                    keep = int(cfg.get("keep", 3))
                    # A new store clears tmp/ (an export in progress) and has its own lock:
                    # keep the one there is while its store folder and runtime are the same.
                    key = (str(cfg["store"]), json.dumps(rt, sort_keys=True))
                    if self.store is None or key != self._store_key:
                        api = RuntimeAPI(rt["socket"], rt.get("api", "podman")) if rt else None
                        self.store = LocalStore(Path(cfg["store"]), api, keep=keep,
                                                log=self.log)
                        self._store_key = key
                    else:
                        self.store.keep = max(1, keep)
        return self._cfg

    # -- records ---------------------------------------------------------------------------
    def log(self, event: dict[str, Any]) -> None:
        line = json.dumps({"t": round(time.time(), 3), **event}, sort_keys=True)
        path = self._cfg.get("log")
        if not path:
            print(line, flush=True)
            return
        with self._log_lock:
            p = Path(path)
            try:
                if p.stat().st_size > LOG_ROTATE_BYTES:
                    os.replace(p, p.with_name(p.name + ".1"))
            except OSError:
                pass
            with open(p, "a") as f:
                f.write(line + "\n")

    def node_name(self, ip: str) -> str:
        known = (self._cfg.get("nodes") or {}).get(ip)
        if known:
            return str(known)
        if ip not in self._names:
            try:  # the runtime's DNS answers PTR queries with the container name
                name = socket.gethostbyaddr(ip)[0].split(".")[0]
            except OSError:
                name = ip
            self._names[ip] = name
        return self._names[ip]

    # -- cached images ---------------------------------------------------------------------
    def cache_path(self, digest: str) -> Path:
        return Path(self._cfg["cache"]) / digest.removeprefix("sha256:")

    def closure(self, ref: str, digest: str) -> set[str]:
        """Digests reachable from a declared image that are present in the cache: the index,
        its manifests, their configs and layers."""
        if ref in self._closure:
            return self._closure[ref]
        out: set[str] = set()
        todo = [digest]
        while todo:
            d = todo.pop()
            p = self.cache_path(d)
            if d in out or not p.is_file():
                continue
            out.add(d)
            if p.stat().st_size > MANIFEST_MAX:
                continue
            try:
                doc = json.loads(p.read_bytes())
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(doc, dict):
                continue
            todo += [m["digest"] for m in doc.get("manifests", []) if "digest" in m]
            if isinstance(doc.get("config"), dict):
                out.add(doc["config"]["digest"])
                out.update(layer["digest"] for layer in doc.get("layers", []))
        self._closure[ref] = out
        return out

    # -- resolution ------------------------------------------------------------------------
    def resolve(self, host: str, repo: str, ref: str, kind: str, node: str
                ) -> tuple[str, Path, dict[str, Any]] | tuple[None, None, dict[str, Any]]:
        """(digest, file, details) to serve, or (None, None, why) for a 404. `why` has
        `undeclared: True` for a request nothing declares."""
        cfg = self.config()
        name = f"docker.io/library/{repo}" if host == "docker.io" and "/" not in repo else \
            f"{host}/{repo}"
        is_digest = bool(DIGEST_RE.match(ref))
        only: dict[str, list[str]] = cfg.get("cached_nodes") or {}
        elsewhere: list[str] = []  # declared, but only for other nodes
        for full, pinned in (cfg.get("cached") or {}).items():
            n, tag = split_ref(full)
            if n != name:
                continue
            by_tag = kind == "manifests" and not is_digest and tag == ref
            if not by_tag and not (is_digest and ref in self.closure(full, pinned)):
                continue
            allowed = only.get(full)
            if kind == "manifests" and allowed and node not in allowed:
                elsewhere += allowed
                continue
            if by_tag:
                path = self.cache_path(pinned)
                if path.is_file():
                    return pinned, path, {"source": "cache"}
                return None, None, {"reason": "declared, but not in the cache"}
            return ref, self.cache_path(ref), {"source": "cache"}
        if elsewhere:
            return None, None, {"reason": f"declared for {', '.join(sorted(set(elsewhere)))} "
                                "only", "undeclared": True}
        local = cfg.get("local") or {}
        sources = {str(v["source"]) for k, v in local.items() if split_ref(k)[0] == name}
        for full, spec in local.items():
            n, tag = split_ref(full)
            if n != name or kind != "manifests" or is_digest or tag != ref:
                continue
            nodes = spec.get("nodes")
            if nodes and node not in nodes:
                return None, None, {"reason": f"declared for {', '.join(nodes)} only",
                                    "undeclared": True}
            assert self.store is not None
            got = self.store.manifest(str(spec["source"]))
            if got is None:
                return None, None, {"reason": "local image not in the runtime's store",
                                    "local": spec["source"], "local_missing": True}
            digest, info = got
            return digest, self.store.blob_path(digest), {"source": "local",
                                                          "local": spec["source"], **info}
        if is_digest and sources and self.store is not None and self.store.allowed(sources, ref):
            return ref, self.store.blob_path(ref), {"source": "local"}
        for full in cfg.get("declared") or []:
            if split_ref(full)[0] == name and (is_digest or split_ref(full)[1] == ref):
                return None, None, {"reason": "declared, but not in the cache"}
        return None, None, {"reason": "not declared", "undeclared": True}


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "mockyard-registry-proxy"
    proxy: Proxy  # set on the subclass made by `serve`

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - records instead
        pass

    def do_HEAD(self) -> None:  # noqa: N802 - http.server API
        self._handle(head=True)

    def do_GET(self) -> None:  # noqa: N802
        self._handle(head=False)

    def _empty(self, code: int, headers: dict[str, str] | None = None) -> None:
        self.send_response(code)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _handle(self, *, head: bool) -> None:
        t0 = time.monotonic()
        url = urllib.parse.urlsplit(self.path)
        ns = urllib.parse.parse_qs(url.query).get("ns", [None])[0]
        if url.path in ("/v2", "/v2/"):
            self._empty(200, {"Docker-Distribution-API-Version": "registry/2.0"})
            return
        p = self.proxy
        node = p.node_name(self.client_address[0])
        m = PATH_RE.match(url.path)
        # Records are written before the response, so whoever made the request can read them.
        if not m:
            p.log({"event": "request", "method": self.command, "path": url.path, "node": node,
                   "status": 404, "reason": "unknown path"})
            self._empty(404)
            return
        host, repo = split_name(m["name"], ns)
        ref, kind = m["ref"], m["kind"]
        is_digest = bool(DIGEST_RE.match(ref))
        image = f"{host}/{repo}" + (f"@{ref}" if is_digest else f":{ref}")
        ev: dict[str, Any] = {"event": "request", "method": self.command, "kind": kind,
                              "registry": host, "repository": repo, "reference": ref,
                              "image": image, "node": node}
        if repo.rsplit("/", 1)[-1] == CANARY_REPOSITORY:
            p.log({**ev, "event": "canary", "status": 404})
            self._empty(404)
            return
        try:
            digest, path, extra = p.resolve(host, repo, ref, kind, node)
        except (LocalImageError, OSError, ValueError) as e:
            p.log({**ev, "status": 500, "error": f"{type(e).__name__}: {e}"})
            self._empty(500)
            return
        if digest is None or path is None:
            p.log({**ev, "status": 404, **extra})
            self._empty(404)
            return
        try:
            size = path.stat().st_size
        except OSError:
            p.log({**ev, "status": 404, "reason": "blob vanished"})
            self._empty(404)
            return
        ctype = media_type(path.read_bytes()) if kind == "manifests" else \
            "application/octet-stream"
        start, end, status = 0, size - 1, 200
        rng = self.headers.get("Range")
        if rng and kind == "blobs":
            mr = re.match(r"bytes=(\d*)-(\d*)$", rng)
            if mr and (mr[1] or mr[2]):
                start = int(mr[1]) if mr[1] else max(0, size - int(mr[2]))
                end = min(int(mr[2]), size - 1) if mr[1] and mr[2] else size - 1
                status = 206
        if kind == "manifests":
            p.log({**ev, "status": status, "digest": digest,
                   "seconds": round(time.monotonic() - t0, 4), **extra})
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Docker-Content-Digest", digest)
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if not head and end >= start:
            self.wfile.flush()
            with open(path, "rb") as f:
                self.connection.sendfile(f, start, end - start + 1)


def _audit_connects(proxy: Proxy) -> None:
    """Record every connection this process opens other than the runtime socket (there should
    be none: the proxy never contacts a registry)."""
    def hook(event: str, args: tuple[Any, ...]) -> None:
        if event != "socket.connect":
            return
        addr = args[1]
        rt = proxy._cfg.get("runtime") or {}
        if isinstance(addr, str) and addr == rt.get("socket"):
            return
        proxy.log({"event": "outbound-connect", "address": str(addr)})

    sys.addaudithook(hook)


def serve(config_path: Path) -> None:
    proxy = Proxy(config_path)
    _audit_connects(proxy)
    handler = type("BoundHandler", (Handler,), {"proxy": proxy})
    port = int(proxy.config().get("port", DEFAULT_PORT))
    srv = http.server.ThreadingHTTPServer(("0.0.0.0", port), handler)
    srv.daemon_threads = True
    cfg = proxy.config()
    proxy.log({"event": "start", "port": port, "cached": len(cfg.get("cached") or {}),
               "local": len(cfg.get("local") or {}), "pid": os.getpid()})
    print(f"mockyard registry proxy on :{port}", file=sys.stderr, flush=True)
    srv.serve_forever()
