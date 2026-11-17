"""Fetcher checks for `mockyard doctor`: curl, TLS interception, CA export, reachability.

TLS interception detection does not know any vendor. It asks one question: does the chain a
well-known host presents verify against the public CA set (Mozilla's, as shipped in
`certifi`), read with Python's own TLS stack (which ignores the OS trust store)? If the system
curl accepts the chain but the public set does not, something between this machine and the
internet re-signs TLS with a private CA, and that CA must be in the OS trust store; doctor
then exports it (the OS store's certificates that are not public roots) to a PEM file.
"""

from __future__ import annotations

import base64
import json
import os
import platform as pyplatform
import re
import socket
import ssl
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urljoin, urlsplit

from mockyard.core.runner import CommandRunner
from mockyard.fetch.curl import Curl, CurlResponse, display_url, origin
from mockyard.fetch.errors import FetchError
from mockyard.fetch.fetcher import Fetcher
from mockyard.fetch.lock import Lock
from mockyard.fetch.oci import RegistryClient, parse_reference

Level = Literal["ok", "warn", "fail"]
PROBE_HOST = "registry-1.docker.io"
LINUX_BUNDLES = (
    "/etc/ssl/certs/ca-certificates.crt",  # Debian, Ubuntu, Alpine
    "/etc/pki/tls/certs/ca-bundle.crt",  # Fedora, RHEL
    "/etc/ssl/ca-bundle.pem",  # openSUSE
    "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem",
    "/etc/ssl/cert.pem",
)
MAC_KEYCHAINS = ("/Library/Keychains/System.keychain",)
PROXY_VARS = ("https_proxy", "HTTPS_PROXY", "http_proxy", "ALL_PROXY", "all_proxy",
              "NO_PROXY", "no_proxy")


@dataclass
class Check:
    """Same shape as `mockyard.cluster.status.Check` (name, level, detail)."""

    name: str
    level: Level
    detail: str = ""
    data: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.level != "fail"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------------- curl


def curl_backend(version_text: str) -> dict[str, str]:
    """Parse `curl -V`: version, TLS backend in use, and the alternative backends."""
    first = version_text.splitlines()[0] if version_text else ""
    m = re.match(r"curl (\S+)", first)
    info = {"version": m.group(1) if m else "?", "tls": "?", "alternatives": ""}
    libs = first.split()[2:]
    tls_names = ("OpenSSL", "LibreSSL", "BoringSSL", "SecureTransport", "GnuTLS", "mbedTLS",
                 "wolfSSL", "Schannel", "rustls", "NSS", "AWS-LC", "quictls")
    used, alt = [], []
    for lib in libs:
        name = lib.strip("()").split("/", 1)[0]
        if any(name.startswith(t) for t in tls_names):
            # In a multi-TLS build the backends in parentheses are not the default.
            (alt if lib.startswith("(") else used).append(lib.strip("()"))
    info["tls"] = ", ".join(used) or "?"
    info["alternatives"] = ", ".join(alt)
    return info


def mask_proxy(value: str) -> str:
    p = urlsplit(value if "://" in value else f"http://{value}")
    if p.username or p.password:
        netloc = f"***@{p.hostname}" + (f":{p.port}" if p.port else "")
        return value.replace(p.netloc, netloc)
    return value


def check_curl(curl: Curl) -> Check:
    try:
        text = curl.version()
    except FetchError as e:
        return Check("curl", "fail", e.message)
    if not text.strip():
        return Check("curl", "fail", "the system `curl` is missing",
                     {"hint": "install curl: it is the only network client the fetcher uses"})
    info = curl_backend(text)
    source = trust_source_description(info)
    proxies = {k: mask_proxy(v) for k in PROXY_VARS if (v := os.environ.get(k))}
    detail = f"curl {info['version']}, TLS {info['tls']}; trust: {source}"
    if proxies:
        detail += "; proxy env: " + ", ".join(f"{k}={v}" for k, v in proxies.items())
    return Check("curl", "ok", detail, {**info, "trust": source, "proxy": proxies})


def trust_source_description(info: dict[str, str]) -> str:
    for var in ("CURL_CA_BUNDLE", "SSL_CERT_FILE"):
        if os.environ.get(var):
            return f"{var}={os.environ[var]}"
    if pyplatform.system() == "Darwin":
        return ("macOS: /etc/ssl/cert.pem, falling back to the keychain trust settings "
                "(System keychain CAs are trusted)")
    for b in LINUX_BUNDLES:
        if Path(b).is_file():
            return f"system bundle {b}"
    return "curl's built-in default"


