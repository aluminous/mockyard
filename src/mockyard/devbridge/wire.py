"""The dev-bridge wire protocol (agent <-> server). Standard library only.

One TCP connection per stream plus one long-lived control connection. Both transports the
bridge is meant to run over (``kubectl port-forward``, a published node port) already
multiplex TCP connections, so a stream maps to its own connection: TCP gives backpressure,
half-close (``write_eof``) and resets without a home-made multiplexer.

Every connection from the agent starts with one request line::

    MOCKYARD-DEVBRIDGE/<protocol> <json object>\\n

The JSON object carries ``op`` and, when the server has one configured, ``token``. The server
answers with one line, ``OK <json>`` or ``ERR <json>`` (``{"code": ..., "message": ...}``), and
closes after an ``ERR``. Operations:

``ctrl``
    The control connection. Request fields: ``agent`` (identity: ``id``, ``user``, ``host``,
    ``pid``, ``mockyard``). After ``OK`` both sides exchange JSON lines (``type`` field):
    server -> agent ``in`` (``id``, ``port``), ``ping``, ``listen_result`` (``port``, ``ok``,
    ``error``), ``bye``; agent -> server ``pong``, ``nak`` (``id``, ``reason``), ``listen``
    (``ports``).
``tcp``
    Outbound TCP stream to ``host``:``port``. ``host`` is a name (resolved where the server runs,
    with its search list), an IP address, or ``@dns`` (the server's own DNS server). ``OK``
    carries ``address`` (what was dialled); then raw bytes both ways.
``udp``
    Outbound UDP association to one destination, same addressing as ``tcp``. After ``OK``,
    datagrams travel as frames ``<u16 big-endian length><payload>`` both ways.
``resolve``
    ``OK {"addresses": [...]}`` or ``ERR nxdomain``: the server's ``getaddrinfo`` semantics.
``back``
    The agent's data connection for inbound stream ``id`` (announced with ``in``); raw bytes.

A plain ``GET /healthz`` on the same port answers HTTP (readiness probe).

Version rule: the server accepts exactly :data:`PROTOCOL_VERSION`. Any other version gets
``ERR {"code": "version"}`` with a message naming both versions, so an agent and a server from
different Mockyard releases fail with one clear line instead of misbehaving.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import socket
import struct
from collections.abc import Coroutine
from typing import Any

from mockyard import __version__

MAGIC = "MOCKYARD-DEVBRIDGE"
PROTOCOL_VERSION = 1
#: Bytes per read when relaying.
BUF = 256 * 1024
#: Longest accepted request or control line.
MAX_LINE = 64 * 1024
#: Largest UDP payload a frame can carry.
MAX_DATAGRAM = 65535

ERR_CODES = ("version", "auth", "busy", "bad_request", "nxdomain", "refused", "timeout",
             "unreachable", "unavailable", "error")


class WireError(Exception):
    """An ``ERR`` reply, or a peer that does not speak the protocol."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


# ------------------------------------------------------------------------------- request line


def request_line(op: str, token: str | None = None, **fields: Any) -> bytes:
    body: dict[str, Any] = {"op": op, **fields}
    if token:
        body["token"] = token
    return f"{MAGIC}/{PROTOCOL_VERSION} {json.dumps(body, separators=(',', ':'))}\n".encode()


def parse_request(line: bytes) -> dict[str, Any]:
    """Parse a request line; raises :class:`WireError` (``version`` or ``bad_request``)."""
    text = line.decode("utf-8", "replace").strip()
    head, _, rest = text.partition(" ")
    magic, _, ver = head.partition("/")
    if magic != MAGIC:
        raise WireError("bad_request", "not a Mockyard dev bridge request")
    if ver != str(PROTOCOL_VERSION):
        raise WireError("version", version_message(ver))
    try:
        body = json.loads(rest)
    except ValueError as e:
        raise WireError("bad_request", f"malformed request: {e}") from None
    if not isinstance(body, dict) or not isinstance(body.get("op"), str):
        raise WireError("bad_request", "request has no op")
    return body


def version_message(peer_version: str) -> str:
    return (f"protocol version mismatch: this dev bridge server speaks protocol "
            f"{PROTOCOL_VERSION} (Mockyard {__version__}), the agent sent protocol "
            f"{peer_version or '?'}; run the same Mockyard version on the laptop and in the "
            f"cluster (recreate the bridge server or upgrade the laptop)")


def ok_line(**fields: Any) -> bytes:
    return f"OK {json.dumps(fields, separators=(',', ':'))}\n".encode()


def err_line(code: str, message: str) -> bytes:
    return f"ERR {json.dumps({'code': code, 'message': message})}\n".encode()


def parse_reply(line: bytes, endpoint: str = "") -> dict[str, Any]:
    """Parse ``OK``/``ERR``; ``ERR`` raises :class:`WireError` with the server's code."""
    text = line.decode("utf-8", "replace").strip()
    kind, _, rest = text.partition(" ")
    if kind in ("OK", "ERR"):
        try:
            body = json.loads(rest) if rest else {}
        except ValueError:
            body = None
        if isinstance(body, dict):
            if kind == "OK":
                return body
            raise WireError(str(body.get("code", "error")), str(body.get("message", "")))
    where = f" at {endpoint}" if endpoint else ""
    if not text:
        raise WireError("unavailable", f"the endpoint{where} closed the connection without "
                                       f"answering (is it a Mockyard dev bridge server?)")
    raise WireError("bad_request", f"the endpoint{where} is not a Mockyard dev bridge server "
                                   f"(it answered {text[:60]!r})")


