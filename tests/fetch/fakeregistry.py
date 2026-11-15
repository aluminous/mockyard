"""In-process fake HTTP servers for the fetcher tests (standard library only).

`FakeServer` is a threaded HTTP server with a few behaviours the tests switch on:

- a distribution-API registry (`/v2/...`) with an optional Bearer token flow (`/token`),
  optional Basic credentials for the token endpoint, and blob redirects to another server
  (a "CDN" on another port, so another origin);
- plain files (`/files/<name>`) with Range support, scripted failures (503s, a connection cut
  after N bytes) and redirects;
- a request log (path + headers) per server to assert what each host saw.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import os
import re
import tarfile
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from mockyard.core.runner import CommandRunner

OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
OCI_CONFIG = "application/vnd.oci.image.config.v1+json"
OCI_LAYER = "application/vnd.oci.image.layer.v1.tar+gzip"
TOKEN = "tok-0123456789abcdef-secret"


def sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


@dataclass
class Logged:
    method: str
    path: str
    headers: dict[str, str]


@dataclass
class State:
    blobs: dict[str, bytes] = field(default_factory=dict)  # digest -> bytes
    manifests: dict[tuple[str, str], tuple[str, bytes]] = field(default_factory=dict)
    files: dict[str, bytes] = field(default_factory=dict)
    require_token: bool = False
    basic_login: tuple[str, str] | None = None  # token endpoint wants these credentials
    cdn: str | None = None  # base URL blobs redirect to
    redirect_files: dict[str, str] = field(default_factory=dict)  # name -> absolute URL
    fail_times: dict[str, int] = field(default_factory=dict)  # path -> 503 count
    cut_after: dict[str, int] = field(default_factory=dict)  # path -> bytes, first time only
    tamper: dict[str, bytes] = field(default_factory=dict)  # path -> body served instead
    log: list[Logged] = field(default_factory=list)


class _Handler(BaseHTTPRequestHandler):
    server: _Server
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # silence
        return

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle(head=True)

    def do_GET(self) -> None:  # noqa: N802
        self._handle(head=False)

    # -- helpers ----------------------------------------------------------------------------
    def _send(self, status: int, body: bytes = b"", headers: dict[str, str] | None = None,
              head: bool = False) -> None:
        self.send_response(status)
        hdrs = {"Content-Length": str(len(body)), **(headers or {})}
        for k, v in hdrs.items():
            self.send_header(k, v)
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _serve_bytes(self, path: str, data: bytes, ctype: str, head: bool,
                     extra: dict[str, str] | None = None) -> None:
        st = self.server.state
        data = st.tamper.get(path, data)
        rng = self.headers.get("Range")
        status, start = 200, 0
        headers = {"Content-Type": ctype, "Accept-Ranges": "bytes", **(extra or {})}
        if rng:
            m = re.match(r"bytes=(\d+)-(\d*)", rng)
            if m:
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else len(data) - 1
                if start >= len(data):
                    self._send(416, b"", {"Content-Range": f"bytes */{len(data)}"}, head)
                    return
                status = 206
                headers["Content-Range"] = f"bytes {start}-{end}/{len(data)}"
                data = data[start:end + 1]
        cut = st.cut_after.pop(path, None)
        if cut is not None and not head:
            self.send_response(status)
            headers["Content-Length"] = str(len(data))
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data[:cut])
            self.wfile.flush()
            self.close_connection = True
            self.connection.shutdown(2)
            return
        self._send(status, data, headers, head)

    def _challenge(self) -> None:
        port = self.server.server_address[1]
        self._send(401, b'{"errors":[{"code":"UNAUTHORIZED"}]}', {
            "WWW-Authenticate": f'Bearer realm="http://127.0.0.1:{port}/token",'
                                f'service="fake-registry"',
            "Content-Type": "application/json"})

    # -- dispatch ---------------------------------------------------------------------------
    def _handle(self, head: bool) -> None:
        st = self.server.state
        path = self.path.split("?", 1)[0]
        st.log.append(Logged(self.command, self.path, {k.lower(): v for k, v in
                                                       self.headers.items()}))
        if st.fail_times.get(path, 0) > 0:
            st.fail_times[path] -= 1
            self._send(503, b"busy", {"Retry-After": "0"}, head)
            return
        if path == "/token":
            if st.basic_login:
                want = "Basic " + base64.b64encode(":".join(st.basic_login).encode()).decode()
                if self.headers.get("Authorization") != want:
                    self._send(401, b"bad credentials", head=head)
                    return
            self._send(200, json.dumps({"token": TOKEN}).encode(),
                       {"Content-Type": "application/json"}, head)
            return
        if path.startswith("/v2/"):
            if st.require_token and self.headers.get("Authorization") != f"Bearer {TOKEN}":
                self._challenge()
                return
            m = re.match(r"^/v2/(.+)/(manifests|blobs)/([^/]+)$", path)
            if path == "/v2/":
                self._send(200, b"{}", {"Content-Type": "application/json"}, head)
                return
            if not m:
                self._send(404, b"not found", head=head)
                return
            repo, kind, ref = m.groups()
            if kind == "manifests":
                entry = st.manifests.get((repo, ref))
                if entry is None:
                    self._send(404, b'{"errors":[{"code":"MANIFEST_UNKNOWN"}]}', head=head)
                    return
                mt, body = entry
                self._serve_bytes(path, body, mt, head, {"Docker-Content-Digest": sha(body)})
                return
            if ref not in st.blobs:
                self._send(404, b"blob unknown", head=head)
                return
            if st.cdn:
                self._send(307, b"", {"Location": f"{st.cdn}/cdn/{ref}?sig=abc123"}, head)
                return
            self._serve_bytes(path, st.blobs[ref], "application/octet-stream", head)
            return
        if path.startswith("/cdn/"):
            digest = path[len("/cdn/"):]
            if digest not in st.blobs:
                self._send(404, b"no", head=head)
                return
            self._serve_bytes(path, st.blobs[digest], "application/octet-stream", head)
            return
        if path.startswith("/files/"):
            name = path[len("/files/"):]
            if name in st.redirect_files:
                self._send(302, b"", {"Location": st.redirect_files[name]}, head)
                return
            if name not in st.files:
                self._send(404, b"no such file", head=head)
                return
            self._serve_bytes(path, st.files[name], "application/octet-stream", head)
            return
        if path == "/ua":
            self._send(200, (self.headers.get("User-Agent") or "").encode(), head=head)
            return
        self._send(404, b"unknown", head=head)


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.state = State()


class FakeServer:
    def __init__(self) -> None:
        self._srv = _Server()
        self._thread = threading.Thread(target=self._srv.serve_forever, args=(0.05,), daemon=True)
        self._thread.start()

    @property
    def state(self) -> State:
        return self._srv.state

    @property
    def port(self) -> int:
        return self._srv.server_address[1]

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def host(self) -> str:
        return f"127.0.0.1:{self.port}"

    def requests(self, prefix: str = "") -> list[Logged]:
        return [r for r in self.state.log if r.path.startswith(prefix)]

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


# ------------------------------------------------------------------------------ fake images


def make_layer(files: dict[str, bytes], *, dirs: dict[str, tuple[int, int, int]] | None = None,
               symlinks: dict[str, str] | None = None) -> tuple[bytes, str]:
    """(gzip bytes, diff_id). `dirs`: path -> (mode, uid, gid)."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for path, (mode, uid, gid) in sorted((dirs or {}).items()):
            ti = tarfile.TarInfo(path)
            ti.type, ti.mode, ti.uid, ti.gid = tarfile.DIRTYPE, mode, uid, gid
            tf.addfile(ti)
        for path, target in sorted((symlinks or {}).items()):
            ti = tarfile.TarInfo(path)
            ti.type, ti.linkname = tarfile.SYMTYPE, target
            tf.addfile(ti)
        for path, data in sorted(files.items()):
            ti = tarfile.TarInfo(path)
            ti.size, ti.mode = len(data), 0o644
            tf.addfile(ti, io.BytesIO(data))
    diff_id = sha(raw.getvalue())
    return gzip.compress(raw.getvalue(), mtime=0), diff_id