# ------------------------------------------------------------------------ TLS interception


def _public_context() -> ssl.SSLContext | None:
    try:
        import certifi  # transitive dependency of httpx
    except ImportError:
        return None
    return ssl.create_default_context(cafile=certifi.where())


def _proxy_for(host: str) -> str | None:
    no_proxy = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    for entry in (e.strip().lstrip(".") for e in no_proxy.split(",")):
        if entry and (entry == "*" or host == entry or host.endswith("." + entry)):
            return None
    return (os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY")
            or os.environ.get("ALL_PROXY") or os.environ.get("all_proxy"))


def _connect(host: str, port: int, timeout: float) -> socket.socket:
    proxy = _proxy_for(host)
    if not proxy:
        return socket.create_connection((host, port), timeout=timeout)
    p = urlsplit(proxy if "://" in proxy else f"http://{proxy}")
    sock = socket.create_connection((p.hostname or "", p.port or 8080), timeout=timeout)
    req = f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n"
    if p.username:
        cred = f"{unquote(p.username)}:{unquote(p.password or '')}".encode()
        req += f"Proxy-Authorization: Basic {base64.b64encode(cred).decode()}\r\n"
    sock.sendall((req + "\r\n").encode())
    reply = b""
    while b"\r\n\r\n" not in reply and len(reply) < 65536:
        chunk = sock.recv(4096)
        if not chunk:
            break
        reply += chunk
    status = reply.split(b"\r\n", 1)[0]
    if b" 200" not in status:
        sock.close()
        raise OSError(f"proxy CONNECT failed: {status.decode(errors='replace')}")
    return sock


def verify_public(host: str, port: int = 443, *, ca_extra: Path | None = None,
                  timeout: float = 15.0) -> tuple[bool | None, str]:
    """Does the chain `host` presents verify against the public roots (plus `ca_extra`)?
    Returns (verdict or None when it could not be tested, detail)."""
    ctx = _public_context()
    if ctx is None:
        return None, "certifi is not installed; public-root comparison skipped"
    if ca_extra:
        ctx.load_verify_locations(cafile=str(ca_extra))
    try:
        with _connect(host, port, timeout) as raw, ctx.wrap_socket(raw, server_hostname=host):
            return True, "chain verifies against the public CA set"
    except ssl.SSLCertVerificationError as e:
        return False, e.verify_message or str(e)
    except (OSError, ssl.SSLError) as e:
        return None, f"could not connect: {e}"


@dataclass
class TLSReport:
    host: str
    curl_ok: bool
    curl_error: str
    chain: list[dict[str, str]]
    public_ok: bool | None
    public_detail: str

    @property
    def intercepted(self) -> bool:
        return self.public_ok is False

    @property
    def issuer(self) -> str:
        return self.chain[-1]["issuer"] if self.chain else ""


def probe_tls(curl: Curl, host: str = PROBE_HOST, port: int = 443) -> TLSReport:
    with tempfile.TemporaryDirectory() as d:
        resp: CurlResponse = curl.get(f"https://{host}:{port}/v2/", Path(d) / "body", head=True)
    curl_ok = resp.exitcode == 0
    certs, _err = curl.peer_certificates(f"https://{host}:{port}/")
    public_ok, detail = verify_public(host, port)
    return TLSReport(host, curl_ok, "" if curl_ok else f"curl exit {resp.exitcode}: "
                     f"{resp.errormsg}", [{"subject": c.subject, "issuer": c.issuer}
                                          for c in certs], public_ok, detail)


def check_tls(curl: Curl, host: str = PROBE_HOST) -> tuple[Check, TLSReport | None]:
    try:
        r = probe_tls(curl, host)
    except FetchError as e:
        return Check("tls", "fail", e.message), None
    data = {"host": r.host, "issuer": r.issuer, "chain": r.chain, "public": r.public_ok,
            "intercepted": r.intercepted}
    if r.intercepted and r.curl_ok:
        return Check("tls", "warn",
                     f"TLS interception on the path to {host}: the chain is issued by "
                     f"{r.issuer!r}, which is not a public CA, but the system curl trusts it "
                     "(corporate CA in the OS trust store); `mockyard doctor --export-ca` "
                     "writes it to a PEM file for tools that do not read the OS store", data), r
    if r.intercepted and not r.curl_ok:
        return Check("tls", "fail",
                     f"TLS interception on the path to {host} by {r.issuer!r} and the system "
                     f"curl does not trust it ({r.curl_error}); install that CA into the OS "
                     "trust store (macOS: System keychain, Always Trust; Linux: "
                     "update-ca-certificates)", data), r
    if not r.curl_ok:
        return Check("tls", "fail", f"curl cannot reach {host}: {r.curl_error}", data), r
    if r.public_ok is None:
        return Check("tls", "ok", f"{host} reachable with curl; interception check skipped: "
                     f"{r.public_detail}", data), r
    return Check("tls", "ok", f"no interception: {host} presents a public chain (issuer "
                 f"{r.issuer!r})", data), r


