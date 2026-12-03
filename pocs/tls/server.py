"""PoC server: one ASGI app behind three listeners in one process: plain HTTP, HTTPS (uvicorn +
SNI-minting context) and the proxy port. Events go to <out>/events.jsonl, ports to
<out>/ready.json. SIGTERM shuts down gracefully (uvicorn's own shutdown on every listener).

usage: python server.py <out-dir>
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import signal
import socket
import sys
import time
from pathlib import Path
from typing import Any

import uvicorn

sys.path.insert(0, str(Path(__file__).parent))
import tlspoc  # noqa: E402

OUT = Path(sys.argv[1])
EVENTS = OUT / "events.jsonl"
SHA = "4b825dc642cb6eb9a060e54bf8d69288fbee4904" * 1  # any 40-hex id works for ls-remote


def report(ev: dict[str, Any]) -> None:
    ev = {"t": round(time.time(), 4), **ev}
    with EVENTS.open("a") as f:
        f.write(json.dumps(ev) + "\n")


def pkt(line: str) -> bytes:
    data = line.encode()
    return f"{len(data) + 4:04x}".encode() + data


async def app(scope: Any, receive: Any, send: Any) -> None:
    assert scope["type"] == "http"
    body_len = 0
    while True:  # drain the body
        msg = await receive()
        body_len += len(msg.get("body", b""))
        if not msg.get("more_body"):
            break
    headers = {k.decode(): v.decode() for k, v in scope["headers"]}
    path, query = scope["path"], scope["query_string"].decode()
    report({"event": "request", "method": scope["method"], "scheme": scope["scheme"],
            "host": headers.get("host"), "path": path, "tls": scope.get(tlspoc.TLS_KEY),
            "proxy": scope.get(tlspoc.PROXY_KEY), "ua": headers.get("user-agent", "")[:60],
            "client": scope.get("client")})
    if path.endswith("/info/refs") and "service=git-upload-pack" in query:
        body = (pkt("# service=git-upload-pack\n") + b"0000"
                + pkt(f"{SHA} HEAD\0symref=HEAD:refs/heads/main agent=mockyard-poc\n")
                + pkt(f"{SHA} refs/heads/main\n") + b"0000")
        ctype = "application/x-git-upload-pack-advertisement"
    else:
        if path == "/slow":
            await asyncio.sleep(float(query.partition("=")[2] or 1))
        body = json.dumps({"marker": "mockyard-tls-poc", "method": scope["method"],
                           "scheme": scope["scheme"], "host": headers.get("host"),
                           "path": path, "query": query, "body_len": body_len, "tls": scope.get(tlspoc.TLS_KEY),
                           "proxy": scope.get(tlspoc.PROXY_KEY)}).encode()
        ctype = "application/json"
    await send({"type": "http.response.start", "status": 200,
                "headers": [(b"content-type", ctype.encode()),
                            (b"content-length", str(len(body)).encode()),
                            (b"cache-control", b"no-cache")]})
    await send({"type": "http.response.body", "body": body})


class Server(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self):  # type: ignore[no-untyped-def]
        yield


def bind() -> socket.socket:
    s = socket.socket(socket.AF_INET)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", 0))
    return s


async def main() -> None:
    cache = tlspoc.LeafCache(OUT / "ca", report)
    report({"event": "ca", "created": cache.ca_created, "ms": round(cache.ca_ms, 3)})
    servers, tasks, ports = [], [], {}
    specs = [("http", app, None, None),
             ("https", app, None, tlspoc.https_protocol(cache, report)),
             ("https_uvicorn", app, cache.default, tlspoc.uvicorn_ssl_protocol()),
             ("proxy", tlspoc.absolute_form(app), None, tlspoc.proxy_protocol(cache, report))]
    for name, asgi, ctx, proto in specs:
        sock = bind()
        ports[name] = sock.getsockname()[1]
        kw: dict[str, Any] = {"http": proto} if proto else {}
        config = uvicorn.Config(asgi, lifespan="off", log_level="warning", server_header=False,
                                timeout_graceful_shutdown=3, **kw)
        config.load()
        config.ssl = ctx  # after load(): load() resets it when no cert files are configured
        server = Server(config)
        servers.append(server)
        tasks.append(asyncio.create_task(server.serve(sockets=[sock])))
    while not all(s.started for s in servers):
        await asyncio.sleep(0.01)
    (OUT / "ready.json").write_text(json.dumps({"ports": ports, "pid": __import__("os").getpid(),
                                                "uvicorn": uvicorn.__version__}))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, stop.set)
    loop.add_signal_handler(signal.SIGINT, stop.set)
    await stop.wait()
    t0 = time.perf_counter()
    report({"event": "shutdown_start"})
    for s in servers:
        s.should_exit = True
    await asyncio.gather(*tasks, return_exceptions=True)
    cache.close()
    report({"event": "shutdown_done", "ms": round((time.perf_counter() - t0) * 1000, 1)})


if __name__ == "__main__":
    asyncio.run(main())
