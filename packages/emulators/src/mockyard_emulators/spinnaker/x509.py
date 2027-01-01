"""Gate's x509 API port for the Spinnaker emulator: test certificates and the TLS listener.

Upstream (Gate 1.21.0, kork 7.99.1): with ``server.ssl.enabled`` and ``default.apiPort``, kork's
``TomcatConfiguration`` adds an HTTPS connector on the API port whose SSL settings are the main
connector's with ``clientAuth = NEED`` (``DefaultTomcatConnectorCustomizer
.copySslConfigurationWithClientAuth``) and protocols ``TLSv1.2, TLSv1.1``
(``TomcatConfigurationProperties.tlsVersions``): a client without a certificate signed by the
trusted CA fails in the TLS handshake and never reaches Gate. ``gate-x509``'s
``X509AuthenticationUserDetailsService`` then maps the certificate to the user (the RFC 822
e-mail subject alternative name, else the subject's CN) and, with ``x509.role-oid``, adds the
roles in that certificate extension (``OidRolesExtractor``: a DER string, one role per line).

Certificates come from the ``openssl`` CLI on the host (the emulator image has none, and the
project has no X.509 library): ``mockyard spinnaker x509 init`` writes a test CA and the server
certificate into ``config/spinnaker/x509/``; ``mockyard spinnaker x509 issue`` signs client
certificates for named users with that CA. The emulator only loads PEM files.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
from collections.abc import Callable, Generator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mockyard_emulators.core.errors import MockyardError

CA_CERT = "ca.pem"
CA_KEY = "ca-key.pem"
SERVER_CERT = "server.pem"
SERVER_KEY = "server-key.pem"
DEFAULT_ROLE_OID = "1.2.840.10070.8.1"
"""The OID Spinnaker's x509 documentation uses for roles (any OID works: ``x509.role_oid``)."""
DEFAULT_SANS = ("localhost", "127.0.0.1", "gate", "spinnaker", "gate.mockyard-system",
                "gate.mockyard-system.svc", "gate.mockyard-system.svc.cluster.local",
                "spinnaker.mockyard-system.svc.cluster.local")
HOST_ENV = "MOCKYARD_SPINNAKER_X509_HOST"
"""Where the API port binds when ``x509.host`` is not set (the hub Pod sets ``0.0.0.0``)."""


class X509Error(MockyardError):
    pass


# ------------------------------------------------------------------------------ openssl


def _openssl(args: Sequence[str], cwd: Path) -> None:
    exe = shutil.which("openssl")
    if exe is None:
        raise X509Error("openssl is not on PATH (needed to create test certificates)")
    res = subprocess.run([exe, *args], cwd=cwd, capture_output=True, text=True, check=False,
                         timeout=60)
    if res.returncode != 0:
        raise X509Error(f"openssl {' '.join(args[:2])} failed: {res.stderr.strip()[-800:]}")