@dataclass
class FakeImage:
    repo: str
    tag: str
    index_digest: str
    platforms: dict[str, str]  # platform -> manifest digest
    blobs: dict[str, bytes]


def add_image(
    state: State,
    repo: str,
    tag: str,
    *,
    platforms: tuple[str, ...] = ("linux/arm64", "linux/amd64"),
    attestation: bool = True,
    layer_files: dict[str, bytes] | None = None,
    dirs: dict[str, tuple[int, int, int]] | None = None,
    symlinks: dict[str, str] | None = None,
    big: int = 0,
) -> FakeImage:
    """Put a multi-platform OCI image (index + per-platform manifests) into `state`."""
    entries, plat_digests, blobs = [], {}, {}
    for plat in platforms:
        os_, arch = plat.split("/")[:2]
        files = dict(layer_files or {"etc/hello.txt": f"hello {plat}\n".encode()})
        if big:
            seed = plat.encode()
            files["data.bin"] = b"".join(hashlib.sha256(seed + i.to_bytes(4, "big")).digest()
                                         for i in range(big // 32 + 1))[:big]
        layer, diff_id = make_layer(files, dirs=dirs, symlinks=symlinks)
        config = {
            "architecture": arch, "os": os_,
            **({"variant": "v8"} if arch == "arm64" else {}),
            "config": {"Env": ["PATH=/usr/bin:/bin", "LANG=C"], "Cmd": ["sh"]},
            "rootfs": {"type": "layers", "diff_ids": [diff_id]},
            "history": [{"created_by": "fake"}],
        }
        cfg = json.dumps(config, sort_keys=True).encode()
        manifest = {
            "schemaVersion": 2, "mediaType": OCI_MANIFEST,
            "config": {"mediaType": OCI_CONFIG, "digest": sha(cfg), "size": len(cfg)},
            "layers": [{"mediaType": OCI_LAYER, "digest": sha(layer), "size": len(layer)}],
        }
        mbody = json.dumps(manifest, sort_keys=True).encode()
        for b in (cfg, layer):
            blobs[sha(b)] = b
        state.manifests[(repo, sha(mbody))] = (OCI_MANIFEST, mbody)
        plat_digests[plat] = sha(mbody)
        p = {"os": os_, "architecture": arch}
        if arch == "arm64":
            p["variant"] = "v8"
        entries.append({"mediaType": OCI_MANIFEST, "digest": sha(mbody), "size": len(mbody),
                        "platform": p})
        if attestation:
            att = json.dumps({"schemaVersion": 2, "mediaType": OCI_MANIFEST, "layers": [],
                              "config": {"digest": sha(b"x"), "size": 1,
                                         "mediaType": OCI_CONFIG}}).encode()
            state.manifests[(repo, sha(att))] = (OCI_MANIFEST, att)
            entries.append({"mediaType": OCI_MANIFEST, "digest": sha(att), "size": len(att),
                            "platform": {"os": "unknown", "architecture": "unknown"},
                            "annotations": {"vnd.docker.reference.type": "attestation-manifest",
                                            "vnd.docker.reference.digest": sha(mbody)}})
    index = json.dumps({"schemaVersion": 2, "mediaType": OCI_INDEX, "manifests": entries},
                       sort_keys=True).encode()
    state.manifests[(repo, tag)] = (OCI_INDEX, index)
    state.manifests[(repo, sha(index))] = (OCI_INDEX, index)
    state.blobs.update(blobs)
    return FakeImage(repo, tag, sha(index), plat_digests, blobs)


# ---------------------------------------------------------------------------------- helpers


class RecordingRunner(CommandRunner):
    """Real subprocesses, but every argv and stdin is kept for assertions."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[tuple[str, ...], str | None]] = []

    def _spawn(self, argv, input, env, timeout, cwd):  # type: ignore[no-untyped-def]
        self.calls.append((argv, input))
        return super()._spawn(argv, input, env, timeout, cwd)


def all_argv_text(runner: RecordingRunner) -> str:
    return "\n".join(" ".join(a) for a, _ in runner.calls)


def env_flag(name: str) -> bool:
    return os.environ.get(name, "") == "1"
