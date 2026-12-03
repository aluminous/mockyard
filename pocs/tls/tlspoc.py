"""TLS PoC library: environment CA, leaves minted per SNI name, uvicorn HTTPS listener protocol,
and the proxy protocol (CONNECT, then a server-side TLS handshake on the same connection, then
uvicorn's own h11 protocol over the TLS transport). Throwaway code (pocs/README.md)."""

from __future__ import annotations

import asyncio
import base64
import contextvars
import datetime as dt
import ipaddress
import os
import re
import ssl
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from uvicorn.protocols.http.h11_impl import H11Protocol

Report = Callable[[dict[str, Any]], None]

# ------------------------------------------------------------------------------------- CA


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def load_or_create_ca(directory: Path) -> tuple[x509.Certificate, ec.EllipticCurvePrivateKey,
                                                 bool]:
    """``ca.pem`` + ``ca-key.pem`` (0600) in ``directory``: loaded if present, else created.
    Returns (cert, key, created)."""
    cert_p, key_p = directory / "ca.pem", directory / "ca-key.pem"
    if cert_p.exists() and key_p.exists():
        cert = x509.load_pem_x509_certificate(cert_p.read_bytes())
        key = serialization.load_pem_private_key(key_p.read_bytes(), None)
        assert isinstance(key, ec.EllipticCurvePrivateKey)
        return cert, key, False
    directory.mkdir(parents=True, exist_ok=True)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Mockyard"),
                      x509.NameAttribute(NameOID.COMMON_NAME, "Mockyard environment CA (poc)")])
    now = _now()
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(hours=1))
            .not_valid_after(now + dt.timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False,
                                         key_encipherment=False, data_encipherment=False,
                                         key_agreement=False, key_cert_sign=True,
                                         crl_sign=True, encipher_only=False,
                                         decipher_only=False), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
                           critical=False)
            .sign(key, hashes.SHA256()))
    cert_p.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    _write_private(key_p, key.private_bytes(serialization.Encoding.PEM,
                                            serialization.PrivateFormat.PKCS8,
                                            serialization.NoEncryption()))
    return cert, key, True


def _san(name: str) -> x509.GeneralName:
    try:
        return x509.IPAddress(ipaddress.ip_address(name))
    except ValueError:
        return x509.DNSName(name)


def mint_leaf(ca: x509.Certificate, ca_key: ec.EllipticCurvePrivateKey,
              leaf_key: ec.EllipticCurvePrivateKey, names: list[str],
              days: int = 397) -> x509.Certificate:
    """A server leaf for ``names`` (DNS or IP SANs), signed by the CA. Subject CN only when the
    first name fits the 64-character CN limit (SNI names may be longer; the SAN decides)."""
    now = _now()
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0])]
                        if len(names[0]) <= 64 else [])
    ski = ca.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value
    return (x509.CertificateBuilder().subject_name(subject).issuer_name(ca.subject)
            .public_key(leaf_key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(hours=1))
            .not_valid_after(min(now + dt.timedelta(days=days), ca.not_valid_after_utc))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False,
                                         key_encipherment=False, data_encipherment=False,
                                         key_agreement=False, key_cert_sign=False,
                                         crl_sign=False, encipher_only=False,
                                         decipher_only=False), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
                           critical=False)
            .add_extension(x509.SubjectAlternativeName([_san(n) for n in names]),
                           critical=not subject)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(leaf_key.public_key()),
                           critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ski),
                           critical=False)
            .sign(ca_key, hashes.SHA256()))


# ------------------------------------------------------------------------------- contexts

DEFAULT_NAMES = ["localhost", "127.0.0.1", "::1"]
HANDSHAKE_REASONS = {
    "TLSV1_ALERT_UNKNOWN_CA": "the client does not trust the environment CA",
    "SSLV3_ALERT_BAD_CERTIFICATE": "the client rejected the certificate (CA or host name)",
    "SSLV3_ALERT_CERTIFICATE_UNKNOWN": "the client rejected the certificate (CA or host name)",
    "TLSV1_ALERT_DECRYPT_ERROR": "the client rejected the certificate",
    "UNEXPECTED_EOF_WHILE_READING": "the client closed the connection during the handshake",
    "WRONG_VERSION_NUMBER": "not TLS (plain HTTP sent to the HTTPS port?)",
    "HTTP_REQUEST": "plain HTTP sent to the HTTPS port",
}