def _der_utf8(text: str) -> str:
    """DER of a UTF8String (what ``OidRolesExtractor`` reads), as hex for ``DER:``."""
    data = text.encode()
    n = len(data)
    length = bytes([n]) if n < 0x80 else (
        bytes([0x80 | ((n.bit_length() + 7) // 8)]) + n.to_bytes((n.bit_length() + 7) // 8,
                                                                  "big"))
    return (b"\x0c" + length + data).hex()


_KEY_IDS = "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n"
"""Python 3.13's default verification (``VERIFY_X509_STRICT``) wants both key identifiers."""


def _san_line(names: Sequence[str]) -> str:
    out = []
    for n in names:
        kind = "IP" if n.replace(".", "").isdigit() or ":" in n else "DNS"
        out.append(f"{kind}:{n}")
    return ",".join(out)


def init_ca(directory: Path, *, sans: Sequence[str] = (), days: int = 3650,
            force: bool = False) -> dict[str, Path]:
    """A test CA plus the API port's server certificate (``ca.pem``, ``ca-key.pem``,
    ``server.pem``, ``server-key.pem``); existing files are kept unless ``force``."""
    directory.mkdir(parents=True, exist_ok=True)
    paths = {name: directory / name for name in (CA_CERT, CA_KEY, SERVER_CERT, SERVER_KEY)}
    if all(p.exists() for p in paths.values()) and not force:
        return paths
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        (work / "ca.ext").write_text(
            "basicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign,cRLSign\n"
            "subjectKeyIdentifier=hash\n")
        _openssl(["req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                  "-nodes", "-keyout", "ca-key.pem", "-out", "ca.pem", "-days", str(days),
                  "-subj", "/O=Mockyard/CN=Mockyard test CA (Spinnaker Gate x509)",
                  "-addext", "basicConstraints=critical,CA:TRUE",
                  "-addext", "keyUsage=critical,keyCertSign,cRLSign"], work)
        names = list(dict.fromkeys([*DEFAULT_SANS, *sans]))
        (work / "server.ext").write_text(
            "basicConstraints=CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\n"
            f"extendedKeyUsage=serverAuth\nsubjectAltName={_san_line(names)}\n{_KEY_IDS}")
        _openssl(["req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                  "-keyout", "server-key.pem", "-out", "server.csr", "-subj", "/CN=gate"], work)
        _sign(work, "server", days)
        for name in paths:
            shutil.copyfile(work / name, paths[name])
    os.chmod(paths[CA_KEY], 0o600)
    os.chmod(paths[SERVER_KEY], 0o600)
    return paths


def _sign(work: Path, stem: str, days: int) -> None:
    serial = int.from_bytes(os.urandom(12), "big")
    _openssl(["x509", "-req", "-in", f"{stem}.csr", "-CA", "ca.pem", "-CAkey", "ca-key.pem",
              "-set_serial", str(serial), "-days", str(days), "-out", f"{stem}.pem",
              "-extfile", f"{stem}.ext"], work)


@dataclass(frozen=True)
class ClientCert:
    cert: Path
    key: Path
    ca: Path

    def ssl_context(self) -> ssl.SSLContext:
        ctx = ssl.create_default_context(cafile=str(self.ca))
        ctx.load_cert_chain(str(self.cert), str(self.key))
        return ctx


def issue(ca_dir: Path, user: str, out_dir: Path, *, roles: Sequence[str] = (),
          role_oid: str = DEFAULT_ROLE_OID, cn: str | None = None, days: int = 825,
          email: bool | None = None) -> ClientCert:
    """A client certificate for ``user`` signed by the CA in ``ca_dir``: ``<user>.pem``,
    ``<user>-key.pem`` and ``ca.pem`` in ``out_dir``. The identity is where Gate looks first:
    an RFC 822 subject alternative name when ``user`` looks like an e-mail address (or
    ``email=True``), else only the subject CN. ``roles`` go into the ``role_oid`` extension."""
    ca, ca_key = ca_dir / CA_CERT, ca_dir / CA_KEY
    if not ca.exists() or not ca_key.exists():
        raise X509Error(f"{ca_dir}: no test CA ({CA_CERT}, {CA_KEY}); run "
                        "`mockyard spinnaker x509 init` first")
    out_dir.mkdir(parents=True, exist_ok=True)
    use_email = ("@" in user) if email is None else email
    stem = "".join(c if c.isalnum() or c in "-_.@" else "_" for c in user)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        shutil.copyfile(ca, work / CA_CERT)
        shutil.copyfile(ca_key, work / CA_KEY)
        ext = ["basicConstraints=CA:FALSE", "keyUsage=critical,digitalSignature",
               "extendedKeyUsage=clientAuth", _KEY_IDS.strip()]
        if use_email:
            ext.append(f"subjectAltName=email:{user}")
        if roles:
            ext.append(f"{role_oid}=DER:{_der_utf8(chr(10).join(roles))}")
        (work / "client.ext").write_text("\n".join(ext) + "\n")
        subject_cn = (cn or user).replace("/", "\\/")
        _openssl(["req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                  "-keyout", "client-key.pem", "-out", "client.csr",
                  "-subj", f"/O=Mockyard/CN={subject_cn}"], work)
        _sign(work, "client", days)
        out = ClientCert(out_dir / f"{stem}.pem", out_dir / f"{stem}-key.pem", out_dir / CA_CERT)
        shutil.copyfile(work / "client.pem", out.cert)
        shutil.copyfile(work / "client-key.pem", out.key)
        shutil.copyfile(ca, out.ca)
    os.chmod(out.key, 0o600)
    return out


# ------------------------------------------------------------------------- identity


def identity(cert: dict[str, Any]) -> str | None:
    """``X509AuthenticationUserDetailsService.identityFromCertificate``: the first RFC 822
    subject alternative name, else the subject DN's CN (``getpeercert()`` form)."""
    for kind, value in cert.get("subjectAltName") or ():
        if kind == "email":
            return str(value)
    for rdn in cert.get("subject") or ():
        for key, value in rdn:
            if key == "commonName":
                return str(value)
    return None


def _der_items(data: bytes, start: int = 0, end: int | None = None
               ) -> Generator[tuple[int, int, int], None, None]:
    """(tag, value start, value end) of each DER element in ``data[start:end]``."""
    pos, end = start, len(data) if end is None else end
    while pos < end:
        tag = data[pos]
        length = data[pos + 1]
        pos += 2
        if length & 0x80:
            n = length & 0x7F
            length = int.from_bytes(data[pos:pos + n], "big")
            pos += n
        yield tag, pos, pos + length
        pos += length


def _oid(data: bytes) -> str:
    first = data[0]
    parts = [first // 40, first % 40] if first < 80 else [2, first - 80]
    value = 0
    for b in data[1:]:
        value = (value << 7) | (b & 0x7F)
        if not b & 0x80:
            parts.append(value)
            value = 0
    return ".".join(str(p) for p in parts)


def extension_roles(der: bytes | None, oid: str) -> list[str]:
    """``OidRolesExtractor.fromCertificate``: the extension's string split on newlines, empty
    lines dropped; ``[]`` when the certificate has no such extension."""
    if not der:
        return []
    try:
        (_, c0, c1), = list(_der_items(der))[:1]
        tbs = next(_der_items(der, c0, c1))
        for tag, v0, v1 in _der_items(der, tbs[1], tbs[2]):
            if tag != 0xA3:  # [3] extensions
                continue
            seq = next(_der_items(der, v0, v1))
            for _, e0, e1 in _der_items(der, seq[1], seq[2]):
                parts = list(_der_items(der, e0, e1))
                if _oid(der[parts[0][1]:parts[0][2]]) != oid:
                    continue
                octets = parts[-1]
                inner = next(_der_items(der, octets[1], octets[2]))
                text = der[inner[1]:inner[2]].decode("utf-8", errors="replace")
                return [line for line in text.split("\n") if line]
    except (StopIteration, IndexError, ValueError):
        return []
    return []


# --------------------------------------------------------------------------- listener


def server_context(ca: Path, cert: Path, key: Path) -> ssl.SSLContext:
    """``clientAuth = NEED`` with Gate's TLS versions (1.2 at most: a missing or untrusted
    client certificate fails the handshake itself, as with Tomcat's connector)."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.load_verify_locations(cafile=str(ca))
    ctx.load_cert_chain(str(cert), str(key))
    return ctx


HANDSHAKE_REASONS = {
    "PEER_DID_NOT_RETURN_A_CERTIFICATE": "TLS handshake without a client certificate",
    "CERTIFICATE_VERIFY_FAILED": "client certificate not trusted (not signed by the test CA, "
                                 "or expired)",
    "TLSV1_ALERT_UNKNOWN_CA": "the client does not trust the server certificate (its CA file "
                              "is not this test CA's ca.pem)",
    "SSLV3_ALERT_BAD_CERTIFICATE": "the client rejected the server certificate (its CA file, "
                                   "or a host name the certificate does not name)",
}


def reporting_sslobject(report: Callable[[str], None]) -> type[ssl.SSLObject]:
    """An ``SSLContext.sslobject_class`` that reports a failed server-side handshake (the
    client never reaches HTTP, so nothing else would know): ``report(reason)``."""

    class Reporting(ssl.SSLObject):
        def do_handshake(self) -> None:
            try:
                super().do_handshake()
            except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
                raise
            except ssl.SSLError as exc:
                with contextlib.suppress(Exception):
                    report(HANDSHAKE_REASONS.get(str(exc.reason),
                                                 f"TLS handshake failed: {exc.reason or exc}"))
                raise

    return Reporting


TLS_SCOPE_KEY = "mockyard.x509"
"""Where the listener puts the verified peer certificate in the ASGI scope:
``{"cert": getpeercert(), "der": bytes}``. Only this listener sets it."""


def _protocol_class() -> type:
    from uvicorn.protocols.http.h11_impl import H11Protocol

    class X509Protocol(H11Protocol):  # type: ignore[misc]
        """uvicorn's h11 protocol, handing the connection's verified client certificate to
        the app (uvicorn does not put it in the scope)."""

        def connection_made(self, transport: Any) -> None:
            super().connection_made(transport)
            sslobj = transport.get_extra_info("ssl_object")
            peer = {"cert": sslobj.getpeercert() if sslobj else None,
                    "der": sslobj.getpeercert(binary_form=True) if sslobj else None}
            inner = self.app

            async def app(scope: Any, receive: Any, send: Any) -> None:
                if scope.get("type") == "http":
                    scope = dict(scope)
                    scope[TLS_SCOPE_KEY] = peer
                await inner(scope, receive, send)

            self.app = app

    return X509Protocol


class X509Listener:
    """Serves ``app`` on the API port over TLS with required client certificates."""

    def __init__(self, app: Any, *, ca: Path, cert: Path, key: Path, port: int,
                 host: str | None = None,
                 on_handshake_failure: Callable[[str], None] | None = None) -> None:
        self.app = app
        self.on_handshake_failure = on_handshake_failure
        self.ca, self.cert, self.key = ca, cert, key
        self.port = port
        self.host = host or os.environ.get(HOST_ENV) or "127.0.0.1"
        self._server: Any = None
        self._task: asyncio.Task[Any] | None = None

    @property
    def url(self) -> str:
        return f"https://{self.host if self.host != '0.0.0.0' else '127.0.0.1'}:{self.port}"

    async def start(self) -> str:
        import uvicorn

        for f in (self.ca, self.cert, self.key):
            if not f.exists():
                raise X509Error(f"x509: {f} is missing (run `mockyard spinnaker x509 init "
                                "--config <dir>`)")
        sock = socket.socket(socket.AF_INET6 if ":" in self.host else socket.AF_INET)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.host, self.port))
        self.port = sock.getsockname()[1]
        config = uvicorn.Config(self.app, lifespan="off", log_level="warning",
                                server_header=False, http=_protocol_class(),
                                timeout_graceful_shutdown=2)
        config.load()
        config.ssl = server_context(self.ca, self.cert, self.key)
        if self.on_handshake_failure is not None:
            config.ssl.sslobject_class = reporting_sslobject(self.on_handshake_failure)

        class _Server(uvicorn.Server):
            @contextlib.contextmanager
            def capture_signals(self) -> Generator[None, None, None]:
                yield  # the process owner handles signals

        self._server = _Server(config)
        self._task = asyncio.create_task(self._server.serve(sockets=[sock]),
                                         name="spinnaker-x509")
        for _ in range(500):
            if self._server.started or self._task.done():
                break
            await asyncio.sleep(0.01)
        if self._task.done():
            self._task.result()
        return self.url

    async def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await asyncio.wait_for(self._task, 5)
        self._server = self._task = None
