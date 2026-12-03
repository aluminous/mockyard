"""HTTPS for every component: leaves minted per SNI name, and the protocol that starts TLS.

TLS lives in the serve layer: mocks, GHES and Gate get it the same way. Each component keeps its
HTTP listener and gains an HTTPS listener on the same app (docs/serve.md, docs/tls.md).

- :class:`LeafCache` keeps one ``SSLContext`` per served name, each with a leaf the environment
  CA (core/ca.py) signed on first use. Every context's SNI callback switches the connection to
  the context for the SNI name; a connection without SNI keeps the default leaf (localhost,
  127.0.0.1, ::1 and the component's names). Any name gets a leaf, claimed or not: an unclaimed
  host then gets the component's normal answer (a mock's 501 with its hint) over TLS.
- :class:`TLSProtocol` is uvicorn's h11 protocol that starts TLS itself with
  ``loop.start_tls`` and then becomes the ordinary h11 connection on the TLS transport (it calls
  ``connection_made`` again). Not uvicorn's ``config.ssl``: with that, a client that rejects
  the certificate by closing the connection (Node, Java) is never seen, and closing a TLS
  connection waits 30 s for the peer's close_notify, which holds graceful shutdown for any idle
  keep-alive client (docs/poc-findings/tls.md). Every failed handshake is reported with the
  SNI name and a plain reason (:data:`HANDSHAKE_REASONS`).

The proxy port (phase 2 of docs/plans/https-mocks.md) is this base plus CONNECT parsing.
"""

from __future__ import annotations

import asyncio
import contextvars
import itertools
import logging
import os
import ssl
import tempfile
import threading
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from uvicorn.protocols.http.h11_impl import H11Protocol

from mockyard.core.ca import CA, mint_leaf
from mockyard.runtime.service import TLS_SCOPE_KEY

log = logging.getLogger(__name__)

DEFAULT_NAMES = ("localhost", "127.0.0.1", "::1")
HANDSHAKE_TIMEOUT = 10.0
SHUTDOWN_TIMEOUT = 1.0
"""How long a closing TLS connection waits for the peer's close_notify (asyncio: 30 s)."""

Report = Callable[[dict[str, Any]], None]

HANDSHAKE_REASONS = {
    "TLSV1_ALERT_UNKNOWN_CA": "the client does not trust the environment CA",
    "SSLV3_ALERT_BAD_CERTIFICATE": "the client rejected the certificate (its CA or the host "
                                   "name)",
    "SSLV3_ALERT_CERTIFICATE_UNKNOWN": "the client rejected the certificate (its CA or the host "
                                       "name)",
    "TLSV1_ALERT_DECRYPT_ERROR": "the client rejected the certificate",
    "TLSV1_ALERT_PROTOCOL_VERSION": "no TLS version in common (TLS 1.2 or 1.3 are offered)",
    "UNSUPPORTED_PROTOCOL": "no TLS version in common (TLS 1.2 or 1.3 are offered)",
    "NO_SHARED_CIPHER": "no cipher in common",
    "UNEXPECTED_EOF_WHILE_READING": "the client closed the connection during the handshake",
    "HTTP_REQUEST": "plain HTTP sent to the HTTPS port (use https://, or the HTTP port)",
    "WRONG_VERSION_NUMBER": "not TLS (plain HTTP sent to the HTTPS port?)",
}
DISCONNECT_REASON = ("the client closed the connection during the handshake (Node and Java do "
                     "this when they do not trust the CA)")


def handshake_reason(exc: BaseException) -> str:
    """A plain reason for a failed server-side handshake."""
    if isinstance(exc, ssl.SSLError) and exc.reason:
        return HANDSHAKE_REASONS.get(str(exc.reason), f"TLS handshake failed: {exc.reason}")
    if isinstance(exc, (ConnectionResetError, BrokenPipeError, EOFError)):
        return DISCONNECT_REASON
    if isinstance(exc, TimeoutError):
        return "the client did not complete the handshake in time"
    return f"TLS handshake failed: {type(exc).__name__}: {exc}"


_CONN: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("mockyard_tls")
"""The connection that is starting TLS; set around ``loop.start_tls``."""


