"""Hand-built DNS messages for the dev-bridge tests (A, AAAA, TXT; no dependencies)."""

from __future__ import annotations

import socket
import struct

A, AAAA, TXT, SRV = 1, 28, 16, 33


def encode_name(name: str) -> bytes:
    out = b""
    for label in name.rstrip(".").split("."):
        if label:
            out += bytes([len(label)]) + label.encode()
    return out + b"\x00"


def decode_name(msg: bytes, off: int) -> tuple[str, int]:
    labels: list[str] = []
    end = None
    while True:
        n = msg[off]
        if n & 0xC0 == 0xC0:
            if end is None:
                end = off + 2
            off = ((n & 0x3F) << 8) | msg[off + 1]
            continue
        if n == 0:
            return ".".join(labels), (end if end is not None else off + 1)
        labels.append(msg[off + 1:off + 1 + n].decode())
        off += 1 + n


def build_query(qid: int, name: str, qtype: int = A) -> bytes:
    return struct.pack("!HHHHHH", qid, 0x0100, 1, 0, 0, 0) + encode_name(name) + struct.pack(
        "!HH", qtype, 1)


def parse_query(msg: bytes) -> tuple[int, str, int, bytes]:
    qid = struct.unpack("!H", msg[:2])[0]
    name, off = decode_name(msg, 12)
    qtype = struct.unpack("!H", msg[off:off + 2])[0]
    return qid, name, qtype, msg[12:off + 4]


def parse_response(msg: bytes) -> tuple[int, int, bool, list[tuple[int, str]]]:
    """-> (id, rcode, truncated, [(type, value)])"""
    qid, flags, qd, an, _, _ = struct.unpack("!HHHHHH", msg[:12])
    off = 12
    for _ in range(qd):
        _, off = decode_name(msg, off)
        off += 4
    answers = []
    for _ in range(an):
        _, off = decode_name(msg, off)
        rtype, _cls, _ttl, rdlen = struct.unpack("!HHIH", msg[off:off + 10])
        off += 10
        rdata = msg[off:off + rdlen]
        if rtype == A:
            answers.append((rtype, socket.inet_ntop(socket.AF_INET, rdata)))
        elif rtype == AAAA:
            answers.append((rtype, socket.inet_ntop(socket.AF_INET6, rdata)))
        elif rtype == TXT:
            answers.append((rtype, rdata[1:1 + rdata[0]].decode()))
        elif rtype == SRV:
            prio, weight, port = struct.unpack("!HHH", rdata[:6])
            answers.append((rtype, f"{prio} {weight} {port} {decode_name(msg, off + 6)[0]}"))
        off += rdlen
    return qid, flags & 0xF, bool(flags & 0x0200), answers


def build_response(query: bytes, zone: dict[str, dict[int, list[str]]], udp: bool) -> bytes:
    qid, name, qtype, question = parse_query(query)
    records = zone.get(name.lower().rstrip("."))
    rcode = 0 if records is not None else 3
    answers = b""
    count = 0
    for value in (records or {}).get(qtype, []):
        if qtype == A:
            rdata = socket.inet_pton(socket.AF_INET, value)
        elif qtype == AAAA:
            rdata = socket.inet_pton(socket.AF_INET6, value)
        elif qtype == SRV:
            prio, weight, port, target = value.split()
            rdata = struct.pack("!HHH", int(prio), int(weight), int(port)) + encode_name(target)
        else:
            rdata = bytes([len(value)]) + value.encode()
        answers += b"\xc0\x0c" + struct.pack("!HHIH", qtype, 1, 30, len(rdata)) + rdata
        count += 1
    flags = 0x8180 | rcode
    msg = struct.pack("!HHHHHH", qid, flags, 1, count, 0, 0) + question + answers
    if udp and len(msg) > 512:
        msg = struct.pack("!HHHHHH", qid, flags | 0x0200, 1, 0, 0, 0) + question
    return msg