class LeafCache:
    """One ``SSLContext`` per served name, each holding a leaf minted on first use. The SNI
    callback of every context switches the connection to the context for the SNI name; a
    connection without SNI keeps the context it started with (the default leaf on a listener,
    the CONNECT target's leaf on the proxy). Failed handshakes are reported with the SNI name."""

    def __init__(self, ca_dir: Path, report: Report) -> None:
        t0 = time.perf_counter()
        self.ca, self.ca_key, created = load_or_create_ca(ca_dir)
        self.ca_ms = (time.perf_counter() - t0) * 1000
        self.ca_created = created
        self.report = report
        self._tmp = Path(tempfile.mkdtemp(prefix="mockyard-leaves-"))
        os.chmod(self._tmp, 0o700)
        self.leaf_key = ec.generate_private_key(ec.SECP256R1())  # one key for every leaf
        self._key_path = self._tmp / "leaf-key.pem"
        _write_private(self._key_path, self.leaf_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()))
        self._lock = threading.Lock()
        self._contexts: dict[str, ssl.SSLContext] = {}
        self.mint_ms: dict[str, float] = {}
        self.default = self._make("", DEFAULT_NAMES)

    def close(self) -> None:
        for p in self._tmp.iterdir():
            p.unlink()
        self._tmp.rmdir()

    def _make(self, key: str, names: list[str]) -> ssl.SSLContext:
        t0 = time.perf_counter()
        leaf = mint_leaf(self.ca, self.ca_key, self.leaf_key, names)
        t1 = time.perf_counter()
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.set_alpn_protocols(["http/1.1"])
        # stdlib only loads a certificate chain from a file: write, load, delete.
        fd, path = tempfile.mkstemp(dir=self._tmp, suffix=".pem")
        with os.fdopen(fd, "wb") as f:
            f.write(leaf.public_bytes(serialization.Encoding.PEM))
        try:
            ctx.load_cert_chain(path, self._key_path)
        finally:
            os.unlink(path)
        ctx.sni_callback = self._sni
        ctx.sslobject_class = self._reporting_class()
        ctx.mockyard_name = key or None  # type: ignore[attr-defined]
        ms = (time.perf_counter() - t0) * 1000
        self.mint_ms[key or "<default>"] = ms
        self.report({"event": "mint", "name": key or "<default>", "ms": round(ms, 3),
                     "sign_ms": round((t1 - t0) * 1000, 3)})
        return ctx

    def context(self, name: str | None) -> ssl.SSLContext:
        if not name:
            return self.default
        name = name.lower().rstrip(".")
        with self._lock:
            ctx = self._contexts.get(name)
            if ctx is None:
                ctx = self._contexts[name] = self._make(name, [name])
            return ctx

    def _sni(self, sslobj: ssl.SSLObject, name: str | None, ctx: ssl.SSLContext) -> int | None:
        sslobj.mockyard_sni = name  # type: ignore[attr-defined]
        conn = getattr(sslobj, "mockyard_conn", None)
        if conn is not None:
            conn["sni"] = name
        if not name:
            return None
        try:
            new = self.context(name)
        except Exception as exc:  # a name that cannot go into a certificate: keep the default
            self.report({"event": "mint_failed", "name": name, "error": repr(exc)})
            return None
        if new is not ctx:
            sslobj.context = new
        return None

    def _reporting_class(self) -> type[ssl.SSLObject]:
        report = self.report

        class Reporting(ssl.SSLObject):
            """Links each SSLObject to the connection that is starting TLS (``CONN``, set
            around ``loop.start_tls``; asyncio creates the SSLObject synchronously inside it),
            so the SNI callback can record the name where the connection sees it. Also reports
            alerts raised in ``do_handshake`` when no connection is linked (the comparison
            listener where uvicorn does TLS itself)."""

            @classmethod
            def _create(cls, *a: Any, **kw: Any) -> Any:
                obj = super()._create(*a, **kw)
                obj.mockyard_conn = CONN.get(None)
                return obj

            def do_handshake(self) -> None:
                try:
                    super().do_handshake()
                except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
                    raise
                except ssl.SSLError as exc:
                    if getattr(self, "mockyard_conn", None) is None:
                        report({"event": "handshake_failed", "listener": "uvicorn-ssl",
                                "sni": getattr(self, "mockyard_sni", None),
                                "reason": handshake_reason(exc)})
                    raise

        return Reporting