# ----------------------------------------------------------------------------- CA export

_PEM_RE = re.compile(r"-----BEGIN CERTIFICATE-----[A-Za-z0-9+/=\s]+?-----END CERTIFICATE-----")


def _pem_blocks(text: str) -> list[str]:
    return [m.group(0).strip() for m in _PEM_RE.finditer(text)]


def _der(pem: str) -> bytes:
    body = "".join(pem.strip().splitlines()[1:-1])
    return base64.b64decode(body)


def os_trust_store_pems(runner: CommandRunner | None = None) -> list[str]:
    runner = runner or CommandRunner()
    pems: list[str] = []
    if pyplatform.system() == "Darwin":
        keychains = [k for k in MAC_KEYCHAINS if Path(k).exists()]
        login = Path.home() / "Library/Keychains/login.keychain-db"
        if login.exists():
            keychains.append(str(login))
        for k in keychains:
            res = runner.run(["security", "find-certificate", "-a", "-p", k], check=False,
                             timeout=60)
            pems += _pem_blocks(res.stdout)
    else:
        for b in LINUX_BUNDLES:
            if Path(b).is_file():
                pems += _pem_blocks(Path(b).read_text(errors="replace"))
                break
    return pems


def public_pems() -> list[str]:
    try:
        import certifi
    except ImportError:
        return []
    return _pem_blocks(Path(certifi.where()).read_text())


def is_ca(pem: str, runner: CommandRunner | None = None) -> bool:
    """basicConstraints CA:TRUE, read with `openssl x509` (True when openssl is missing)."""
    runner = runner or CommandRunner()
    if not runner.which("openssl"):
        return True
    res = runner.run(["openssl", "x509", "-noout", "-text"], input=pem + "\n", check=False,
                     timeout=30)
    return res.returncode != 0 or "CA:TRUE" in res.stdout


def export_private_cas(dest: Path, *, host: str = PROBE_HOST,
                       runner: CommandRunner | None = None) -> dict[str, Any]:
    """Write the OS trust store's non-public CA certificates to `dest` and check that they
    make `host` verify. Returns {"path", "count", "verifies", "detail"}."""
    public = {_der(p) for p in public_pems()}
    private, seen = [], set()
    for pem in os_trust_store_pems(runner):
        try:
            der = _der(pem)
        except ValueError:
            continue
        if der not in public and der not in seen and is_ca(pem, runner):
            seen.add(der)
            private.append(pem)
    if not private:
        raise FetchError("no private CA found in the OS trust store",
                         hint="ask IT for the TLS-inspection root CA and install it first")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("\n".join(private) + "\n")
    verifies, detail = verify_public(host, ca_extra=dest)
    return {"path": str(dest), "count": len(private), "verifies": verifies, "detail": detail}


# --------------------------------------------------------------------------- reachability


def hosts_for_lock(lock: Lock, client: RegistryClient, platform: str) -> dict[str, dict[str, Any]]:
    """Every host a lock's artifacts come from, including token realms and the CDN hosts that
    blob and file downloads redirect to. Probes with a small request per image/file host."""
    hosts: dict[str, dict[str, Any]] = {}

    def note(host: str, role: str, ok: bool, detail: str = "") -> None:
        h = hosts.setdefault(host, {"roles": set(), "ok": True, "detail": ""})
        h["roles"].add(role)
        if not ok:
            h["ok"], h["detail"] = False, detail

    fetcher = client.fetcher
    seen_registries: set[str] = set()
    for img in lock.images:
        ref = parse_reference(img.pinned_ref)
        endpoint = client.endpoint_host(ref)
        if endpoint in seen_registries:
            continue
        seen_registries.add(endpoint)
        try:
            base = client._endpoint(ref)[0]
            v2 = fetcher.request(f"{base}/v2/", what=f"{endpoint} /v2/")
            note(endpoint, "registry", v2.status in (200, 401), f"HTTP {v2.status}")
            realm = re.search(r'realm="([^"]+)"', v2.headers.get("www-authenticate", ""))
            if realm:
                note(urlsplit(realm.group(1)).hostname or "?", "token", True)
            md = img.platforms.get(platform) or img.digest
            if not md:  # not pinned yet: resolve the tag (small request) to find a blob
                md = client.resolve(ref).platforms.get(platform)
            if md:
                _, _, body = client.get_manifest(ref, md, md)
                doc = json.loads(body)
                cfg = (doc.get("config") or {}).get("digest")
                if cfg:
                    for host in _redirect_hosts(fetcher, client.blob_url(ref, cfg),
                                                client._auth(ref)):
                        note(host, f"blob CDN for {endpoint}", True)
        except FetchError as e:
            note(endpoint, "registry", False, e.message.splitlines()[0])
    for f in lock.files:
        host = urlsplit(f.url).hostname or "?"
        if any(host == h and "file" in " ".join(v["roles"]) for h, v in hosts.items()):
            continue
        try:
            for i, h in enumerate(_redirect_hosts(fetcher, f.url, None, include_first=True)):
                note(h, "file download" if i == 0 else f"redirect for {host}", True)
        except FetchError as e:
            note(host, "file download", False, e.message.splitlines()[0])
    for g in lock.git:
        host = git_source_host(g.source)
        if host is not None:  # not probed: `git ls-remote <source>` checks it with credentials
            note(host, "git source", True)
    return {k: {**v, "roles": sorted(v["roles"])} for k, v in sorted(hosts.items())}


