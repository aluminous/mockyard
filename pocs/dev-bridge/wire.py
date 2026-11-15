"""Shared helpers for the dev-bridge PoC (server and agent). Standard library only.

Wire design: one TCP connection per stream, plus one long-lived control connection.
Every connection to the server starts with one header line: "<token> <OP> <args...>\n".

  CTRL <client-id>       control connection. Server answers "OK <json>" (pod resolver config),
                         then line messages both ways:
                           server -> agent: IN <id> <svc-port> | PING
                           agent -> server: PONG | NAK <id> <reason> | LISTEN <port> | UNLISTEN <port>
  TCP <host> <port>      outbound TCP stream. host is a name (resolved where the server runs),
                         an IP, or "@dns" (the server's own resolver). Answer "OK <ip>" or
                         "ERR <code> <text>", then raw bytes both ways (half-close preserved).
  UDP <host> <port>      outbound UDP association to one destination. After "OK <ip>", frames
                         of <u16 length><payload> both ways; the server sends from its own
                         UDP socket and frames back every datagram it receives.
  RESOLVE <host>         "OK ip1,ip2" or "ERR nxdomain ..." (server-side getaddrinfo semantics,
                         i.e. the pod's search domains and ndots apply).
  BACK <id>              the agent's data connection for inbound stream <id>; raw bytes.
"""
import asyncio
import os
import sys
import socket
import struct

BUF = 256 * 1024


def reset(writer):
    """Close with RST (SO_LINGER 0) so the peer sees a reset, not a clean EOF."""
    try:
        sock = writer.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    except OSError:
        pass
    writer.transport.abort()


async def _pump(reader, writer, counter=None):
    """Copy until EOF, then half-close the other side. Returns False on error."""
    try:
        while True:
            data = await reader.read(BUF)
            if not data:
                break
            if counter is not None:
                counter[0] += len(data)
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
        return True
    except (ConnectionError, OSError, asyncio.IncompleteReadError) as e:
        if os.environ.get("BRIDGE_DEBUG"):
            print(f"pump error {e!r} reading from {reader._transport.get_extra_info('peername')}", file=sys.stderr)
        return False


async def splice(r1, w1, r2, w2):
    """Bidirectional copy with half-close; a reset on one side resets the other."""
    t1 = asyncio.ensure_future(_pump(r1, w2))
    t2 = asyncio.ensure_future(_pump(r2, w1))
    try:
        pending = {t1, t2}
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            if any(t.result() is False for t in done):
                for t in pending:
                    t.cancel()
                reset(w1)
                reset(w2)
                return
    except asyncio.CancelledError:
        t1.cancel()
        t2.cancel()
        reset(w1)
        reset(w2)
        raise
    for w in (w1, w2):
        try:
            w.close()
        except Exception:
            pass


_TASKS = set()


def spawn(coro):
    """ensure_future with a strong reference: the event loop only keeps weak references to tasks,
    so an unreferenced relay task can be garbage-collected in the middle of a stream."""
    t = asyncio.ensure_future(coro)
    _TASKS.add(t)
    t.add_done_callback(_TASKS.discard)
    return t


def frame(payload):
    return struct.pack("!H", len(payload)) + payload


async def read_frame(reader):
    hdr = await reader.readexactly(2)
    (n,) = struct.unpack("!H", hdr)
    return await reader.readexactly(n)


def is_ip(s):
    for fam in (socket.AF_INET, socket.AF_INET6):
        try:
            socket.inet_pton(fam, s.split("%")[0])
            return True
        except (OSError, ValueError):
            pass
    return False


# ---- minimal DNS message codec (A / AAAA / SRV / TXT), used by the fake cluster DNS and the
# ---- server's fake "pod resolver"; the product server would call getaddrinfo instead.

def dns_build_query(qid, name, qtype):
    hdr = struct.pack("!HHHHHH", qid, 0x0100, 1, 0, 0, 0)
    return hdr + dns_encode_name(name) + struct.pack("!HH", qtype, 1)


def dns_encode_name(name):
    out = b""
    for label in name.rstrip(".").split("."):
        if label:
            out += bytes([len(label)]) + label.encode()
    return out + b"\x00"


def dns_decode_name(msg, off):
    labels = []
    jumped = False
    end = off
    while True:
        n = msg[off]
        if n & 0xC0 == 0xC0:
            ptr = ((n & 0x3F) << 8) | msg[off + 1]
            if not jumped:
                end = off + 2
            jumped = True
            off = ptr
            continue
        if n == 0:
            if not jumped:
                end = off + 1
            break
        labels.append(msg[off + 1:off + 1 + n].decode())
        off += 1 + n
    return ".".join(labels), end


def dns_parse_response(msg):
    """Return (rcode, tc, [(type, rdata_bytes, decoded)])."""
    qid, flags, qd, an, _, _ = struct.unpack("!HHHHHH", msg[:12])
    off = 12
    for _ in range(qd):
        _, off = dns_decode_name(msg, off)
        off += 4
    answers = []
    for _ in range(an):
        _, off = dns_decode_name(msg, off)
        rtype, _cls, _ttl, rdlen = struct.unpack("!HHIH", msg[off:off + 10])
        off += 10
        rdata = msg[off:off + rdlen]
        if rtype == 1:
            answers.append((rtype, socket.inet_ntop(socket.AF_INET, rdata)))
        elif rtype == 28:
            answers.append((rtype, socket.inet_ntop(socket.AF_INET6, rdata)))
        else:
            answers.append((rtype, rdata))
        off += rdlen
    return flags & 0xF, bool(flags & 0x0200), answers
