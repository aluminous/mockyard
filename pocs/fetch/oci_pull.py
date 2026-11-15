#!/usr/bin/env python3
"""curl-oci PoC: a minimal OCI registry client that shells out to the system `curl`.

Every HTTP request is one `curl` process. Secrets (bearer tokens) are passed to curl on stdin
(`-K -`), never on argv. Redirects are followed by hand: the registry request carries the token,
the CDN request does not.

Cache layout (content-addressed, shared by all images):
    <cache>/blobs/sha256/<hex>     manifests, indexes, configs, layers (verified before rename)
    <cache>/tmp/                   partial downloads (resumed with `curl -C -`)

Library use: see `pull()`, `write_archive()`. CLI:
    oci_pull.py pull REF [--platform linux/arm64] [--out FILE] [--format oci|docker|both]
    oci_pull.py resolve REF            print index/manifest digests for REF
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlsplit

HERE = Path(__file__).resolve().parent
DEFAULT_CACHE = HERE / "out" / "cache"
CURL = os.environ.get("MYD_CURL", "curl")

OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
DOCKER_LIST = "application/vnd.docker.distribution.manifest.list.v2+json"
DOCKER_MANIFEST = "application/vnd.docker.distribution.manifest.v2+json"
INDEX_TYPES = {OCI_INDEX, DOCKER_LIST}
MANIFEST_TYPES = {OCI_MANIFEST, DOCKER_MANIFEST}
ACCEPT = ", ".join([OCI_INDEX, DOCKER_LIST, OCI_MANIFEST, DOCKER_MANIFEST])

# curl exit codes that mean "TLS handshake/verification failed".
TLS_EXIT_CODES = {35, 51, 53, 54, 58, 59, 60, 64, 66, 77, 80, 82, 83, 90, 91}


class FetchError(Exception):
    pass


class TLSError(FetchError):
    pass


# --------------------------------------------------------------------------------------------
# curl wrapper
# --------------------------------------------------------------------------------------------

@dataclass
class Resp:
    status: int
    headers: dict[str, str]
    url: str
    size: int
    exitcode: int
    errormsg: str
    out: Path

    def body(self) -> bytes:
        return self.out.read_bytes()


class Stats:
    def __init__(self):
        self.lock = threading.Lock()
        self.requests = 0
        self.bytes = 0
        self.hosts: set[str] = set()

    def add(self, url: str, n: int):
        with self.lock:
            self.requests += 1
            self.bytes += n
            self.hosts.add(urlsplit(url).hostname or "?")


STATS = Stats()


def _q(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def curl(url: str, out: Path, headers: list[str] = (), resume: bool = False,
         max_time: float | None = None, limit_rate: str | None = None) -> Resp:
    """One GET with the system curl. Never follows redirects (we do that by hand)."""
    hdr = out.with_name(out.name + ".hdr")
    cfg = [f"url = {_q(url)}"] + [f"header = {_q(h)}" for h in headers]
    cmd = [CURL, "-sS", "--proto", "=https,http", "--connect-timeout", "30",
           "-D", str(hdr), "-o", str(out), "-w", "%{json}", "-K", "-"]
    if resume:
        cmd += ["-C", "-"]
    if max_time:
        cmd += ["--max-time", str(max_time)]
    if limit_rate:
        cmd += ["--limit-rate", limit_rate]
    p = subprocess.run(cmd, input="\n".join(cfg) + "\n", capture_output=True, text=True)
    try:
        info = json.loads(p.stdout) if p.stdout.strip() else {}
    except json.JSONDecodeError:
        info = {}
    exitcode = int(info.get("exitcode", p.returncode))
    status = int(info.get("http_code", 0) or 0)
    headers_out: dict[str, str] = {}
    if hdr.exists():
        # Keep only the last header block (in case of 100-continue etc.).
        blocks = re.split(r"\r?\n\r?\n", hdr.read_text("latin-1").strip())
        for line in blocks[-1].splitlines()[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers_out[k.strip().lower()] = v.strip()
        hdr.unlink()
    size = int(info.get("size_download", 0) or 0)
    STATS.add(url, size)
    r = Resp(status, headers_out, url, size, exitcode,
             info.get("errormsg") or p.stderr.strip(), out)
    if exitcode in TLS_EXIT_CODES:
        raise TLSError(f"TLS failure talking to {urlsplit(url).hostname} (curl exit {exitcode}: "
                       f"{r.errormsg})\n{tls_diagnose(url)}")
    return r


def tls_diagnose(url: str) -> str:
    """Second, credential-free probe with -k to show which certificate the peer presents."""
    host = urlsplit(url).hostname
    p = subprocess.run([CURL, "-sS", "-k", "-o", "/dev/null", "--connect-timeout", "15",
                        "-w", "%{certs}", f"https://{host}/"], capture_output=True, text=True)
    lines = [ln for ln in p.stdout.splitlines() if ln.startswith(("Subject:", "Issuer:"))]
    if not lines:
        return "  (could not read the certificate chain: " + (p.stderr.strip() or "no output") + ")"
    chain = "\n".join("  " + ln for ln in lines[:6])
    return (f"  certificate chain presented by {host}:\n{chain}\n"
            "  If the issuer is your corporate proxy CA, make sure it is trusted by the system curl:\n"
            "  it must be in the macOS System keychain (Keychain Access, 'Always Trust'), or set\n"
            "  CURL_CA_BUNDLE=/path/to/bundle.pem containing it (Linux: install into the OS bundle).")


# --------------------------------------------------------------------------------------------
# References and registry auth
# --------------------------------------------------------------------------------------------

@dataclass
class Ref:
    host: str            # docker.io, quay.io, ghcr.io ...
    repo: str            # library/nginx
    tag: str | None
    digest: str | None

    @property
    def api_host(self) -> str:
        return "registry-1.docker.io" if self.host == "docker.io" else self.host

    @property
    def name(self) -> str:
        return f"{self.host}/{self.repo}"

    def tagged(self) -> str:
        return f"{self.name}:{self.tag}" if self.tag else self.name

    def __str__(self):
        s = self.tagged()
        return s + (f"@{self.digest}" if self.digest else "")


def parse_ref(s: str) -> Ref:
    digest = None
    if "@" in s:
        s, digest = s.split("@", 1)
    first, _, rest = s.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost"):
        host, path = first, rest
    else:
        host, path = "docker.io", s
    tag = None
    m = re.match(r"^(.*?)(?::([\w][\w.-]{0,127}))?$", path)
    path, tag = m.group(1), m.group(2)
    if host == "docker.io" and "/" not in path:
        path = "library/" + path
    if not tag and not digest:
        tag = "latest"
    return Ref(host, path, tag, digest)


def _parse_challenge(h: str) -> tuple[str, dict[str, str]]:
    scheme, _, rest = h.partition(" ")
    return scheme.lower(), dict(re.findall(r'(\w+)="([^"]*)"', rest))


class Registry:
    """Anonymous client for one registry host. Tokens are cached per scope."""

    def __init__(self, ref: Ref, workdir: Path):
        self.ref = ref
        self.base = f"https://{ref.api_host}"
        self.scope = f"repository:{ref.repo}:pull"
        self.token: str | None = None
        self.lock = threading.Lock()
        self.workdir = workdir

    def _auth(self, challenge: str):
        scheme, p = _parse_challenge(challenge)
        if scheme != "bearer" or "realm" not in p:
            raise FetchError(f"unsupported auth challenge from {self.ref.api_host}: {challenge!r}")
        q = {"service": p.get("service", ""), "scope": p.get("scope") or self.scope}
        out = Path(tempfile.mktemp(dir=self.workdir, suffix=".token"))
        try:
            r = curl(p["realm"] + "?" + urlencode({k: v for k, v in q.items() if v}), out)
            if r.status != 200:
                raise FetchError(f"token endpoint {p['realm']} returned {r.status}: {r.body()[:200]!r}")
            j = json.loads(r.body())
        finally:
            out.unlink(missing_ok=True)
        self.token = j.get("token") or j.get("access_token")
        if not self.token:
            raise FetchError(f"no token in response from {p['realm']}")

    def get(self, path: str, out: Path, accept: str | None = None) -> Resp:
        """GET against the registry with auth; returns redirects (3xx) without following."""
        for attempt in range(3):
            hdrs = [f"Accept: {accept}"] if accept else []
            if self.token:
                hdrs.append(f"Authorization: Bearer {self.token}")
            r = curl(self.base + path, out, hdrs)
            if r.status == 401 and attempt < 2:
                with self.lock:
                    self._auth(r.headers.get("www-authenticate", ""))
                continue
            return r
        return r


# --------------------------------------------------------------------------------------------
# Cache
# --------------------------------------------------------------------------------------------

def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return "sha256:" + h.hexdigest()


class Cache:
    def __init__(self, root: Path = DEFAULT_CACHE):
        self.root = root
        self.blobs = root / "blobs" / "sha256"
        self.tmp = root / "tmp"
        self.blobs.mkdir(parents=True, exist_ok=True)
        self.tmp.mkdir(parents=True, exist_ok=True)

    def path(self, digest: str) -> Path:
        algo, hexd = digest.split(":", 1)
        if algo != "sha256" or not re.fullmatch(r"[0-9a-f]{64}", hexd):
            raise FetchError(f"unsupported digest {digest}")
        return self.blobs / hexd

    def has(self, digest: str) -> bool:
        return self.path(digest).exists()

    def read(self, digest: str) -> bytes:
        return self.path(digest).read_bytes()

    def put_file(self, src: Path, digest: str, size: int | None = None):
        got = sha256_file(src)
        if got != digest:
            raise FetchError(f"digest mismatch: expected {digest}, got {got}")
        if size is not None and src.stat().st_size != size:
            raise FetchError(f"size mismatch for {digest}: {src.stat().st_size} != {size}")
        os.replace(src, self.path(digest))

    def put_bytes(self, data: bytes) -> str:
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        p = self.path(digest)
        if not p.exists():
            t = self.tmp / (p.name + ".new")
            t.write_bytes(data)
            os.replace(t, p)
        return digest


# --------------------------------------------------------------------------------------------
# Pull
# --------------------------------------------------------------------------------------------

@dataclass
class Pulled:
    ref: Ref
    top_digest: str                 # digest the reference resolves to (index or manifest)
    top_type: str
    manifest_digest: str            # platform manifest digest
    manifest: dict
    config: dict
    platform: str
    downloaded: int = 0
    seconds: float = 0.0
    total_size: int = 0             # compressed size of config + layers
    redirect_hosts: set[str] = field(default_factory=set)


def fetch_manifest(reg: Registry, cache: Cache, reference: str,
                   expect_digest: str | None) -> tuple[str, str, bytes]:
    """Return (digest, mediaType, body). Uses the cache when the digest is known."""
    if expect_digest and cache.has(expect_digest):
        body = cache.read(expect_digest)
        return expect_digest, json.loads(body).get("mediaType", ""), body
    out = Path(tempfile.mktemp(dir=cache.tmp, suffix=".manifest"))
    try:
        r = reg.get(f"/v2/{reg.ref.repo}/manifests/{reference}", out, accept=ACCEPT)
        if r.status != 200:
            raise FetchError(f"manifest {reg.ref.name}:{reference}: HTTP {r.status} "
                             f"{(out.read_bytes()[:300] if out.exists() else b'')!r} {r.errormsg}")
        body = r.body()
    finally:
        out.unlink(missing_ok=True)
    digest = "sha256:" + hashlib.sha256(body).hexdigest()
    hdr = r.headers.get("docker-content-digest")
    if expect_digest and digest != expect_digest:
        raise FetchError(f"manifest digest mismatch: wanted {expect_digest}, got {digest}")
    if hdr and hdr != digest:
        raise FetchError(f"Docker-Content-Digest {hdr} does not match body {digest}")
    cache.put_bytes(body)
    mt = json.loads(body).get("mediaType") or r.headers.get("content-type", "").split(";")[0]
    return digest, mt, body


def select_platform(index: dict, platform: str) -> dict:
    os_, _, arch = platform.partition("/")
    arch, _, variant = arch.partition("/")
    cands = []
    for m in index.get("manifests", []):
        ann = m.get("annotations") or {}
        if ann.get("vnd.docker.reference.type") == "attestation-manifest":
            continue
        p = m.get("platform") or {}
        if p.get("os") == "unknown" or p.get("architecture") == "unknown":
            continue
        if p.get("os") == os_ and p.get("architecture") == arch:
            if variant and p.get("variant") not in (variant, None):
                continue
            cands.append(m)
    if not cands:
        avail = [f"{(m.get('platform') or {}).get('os')}/{(m.get('platform') or {}).get('architecture')}"
                 for m in index.get("manifests", [])]
        raise FetchError(f"platform {platform} not in index (available: {avail})")
    # Prefer arm64 v8 / no-variant entry deterministically: first match.
    return cands[0]


def fetch_blob(reg: Registry, cache: Cache, desc: dict, pulled: Pulled, attempts: int = 6):
    digest, size = desc["digest"], desc.get("size")
    if cache.has(digest):
        return
    hexd = digest.split(":", 1)[1]
    part = cache.tmp / (hexd + ".partial")
    regout = cache.tmp / (hexd + ".registry")
    test_cut = os.environ.get("MYD_FETCH_TEST_INTERRUPT")  # e.g. "2" seconds: cut the 1st try
    last = ""
    for attempt in range(1, attempts + 1):
        if attempt > 1:
            have = part.stat().st_size if part.exists() else 0
            print(f"  retry {attempt}/{attempts} {digest[:19]} (resume at {have} bytes): {last}",
                  file=sys.stderr)
            time.sleep(min(2 ** attempt, 10))
        try:
            r = reg.get(f"/v2/{reg.ref.repo}/blobs/{digest}", regout)
            if r.status in (301, 302, 303, 307, 308):
                loc = urljoin(r.url, r.headers["location"])
                pulled.redirect_hosts.add(urlsplit(loc).hostname or "?")
                cut = float(test_cut) if (test_cut and attempt == 1) else None
                # No Authorization header goes to the redirect target.
                r2 = curl(loc, part, resume=part.exists(), max_time=cut,
                          limit_rate="2M" if cut else None)
                pulled.downloaded += r2.size
                if r2.exitcode == 33:
                    part.unlink(missing_ok=True)     # server refused the range: start over
                if r2.exitcode != 0:
                    last = f"curl exit {r2.exitcode} {r2.errormsg} (have {part.stat().st_size if part.exists() else 0} bytes)"
                    continue
                if r2.status not in (200, 206, 416):
                    last = f"CDN {urlsplit(loc).hostname} HTTP {r2.status}"
                    part.unlink(missing_ok=True)
                    continue
            elif r.status == 200:
                pulled.downloaded += r.size
                os.replace(regout, part)
            else:
                last = f"registry HTTP {r.status} {r.errormsg}"
                continue
            cache.put_file(part, digest, size)
            return
        except FetchError as e:
            if isinstance(e, TLSError):
                raise
            last = str(e)
            part.unlink(missing_ok=True)
        finally:
            regout.unlink(missing_ok=True)
    raise FetchError(f"blob {digest} failed after {attempts} attempts: {last}")


def pull(ref_s: str, platform: str = "linux/arm64", cache: Cache | None = None,
         jobs: int = 4) -> Pulled:
    cache = cache or Cache()
    ref = parse_ref(ref_s)
    t0 = time.monotonic()
    before = STATS.bytes
    reg = Registry(ref, cache.tmp)
    top_digest, top_type, body = fetch_manifest(reg, cache, ref.digest or ref.tag, ref.digest)
    doc = json.loads(body)
    if top_type in INDEX_TYPES or "manifests" in doc:
        sel = select_platform(doc, platform)
        mdigest, mtype, mbody = fetch_manifest(reg, cache, sel["digest"], sel["digest"])
        manifest = json.loads(mbody)
        if mtype in INDEX_TYPES:
            raise FetchError("nested index not supported in the PoC")
    elif top_type in MANIFEST_TYPES or "layers" in doc:
        mdigest, manifest = top_digest, doc
    else:
        raise FetchError(f"unsupported manifest type {top_type!r} (schema1?)")
    p = Pulled(ref, top_digest, top_type, mdigest, manifest, {}, platform)
    descs = [manifest["config"], *manifest["layers"]]
    p.total_size = sum(d.get("size", 0) for d in descs)
    with ThreadPoolExecutor(max_workers=jobs) as ex:
        for f in [ex.submit(fetch_blob, reg, cache, d, p) for d in descs]:
            f.result()
    p.config = json.loads(cache.read(manifest["config"]["digest"]))
    cfg_p = f"{p.config.get('os')}/{p.config.get('architecture')}"
    if cfg_p != "/".join(platform.split("/")[:2]):
        raise FetchError(f"config platform {cfg_p} != requested {platform}")
    p.seconds = time.monotonic() - t0
    p.downloaded = STATS.bytes - before
    return p


# --------------------------------------------------------------------------------------------
# Archive writers
# --------------------------------------------------------------------------------------------

def _tar_add_bytes(tf: tarfile.TarFile, name: str, data: bytes):
    ti = tarfile.TarInfo(name)
    ti.size, ti.mtime, ti.mode = len(data), 0, 0o644
    tf.addfile(ti, io.BytesIO(data))


def _tar_add_blob(tf: tarfile.TarFile, name: str, path: Path):
    ti = tarfile.TarInfo(name)
    ti.size, ti.mtime, ti.mode = path.stat().st_size, 0, 0o644
    with path.open("rb") as f:
        tf.addfile(ti, f)


def write_archive(out: Path, cache: Cache, manifest_digest: str, names: list[str],
                  fmt: str = "both", uncompressed: bool = False):
    """Write a single-platform image archive.

    fmt: "oci"    -> oci-layout + index.json + blobs/sha256/*
         "docker" -> manifest.json (docker-archive) + blobs/sha256/*
         "both"   -> one tar containing both (like `docker save` >= 25)
    names: full references, e.g. ["docker.io/library/nginx:1.27.5-alpine"].
    uncompressed: decompress gzip layers (docker-archive only; changes layer digests to diff_ids).
    """
    mbody = cache.read(manifest_digest)
    manifest = json.loads(mbody)
    cfg = manifest["config"]["digest"]
    layers = [d["digest"] for d in manifest["layers"]]
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    with tarfile.open(tmp, "w", format=tarfile.PAX_FORMAT) as tf:
        written = set()

        def blob(d: str):
            if d not in written:
                _tar_add_blob(tf, f"blobs/sha256/{d.split(':')[1]}", cache.path(d))
                written.add(d)

        docker_layers = []
        if fmt in ("docker", "both") and uncompressed:
            config = json.loads(cache.read(cfg))
            for d, diff in zip(layers, config["rootfs"]["diff_ids"], strict=True):
                tpath = cache.tmp / (diff.split(":")[1] + ".tar")
                if not tpath.exists():
                    with gzip.open(cache.path(d), "rb") as src, tpath.open("wb") as dst:
                        shutil.copyfileobj(src, dst, 1 << 20)
                if sha256_file(tpath) != diff:
                    raise FetchError(f"diff_id mismatch for {d}")
                _tar_add_blob(tf, f"blobs/sha256/{diff.split(':')[1]}", tpath)
                tpath.unlink()
                docker_layers.append(diff)
        else:
            docker_layers = layers
        blob(cfg)
        for d in layers if not (fmt in ("docker", "both") and uncompressed) else []:
            blob(d)
        if fmt in ("oci", "both") and not uncompressed:
            blob(manifest_digest)
            _tar_add_bytes(tf, "oci-layout", b'{"imageLayoutVersion": "1.0.0"}')
            descs = []
            for n in names or [None]:
                ann = {}
                if n:
                    ann = {"io.containerd.image.name": n,
                           "org.opencontainers.image.ref.name": n}
                descs.append({"mediaType": manifest.get("mediaType", OCI_MANIFEST),
                              "digest": manifest_digest, "size": len(mbody),
                              **({"annotations": ann} if ann else {})})
            index = {"schemaVersion": 2, "mediaType": OCI_INDEX, "manifests": descs}
            _tar_add_bytes(tf, "index.json", json.dumps(index, indent=1).encode())
        if fmt in ("docker", "both"):
            dm = [{"Config": f"blobs/sha256/{cfg.split(':')[1]}",
                   "RepoTags": [n for n in names if "@" not in n],
                   "Layers": [f"blobs/sha256/{d.split(':')[1]}" for d in docker_layers]}]
            _tar_add_bytes(tf, "manifest.json", json.dumps(dm, indent=1).encode())
    os.replace(tmp, out)
    return out


# --------------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------------

def human(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TiB"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    pp = sub.add_parser("pull")
    pp.add_argument("ref")
    pp.add_argument("--platform", default="linux/arm64")
    pp.add_argument("--out", type=Path, help="write an archive here")
    pp.add_argument("--format", choices=["oci", "docker", "both"], default="both")
    pp.add_argument("--uncompressed", action="store_true")
    pp.add_argument("--name", action="append", help="image name(s) in the archive "
                    "(default: REF without digest)")
    pp.add_argument("--digest-names", action="store_true",
                    help="also name the image NAME@<index digest> and NAME@<platform digest> "
                         "(lets digest-pinned pod specs start without a pull; oci+both only)")
    pp.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    pp.add_argument("--json", action="store_true")
    rp = sub.add_parser("resolve")
    rp.add_argument("ref")
    rp.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    a = ap.parse_args(argv)
    cache = Cache(a.cache)
    try:
        if a.cmd == "resolve":
            ref = parse_ref(a.ref)
            reg = Registry(ref, cache.tmp)
            d, t, body = fetch_manifest(reg, cache, ref.digest or ref.tag, ref.digest)
            doc = json.loads(body)
            print(json.dumps({"ref": str(ref), "digest": d, "mediaType": t,
                              "platforms": [{"platform": m.get("platform"), "digest": m["digest"],
                                             "annotations": m.get("annotations")}
                                            for m in doc.get("manifests", [])]}, indent=1))
            return 0
        p = pull(a.ref, a.platform, cache)
        names = a.name or [p.ref.tagged()]
        if a.digest_names:
            base = names[0].split("@")[0].rsplit(":", 1)[0] if ":" in names[0].split("/")[-1] \
                else names[0].split("@")[0]
            names += [f"{base}@{d}" for d in dict.fromkeys([p.top_digest, p.manifest_digest])]
        if a.out:
            write_archive(a.out, cache, p.manifest_digest, names, a.format, a.uncompressed)
        res = {"ref": str(p.ref), "digest": p.top_digest, "mediaType": p.top_type,
               "platform_manifest": p.manifest_digest, "platform": p.platform,
               "image_size": p.total_size, "downloaded": p.downloaded,
               "seconds": round(p.seconds, 2), "redirect_hosts": sorted(p.redirect_hosts),
               "archive": str(a.out) if a.out else None}
        if a.json:
            print(json.dumps(res))
        else:
            print(f"{p.ref}  {p.top_digest}\n  platform {p.platform} manifest {p.manifest_digest}\n"
                  f"  size {human(p.total_size)}, downloaded {human(p.downloaded)} in {p.seconds:.1f}s"
                  f"; CDN hosts: {', '.join(sorted(p.redirect_hosts)) or '-'}")
        return 0
    except TLSError as e:
        print(f"TLS ERROR: {e}", file=sys.stderr)
        return 3
    except FetchError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