class _LinkedSSLObject(ssl.SSLObject):
    """Links each SSLObject to the connection that starts TLS: asyncio creates it
    synchronously inside ``loop.start_tls`` (``SSLContext.wrap_bio`` calls this private
    classmethod), where :data:`_CONN` is set, so the SNI callback can record the name where
    the connection sees it, also when the handshake then fails."""

    @classmethod
    def _create(cls, *args: Any, **kwargs: Any) -> Any:
        obj = super()._create(*args, **kwargs)  # type: ignore[misc]
        obj.mockyard_conn = _CONN.get(None)
        return obj


class LeafCache:
    """One ``SSLContext`` per name, each holding a leaf minted on first use. Thread-safe."""

    def __init__(self, ca: CA, default_names: Iterable[str] = ()) -> None:
        self.ca = ca
        self.leaf_key = ec.generate_private_key(ec.SECP256R1())  # one key for every leaf
        self._key_pem = self.leaf_key.private_bytes(serialization.Encoding.PEM,
                                                    serialization.PrivateFormat.PKCS8,
                                                    serialization.NoEncryption())
        self._lock = threading.Lock()
        self._contexts: dict[str, ssl.SSLContext] = {}
        names = list(dict.fromkeys([*DEFAULT_NAMES, *(n.lower() for n in default_names)]))
        self.default = self._make(names)

    def _make(self, names: list[str]) -> ssl.SSLContext:
        leaf = mint_leaf(self.ca, self.leaf_key, names)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.set_alpn_protocols(["http/1.1"])
        # The standard library loads a certificate only from a file: write (mode 0600), load,
        # delete; nothing stays on disk.
        fd, path = tempfile.mkstemp(prefix="mockyard-leaf-", suffix=".pem")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(leaf.public_bytes(serialization.Encoding.PEM) + self._key_pem)
            ctx.load_cert_chain(path)
        finally:
            os.unlink(path)
        ctx.sni_callback = self._sni
        ctx.sslobject_class = _LinkedSSLObject
        return ctx

    def context(self, name: str | None) -> ssl.SSLContext:
        """The context for ``name`` (minted now if new); the default for no name."""
        if not name:
            return self.default
        name = name.lower().rstrip(".")
        with self._lock:
            ctx = self._contexts.get(name)
            if ctx is None:
                ctx = self._contexts[name] = self._make([name])
            return ctx

    def _sni(self, sslobj: ssl.SSLObject, name: str | None, ctx: ssl.SSLContext) -> None:
        sslobj.mockyard_sni = name  # type: ignore[attr-defined]
        conn = getattr(sslobj, "mockyard_conn", None)
        if conn is not None:
            conn["sni"] = name
        if not name:
            return
        try:
            new = self.context(name)
        except Exception as exc:  # a name that cannot go into a certificate: keep the default
            log.warning("no certificate for SNI name %r: %s", name, exc)
            return
        if new is not ctx:
            sslobj.context = new


def tls_info(transport: Any) -> dict[str, Any] | None:
    sslobj = transport.get_extra_info("ssl_object")
    if sslobj is None:
        return None
    return {"sni": getattr(sslobj, "mockyard_sni", None), "version": sslobj.version()}


