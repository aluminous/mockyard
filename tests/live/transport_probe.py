"""Transport probe for the dev bridge (standard library only).

    python transport_probe.py --serve                     # in the cluster: ports 9000-9003
    python transport_probe.py HOST BASEPORT [IDLE_SECONDS] # on the laptop, under mockyard dev

Ports: +0 half-close (read to EOF, then reply the byte count), +1 line echo, +2 sink (read to
EOF, reply the count), +3 source (send the number of bytes asked for). The client prints one
line `PROBE {json}`: half_close, rtt_ms, idle_<n>s, connect_plus_rtt_ms, upload/download MB/s.
"""

from __future__ import annotations

import json
import socket
import statistics
import sys
import threading
import time


def serve(port: int, handler) -> None:  # type: ignore[no-untyped-def]
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("", port))
    s.listen(128)
    while True:
        c, _ = s.accept()
        threading.Thread(target=handler, args=(c,), daemon=True).start()


def count_to_eof(c: socket.socket) -> None:
    n = 0
    while True:
        b = c.recv(65536)
        if not b:
            break
        n += len(b)
    c.sendall(f"got {n}\n".encode())
    c.close()


def echo(c: socket.socket) -> None:
    for line in c.makefile("rb"):
        c.sendall(line)
    c.close()


def source(c: socket.socket) -> None:
    n = int(c.makefile("rb").readline())
    chunk = b"x" * 65536
    while n > 0:
        c.sendall(chunk[:min(n, 65536)])
        n -= 65536
    c.close()


def servers() -> None:
    for p, h in ((9000, count_to_eof), (9002, count_to_eof), (9003, source)):
        threading.Thread(target=serve, args=(p, h), daemon=True).start()
    serve(9001, echo)


def readall(s: socket.socket) -> bytes:
    buf = b""
    while True:
        b = s.recv(65536)
        if not b:
            return buf
        buf += b


def client(host: str, base: int, idle: float) -> dict:  # type: ignore[type-arg]
    out: dict = {}  # type: ignore[type-arg]

    def conn(p: int, timeout: float = 30) -> socket.socket:
        return socket.create_connection((host, base + p), timeout=timeout)

    try:
        s = conn(0, 15)
        s.sendall(b"a" * 1048576)
        s.shutdown(socket.SHUT_WR)
        reply = readall(s).decode().strip()
        s.close()
        out["half_close"] = ("ok" if reply == "got 1048576" else
                             "no reply after half-close" if not reply else f"reply {reply!r}")
    except OSError as e:
        out["half_close"] = f"error {type(e).__name__}: {e}"
    s = conn(1)
    f = s.makefile("rb")
    lat = []
    for _ in range(200):
        t = time.perf_counter()
        s.sendall(b"ping\n")
        f.readline()
        lat.append((time.perf_counter() - t) * 1000)
    lat.sort()
    out["rtt_ms"] = {"p50": round(statistics.median(lat), 2), "p95": round(lat[189], 2),
                     "max": round(lat[-1], 2)}
    if idle:
        time.sleep(idle)
        try:
            s.sendall(b"after idle\n")
            out[f"idle_{int(idle)}s"] = "ok" if f.readline() == b"after idle\n" else "lost"
        except OSError as e:
            out[f"idle_{int(idle)}s"] = f"error {type(e).__name__}: {e}"
    s.close()
    setup = []
    for _ in range(30):
        t = time.perf_counter()
        c = conn(1)
        g = c.makefile("rb")
        c.sendall(b"x\n")
        g.readline()
        c.close()
        setup.append((time.perf_counter() - t) * 1000)
    out["connect_plus_rtt_ms"] = {"p50": round(statistics.median(setup), 2),
                                  "max": round(max(setup), 2)}
    n = 32 * 1048576
    s = conn(2, 120)
    t = time.perf_counter()
    chunk = b"y" * 65536
    for _ in range(n // 65536):
        s.sendall(chunk)
    # no half-close here (the port-forward would drop the reply): ask for the count by size
    s.shutdown(socket.SHUT_WR)
    reply = readall(s)
    dt = time.perf_counter() - t
    s.close()
    out["upload_MBps"] = (round(n / dt / 1e6, 1) if reply.strip() == f"got {n}".encode()
                          else "no reply after half-close (sent at "
                          f"{round(n / dt / 1e6, 1)} MB/s)")
    s = conn(3, 120)
    t = time.perf_counter()
    s.sendall(f"{n}\n".encode())
    got = len(readall(s))
    dt = time.perf_counter() - t
    out["download_MBps"] = round(got / dt / 1e6, 1) if got == n else f"short {got}"
    return out


if __name__ == "__main__":
    if sys.argv[1:] == ["--serve"]:
        servers()
    else:
        idle = float(sys.argv[3]) if len(sys.argv) > 3 else 0.0
        print("PROBE " + json.dumps(client(sys.argv[1], int(sys.argv[2]), idle)), flush=True)