def git_source_host(source: str) -> str | None:
    """The host of a remote git source (URL or scp-like `[user@]host:path`); None for a
    local path or a `file://` URL."""
    from mockyard.ghes.config import is_remote_source

    if not is_remote_source(source):
        return None
    if "://" in source:
        parts = urlsplit(source)
        return None if parts.scheme == "file" else parts.hostname
    return source.split(":", 1)[0].rsplit("@", 1)[-1] or None


def _redirect_hosts(fetcher: Fetcher, url: str, credentials: Any,
                    include_first: bool = False) -> list[str]:
    """Hosts of a URL's redirect chain, read with 1-byte requests (manual redirects)."""
    hosts = [urlsplit(url).hostname or "?"] if include_first else []
    current, home = url, origin(url)
    with tempfile.TemporaryDirectory() as d:
        for _ in range(8):
            headers: dict[str, str] = {"Range": "bytes=0-0"}
            user = None
            if credentials is not None and origin(current) == home:
                extra, user = credentials.apply(current)
                headers.update(extra)
            resp = fetcher.curl.get(current, Path(d) / "b", headers=headers, user=user,
                                    max_time=30)
            if resp.status == 401 and credentials is not None and credentials.challenge(resp):
                continue
            if resp.exitcode != 0 and not resp.is_redirect:
                raise FetchError(f"{display_url(current)}: curl exit {resp.exitcode}: "
                                 f"{resp.errormsg}")
            if not resp.is_redirect:
                break
            current = urljoin(current, resp.headers["location"])
            hosts.append(urlsplit(current).hostname or "?")
    return hosts


def check_reachability(lock: Lock, client: RegistryClient, platform: str) -> Check:
    hosts = hosts_for_lock(lock, client, platform)
    bad = {h: v for h, v in hosts.items() if not v["ok"]}
    detail = "hosts to allowlist: " + ", ".join(hosts)
    if bad:
        detail = "unreachable: " + "; ".join(f"{h} ({v['detail']})" for h, v in bad.items()) \
            + "; " + detail
    return Check("reachability", "fail" if bad else "ok", detail, {"hosts": hosts})


def run_fetch_doctor(curl: Curl, *, lock: Lock | None = None,
                     client: RegistryClient | None = None, platform: str = "linux/arm64",
                     export_ca: Path | None = None) -> list[Check]:
    checks = [check_curl(curl)]
    tls, report = check_tls(curl)
    checks.append(tls)
    if export_ca is not None and report is not None and report.intercepted:
        try:
            res = export_private_cas(export_ca)
            level: Level = "ok" if res["verifies"] else "warn"
            checks.append(Check("ca-export", level,
                                f"wrote {res['count']} private CA(s) to {res['path']}; "
                                f"{'verifies' if res['verifies'] else 'does NOT verify'} "
                                f"{PROBE_HOST}", res))
        except FetchError as e:
            checks.append(Check("ca-export", "fail", e.message, {"hint": e.hint}))
    elif export_ca is not None:
        checks.append(Check("ca-export", "ok", "no interception detected: nothing to export"))
    if lock is not None and client is not None:
        checks.append(check_reachability(lock, client, platform))
    return checks


__all__ = ["Check", "check_curl", "check_reachability", "check_tls", "export_private_cas",
           "hosts_for_lock", "run_fetch_doctor"]