CONN: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("mockyard_conn")


def handshake_reason(exc: BaseException) -> str:
    if isinstance(exc, ssl.SSLError) and exc.reason:
        return HANDSHAKE_REASONS.get(str(exc.reason), f"TLS handshake failed: {exc.reason}")
    if isinstance(exc, (ConnectionResetError, BrokenPipeError, EOFError)):
        return ("the client closed the connection during the handshake (Node and Java do this "
                "when they do not trust the CA)")
    if isinstance(exc, TimeoutError):
        return "the client did not complete the handshake in time"
    return f"TLS handshake failed: {type(exc).__name__}: {exc}"


# ------------------------------------------------------------------------------ protocols

TLS_KEY = "mockyard.tls"
PROXY_KEY = "mockyard.proxy"


def _tls_info(transport: Any) -> dict[str, Any] | None:
    sslobj = transport.get_extra_info("ssl_object")
    if sslobj is None:
        return None
    return {"sni": getattr(sslobj, "mockyard_sni", None), "version": sslobj.version(),
            "alpn": sslobj.selected_alpn_protocol(), "cipher": sslobj.cipher()[0]}


class _ScopeExtras(H11Protocol):  # type: ignore[misc]
    """uvicorn's h11 protocol, adding the connection's TLS facts (and proxy facts) to every
    HTTP scope. The only uvicorn internals used: ``H11Protocol`` itself, its ``app``
    attribute, and ``connection_made`` setting ``scheme`` from the transport."""

    extras: dict[str, Any]

    def connection_made(self, transport: Any) -> None:
        super().connection_made(transport)
        if not hasattr(self, "_inner_app"):
            self._inner_app = self.app
        extras = {TLS_KEY: _tls_info(transport), **getattr(self, "extras", {})}
        inner = self._inner_app

        async def app(scope: Any, receive: Any, send: Any) -> None:
            if scope.get("type") == "http":
                scope = {**scope, **extras}
            await inner(scope, receive, send)

        self.app = app


def uvicorn_ssl_protocol() -> type:
    """For the comparison listener: uvicorn does TLS (``config.ssl``)."""

    class UvicornSSLProtocol(_ScopeExtras):
        pass

    return UvicornSSLProtocol