class TLSProtocol(H11Protocol):  # type: ignore[misc]
    """uvicorn's h11 protocol, starting TLS on the connection before any HTTP.

    The uvicorn internals this relies on (verified on 0.32.0 and 0.54.0): ``H11Protocol`` and
    its constructor; overriding ``connection_made`` (called a second time with the TLS
    transport; it sets ``scheme`` from the transport), ``data_received``, ``connection_lost``
    and ``shutdown``; the attributes ``app``, ``transport``, ``connections`` and ``client``.
    """

    cache: LeafCache
    report: Report
    listener = "https"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._mode = "start"  # start -> handshake -> http
        self._pending = b""
        self._inner_app = self.app
        self.extras: dict[str, Any] = {}

    def connection_made(self, transport: Any) -> None:  # type: ignore[override]
        super().connection_made(transport)
        extras = {TLS_SCOPE_KEY: tls_info(transport), **self.extras}
        inner = self._inner_app

        async def app(scope: Any, receive: Any, send: Any) -> None:
            if scope.get("type") == "http":
                scope = {**scope, **extras}
            await inner(scope, receive, send)

        self.app = app
        if self._mode == "start":
            self.begin_tls(None)

    def data_received(self, data: bytes) -> None:
        if self._mode == "http":
            super().data_received(data)
        else:  # decrypted bytes can arrive before start_tls returns: keep them for later
            self._pending += data

    def begin_tls(self, leaf_name: str | None, target: str | None = None) -> None:
        self._mode = "handshake"
        self._tls_task = asyncio.ensure_future(self._start_tls(leaf_name, target))

    async def _start_tls(self, leaf_name: str | None, target: str | None) -> None:
        raw = self.transport
        loop = asyncio.get_running_loop()
        conn: dict[str, Any] = {"sni": None}
        token = _CONN.set(conn)
        try:
            tls = await loop.start_tls(raw, self, self.cache.context(leaf_name),
                                       server_side=True,
                                       ssl_handshake_timeout=HANDSHAKE_TIMEOUT,
                                       ssl_shutdown_timeout=SHUTDOWN_TIMEOUT)
        except Exception as exc:
            self.connections.discard(self)
            raw.close()
            self._report_failure(conn, target, exc)
            return
        finally:
            _CONN.reset(token)
        if tls is None or raw.is_closing():
            self.connections.discard(self)
            return
        self._mode = "http"
        self.connection_made(tls)
        if self._pending:
            pending, self._pending = self._pending, b""
            super().data_received(pending)

    def _report_failure(self, conn: Mapping[str, Any], target: str | None,
                        exc: BaseException) -> None:
        info: dict[str, Any] = {"listener": self.listener, "sni": conn.get("sni"),
                                "reason": handshake_reason(exc),
                                "error": f"{type(exc).__name__}: {exc}"[:300]}
        if target:
            info["target"] = target
        if self.client:
            info["client"] = self.client[0]
        try:
            self.report(info)
        except Exception:  # reporting must never break the listener
            log.exception("reporting a failed TLS handshake failed")

    def shutdown(self) -> None:
        if self._mode == "http":
            super().shutdown()
        else:  # mid-handshake: nothing to finish
            self.connections.discard(self)
            self.transport.close()

    def connection_lost(self, exc: Exception | None) -> None:
        super().connection_lost(exc)
        self.connections.discard(self)


def https_protocol(cache: LeafCache, report: Report, *, listener: str = "https") -> type:
    """The uvicorn ``http`` protocol class for one HTTPS listener: TLS from the first byte,
    the default leaf unless SNI names another; ``report(info)`` gets each failed handshake
    (``listener``, ``sni``, ``reason``, ``error``, ``client``)."""
    return type("HTTPSProtocol", (TLSProtocol,),
                {"cache": cache, "report": staticmethod(report), "listener": listener})


# ----------------------------------------------------------------------------- per process

HTTPS_PORT_OFFSET = 100
"""A component's HTTPS port is its HTTP port plus this (7402 for mocks on 7302); 0 stays 0."""


def https_port(port: int) -> int:
    return 0 if port == 0 else port + HTTPS_PORT_OFFSET


class ServeTLS:
    """The CA, the trust files and the leaf cache of one serve process."""

    def __init__(self, ca_root: Path, *, provided: Path | None = None,
                 names: Iterable[str] = ()) -> None:
        from mockyard.core.ca import load_or_create, load_provided, write_trust_files
        from mockyard.core.trust import trust_base

        self.ca = load_provided(provided) if provided is not None else load_or_create(ca_root)
        self.files = write_trust_files(ca_root, self.ca, trust_base())
        self.cache = LeafCache(self.ca, names)
        self._counters: dict[str, Any] = {}
        log.info("TLS: environment CA", extra={"ca": str(self.files["ca"]),
                                                "origin": self.ca.origin,
                                                "fingerprint": self.ca.fingerprint})

    def endpoints(self) -> dict[str, Any]:
        return {"ca": str(self.files["ca"]), "ca_bundle": str(self.files["ca_bundle"]),
                "ca_fingerprint": self.ca.fingerprint}

    def protocol(self, listener: str, report: Report) -> type:
        return https_protocol(self.cache, report, listener=listener)

    def number(self, component: str) -> int:
        return next(self._counters.setdefault(component, itertools.count(1)))