async def read_line(reader: asyncio.StreamReader, timeout: float | None = None) -> bytes:
    """One ``\\n``-terminated line (empty at EOF); over-long lines raise ``bad_request``."""
    try:
        if timeout is None:
            return await reader.readline()
        return await asyncio.wait_for(reader.readline(), timeout)
    except (asyncio.LimitOverrunError, ValueError):
        raise WireError("bad_request", "line too long") from None


# ----------------------------------------------------------------------------- control lines


def msg_line(type_: str, **fields: Any) -> bytes:
    return (json.dumps({"type": type_, **fields}, separators=(",", ":")) + "\n").encode()


def parse_msg(line: bytes) -> dict[str, Any] | None:
    try:
        msg = json.loads(line)
    except ValueError:
        return None
    return msg if isinstance(msg, dict) and isinstance(msg.get("type"), str) else None


# ------------------------------------------------------------------------------- UDP frames


def frame(payload: bytes) -> bytes:
    if len(payload) > MAX_DATAGRAM:
        raise ValueError("datagram too large")
    return struct.pack("!H", len(payload)) + payload


async def read_frame(reader: asyncio.StreamReader) -> bytes:
    (n,) = struct.unpack("!H", await reader.readexactly(2))
    return await reader.readexactly(n)


# ------------------------------------------------------------------------------ relaying


class TaskSet:
    """Strong references to background tasks.

    The event loop keeps only weak references to tasks; an unreferenced relay task can be
    garbage-collected mid-stream ("Task was destroyed but it is pending"). Every background
    task in the bridge goes through one of these.
    """

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task[Any]] = set()

    def spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._done)
        return task

    def _done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        # Connection errors are reported by the code that owns the stream; anything else is a
        # bug and must not vanish silently.
        if exc is not None and not isinstance(exc, (OSError, asyncio.IncompleteReadError,
                                                    WireError, asyncio.TimeoutError)):
            import sys
            import traceback
            print("mockyard devbridge: unexpected error in a background task:", file=sys.stderr)
            traceback.print_exception(type(exc), exc, exc.__traceback__, file=sys.stderr)

    def __len__(self) -> int:
        return len(self._tasks)

    async def cancel_all(self) -> None:
        tasks = list(self._tasks)
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


def tune(writer: asyncio.StreamWriter) -> None:
    """TCP_NODELAY and keepalive on a relayed TCP connection (no-op for other sockets)."""
    sock = writer.get_extra_info("socket")
    if sock is None or sock.family not in (socket.AF_INET, socket.AF_INET6):
        return
    with contextlib.suppress(OSError):
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)


def reset(writer: asyncio.StreamWriter) -> None:
    """Close with RST (SO_LINGER 0) so the peer sees a reset, not a clean EOF."""
    sock = writer.get_extra_info("socket")
    if sock is not None:
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    writer.transport.abort()


def close(writer: asyncio.StreamWriter) -> None:
    with contextlib.suppress(Exception):
        writer.close()


async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                counter: list[int]) -> bool:
    """Copy until EOF, then half-close the other side. False on a connection error."""
    try:
        while True:
            data = await reader.read(BUF)
            if not data:
                break
            counter[0] += len(data)
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof() and not writer.is_closing():
            writer.write_eof()
        return True
    except (ConnectionError, OSError, asyncio.IncompleteReadError):
        return False


async def splice(r1: asyncio.StreamReader, w1: asyncio.StreamWriter,
                 r2: asyncio.StreamReader, w2: asyncio.StreamWriter) -> tuple[int, int, bool]:
    """Relay both ways with half-close; a reset on one side resets the other.

    Returns ``(bytes 1->2, bytes 2->1, clean)``. No idle timeout: a stream stalled at a
    breakpoint for minutes stays open.
    """
    up, down = [0], [0]
    t1 = asyncio.ensure_future(_pump(r1, w2, up))
    t2 = asyncio.ensure_future(_pump(r2, w1, down))
    pending: set[asyncio.Future[bool]] = {t1, t2}
    try:
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            if any(t.result() is False for t in done):
                for t in pending:
                    t.cancel()
                reset(w1)
                reset(w2)
                return up[0], down[0], False
    except asyncio.CancelledError:
        t1.cancel()
        t2.cancel()
        reset(w1)
        reset(w2)
        raise
    close(w1)
    close(w2)
    return up[0], down[0], True


# --------------------------------------------------------------------------------- helpers


def is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        return False
    return True


def parse_hostport(text: str, what: str = "address") -> tuple[str, int]:
    """``host:port`` or ``[v6]:port`` -> (host, port); ValueError with a readable message."""
    host, sep, port = text.rpartition(":")
    if not sep or not host or not port.isdigit() or not 0 < int(port) < 65536:
        raise ValueError(f"invalid {what} {text!r}: expected HOST:PORT")
    return host.strip("[]"), int(port)


def fmt_hostport(host: str, port: int) -> str:
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