class _TLSFront(_ScopeExtras):
    """TLS started by the protocol itself with ``loop.start_tls`` (not by uvicorn's
    ``create_server(ssl=...)``): every failed handshake, alert or reset, surfaces here as an
    exception with the connection's facts; and ``ssl_shutdown_timeout`` bounds how long a
    closing connection waits for the peer's close_notify (uvicorn's path waits 30 s, which
    holds graceful shutdown on any idle keep-alive client)."""

    cache: LeafCache
    report: Report
    listener = "?"
    handshake_timeout = 10.0
    shutdown_timeout = 1.0

    def __init__(self, *a: Any, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self._mode = "head"
        self._pending = b""

    def data_received(self, data: bytes) -> None:
        if self._mode == "http":
            super().data_received(data)
        elif self._mode == "handshake":  # decrypted bytes that arrive before start_tls returns
            self._pending += data
        else:
            self.head_received(data)

    def head_received(self, data: bytes) -> None:
        raise NotImplementedError

    def begin_tls(self, leaf_name: str | None, target: str | None = None) -> None:
        self._mode = "handshake"
        self._tls_task = asyncio.ensure_future(self._start_tls(leaf_name, target))

    async def _start_tls(self, leaf_name: str | None, target: str | None) -> None:
        raw = self.transport
        loop = asyncio.get_running_loop()
        conn: dict[str, Any] = {"sni": None}
        token = CONN.set(conn)
        try:
            ctx = self.cache.context(leaf_name)
            tls = await loop.start_tls(raw, self, ctx, server_side=True,
                                       ssl_handshake_timeout=self.handshake_timeout,
                                       ssl_shutdown_timeout=self.shutdown_timeout)
        except Exception as exc:
            self.report({"event": "handshake_failed", "listener": self.listener,
                         "sni": conn["sni"], "target": target,
                         "client": (self.client or ("?",))[0], "reason": handshake_reason(exc),
                         "error": f"{type(exc).__name__}: {exc}"})
            self.connections.discard(self)
            raw.close()
            return
        finally:
            CONN.reset(token)
        if tls is None or raw.is_closing():
            self.connections.discard(self)
            return
        self._mode = "http"
        self.connection_made(tls)
        if self._pending:
            self.report({"event": "early_data_replayed", "bytes": len(self._pending)})
            pending, self._pending = self._pending, b""
            super().data_received(pending)

    def shutdown(self) -> None:
        if self._mode == "http":
            super().shutdown()
        else:  # mid-head or mid-handshake: nothing to finish
            self.connections.discard(self)
            self.transport.close()

    def connection_lost(self, exc: Exception | None) -> None:
        super().connection_lost(exc)
        self.connections.discard(self)


def https_protocol(cache: LeafCache, report: Report) -> type:
    """A component's HTTPS port: TLS from the first byte, default leaf unless SNI names one."""

    class HTTPSProtocol(_TLSFront):
        listener = "https"

        def connection_made(self, transport: Any) -> None:
            super().connection_made(transport)
            if self._mode == "head":
                self.begin_tls(None)

        def head_received(self, data: bytes) -> None:  # cannot happen: reading is paused
            self._pending += data

    HTTPSProtocol.cache, HTTPSProtocol.report = cache, staticmethod(report)
    return HTTPSProtocol


def proxy_protocol(cache: LeafCache, report: Report) -> type:
    """The proxy port's protocol. The first request head on a connection decides:

    - ``CONNECT host:port``: answer 200, then (unless port 80) a server-side TLS handshake on the
      same connection with ``loop.start_tls`` and the leaf for ``host``; then this same object
      becomes uvicorn's h11 protocol on the TLS transport (``connection_made`` again), so
      keep-alive, flow control and graceful shutdown are uvicorn's.
    - anything else: plain HTTP straight into h11 (absolute-form targets are rewritten by
      ``absolute_form`` around the app).
    """

    class ProxyProtocol(_TLSFront):
        listener = "proxy"

        def __init__(self, *a: Any, **kw: Any) -> None:
            super().__init__(*a, **kw)
            self._head = b""
            self.extras = {PROXY_KEY: {"connect": None}}

        def head_received(self, data: bytes) -> None:
            self._head += data
            end = self._head.find(b"\r\n\r\n")
            if end < 0:
                if len(self._head) > 65536:
                    self.transport.close()
                return
            if not self._head.startswith(b"CONNECT "):
                self._mode = "http"
                head, self._head = self._head, b""
                _ScopeExtras.data_received(self, head)
                return
            line = self._head.split(b"\r\n", 1)[0].decode("latin-1")
            rest = self._head[end + 4:]
            self._head = b""
            target = line.split()[1] if len(line.split()) >= 2 else ""
            parts = urlsplit(f"//{target}")
            host, port = parts.hostname or "", parts.port or 443
            if not host:
                self.transport.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n"
                                     b"Connection: close\r\n\r\n")
                self.transport.close()
                return
            self.extras = {PROXY_KEY: {"connect": f"{host}:{port}"}}
            report({"event": "connect", "target": f"{host}:{port}"})
            self.transport.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            if port == 80:  # a tunnel for plain HTTP
                self._mode = "http"
                self.connection_made(self.transport)
                if rest:
                    _ScopeExtras.data_received(self, rest)
                return
            self.begin_tls(host, f"{host}:{port}")

    ProxyProtocol.cache, ProxyProtocol.report = cache, staticmethod(report)
    return ProxyProtocol


def absolute_form(app: Any) -> Any:
    """ASGI middleware for the proxy port: a request in absolute form (``GET http://host/p``)
    is rewritten to origin form; the URL's host replaces the Host header (RFC 9112 3.2.2) and
    its scheme becomes the scope's scheme."""

    async def wrapped(scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") == "http":
            path = scope.get("path", "")
            if path.startswith(("http://", "https://")):
                raw = scope.get("raw_path") or path.encode()
                u = urlsplit(raw.decode("latin-1"))
                headers = [(k, v) for k, v in scope["headers"] if k != b"host"]
                headers.append((b"host", u.netloc.encode("latin-1")))
                from urllib.parse import unquote

                scope = {**scope, "scheme": u.scheme, "path": unquote(u.path or "/"),
                         "raw_path": (u.path or "/").encode("latin-1"),
                         # uvicorn already split the target at "?": the query is in place
                         "query_string": scope.get("query_string", b""),
                         "headers": headers,
                         PROXY_KEY: {**(scope.get(PROXY_KEY) or {}),
                                     "absolute": f"{u.scheme}://{u.netloc}"}}
            elif scope.get("method") == "CONNECT":
                await send({"type": "http.response.start", "status": 405,
                            "headers": [(b"content-length", b"0")]})
                await send({"type": "http.response.body", "body": b""})
                return
        await app(scope, receive, send)

    return wrapped


# ---------------------------------------------------------------------------------- trust

LINUX_BUNDLES = ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt",
                 "/etc/ssl/ca-bundle.pem", "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem",
                 "/etc/ssl/cert.pem")
REPLACING_VARS = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE")


def pem_certs(data: bytes) -> list[x509.Certificate]:
    return x509.load_pem_x509_certificates(data)


_PEM = re.compile(rb"-----BEGIN CERTIFICATE-----[A-Za-z0-9+/=\s]+?-----END CERTIFICATE-----")


def pem_blocks(data: bytes) -> list[bytes]:
    """PEM certificate blocks as text, not parsed: a system bundle may hold certificates that
    cryptography warns about or will refuse (macOS /etc/ssl/cert.pem has one with a negative
    serial number), and they are not ours to judge."""
    return [m.group(0) for m in _PEM.finditer(data)]


def base_trust(env: dict[str, str]) -> tuple[Path | None, str]:
    """The file the application's environment already trusts: the first of the variables that
    replace a store, else this machine's default roots (OpenSSL default cafile: on macOS
    /etc/ssl/cert.pem, on Linux the distribution bundle), else certifi."""
    for var in REPLACING_VARS:
        v = env.get(var)
        if v and Path(v).is_file():
            return Path(v), f"${var}"
    cafile = ssl.get_default_verify_paths().cafile
    if cafile and Path(cafile).is_file():
        return Path(cafile), "OpenSSL default cafile"
    for b in LINUX_BUNDLES:
        if Path(b).is_file():
            return Path(b), "distribution bundle"
    try:
        import certifi

        return Path(certifi.where()), "certifi"
    except ImportError:
        return None, "none"


def write_bundle(out: Path, base: Path | None, extra: list[x509.Certificate]) -> int:
    """base + extra, de-duplicated by DER (so a base that is an earlier bundle stays stable)."""
    blocks = pem_blocks(base.read_bytes()) if base else []
    blocks += [c.public_bytes(serialization.Encoding.PEM) for c in extra]
    seen, parts = set(), []
    for b in blocks:
        der = base64.b64decode(b"".join(b.strip().split(b"\n")[1:-1]))
        if der not in seen:
            seen.add(der)
            parts.append(b.strip() + b"\n")
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_bytes(b"".join(parts))
    os.replace(tmp, out)
    return len(parts)
