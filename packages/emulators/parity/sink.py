"""A local replica of the golden capture's recording sink (``pocs/golden/sink/sink.py``).

Same response behaviour, so webhook-stage contexts can be compared with the recordings:

* ``/hook/status/<code>[/...]``: that status with ``{"error": "golden sink forced status
  <code>", "seq": n}``;
* ``/hook/slow/<seconds>[/...]``: sleep (times ``scale``), then 200; at or beyond
  ``hold_at`` seconds (the webhook read timeout) the sink does not answer at all until it is
  shut down, so the client's timeout decides deterministically (real Spinnaker: slow/20 and
  slow/150 timed out, slow/10 succeeded). With ``scale=0`` shorter delays answer at once;
* ``/hook/drop[/...]``: close the connection without a response;
* anything else: 200 ``{"accepted": true, "seq": n, "path": ..., "echo": {method, query}}``;
* ``rules[prefix] = {"mode": "status"|"drop"|"slow", ...}`` as the sink's ``/_control``;
* ``files[path]`` (text or bytes) serves manifests for ``http/file`` artifacts and the files of
  a git repository (git's dumb HTTP protocol), 404 otherwise;
* ``recorded`` (exchanges ``{method, path, headers, response}``) is answered as recorded,
  matched by method, path with query, and ``Accept``.

Bodies are ``json.dumps(payload, indent=2)`` as the original sends them.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit


class GoldenSink:
    def __init__(self, scale: float = 1.0, *, hold_at: float | None = None) -> None:
        self.scale = scale
        self.hold_at = hold_at
        self.released = threading.Event()
        self.lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        self.rules: dict[str, dict[str, Any]] = {}
        self.files: dict[str, str | bytes] = {}
        self.recorded: list[dict[str, Any]] = []
        self.seq = 0
        sink = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            server_version = "golden-sink/1"

            def log_message(self, fmt: str, *args: object) -> None:
                return

            def _body(self) -> bytes:
                length = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(length) if length else b""

            def _send(self, status: int, payload: object) -> None:
                body = json.dumps(payload, indent=2).encode()
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:  # the client gave up (timeout): nothing to answer
                    self.close_connection = True

            def _handle(self) -> None:
                url = urlsplit(self.path)
                body = self._body()
                known = next((r for r in sink.recorded if (r["method"], r["path"]) == (
                    self.command, self.path) and dict(r["headers"]).get("Accept")
                    == self.headers.get("Accept")), None)
                if known is not None:
                    with sink.lock:
                        sink.requests.append(self._entry(url, body, 200, "recorded"))
                    data = known["response"]["body"].encode()
                    self.send_response(known["response"]["status"])
                    self.send_header("Content-Type", dict(known["response"]["headers"])[
                        "content-type"])
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if self.command == "GET" and url.path in sink.files:
                    data = sink.files[url.path]
                    data = data.encode() if isinstance(data, str) else data
                    with sink.lock:
                        sink.requests.append(self._entry(url, b"", 200, "file"))
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if self.command == "GET" and (url.path.startswith("/files/")
                                              or "/raw/" in url.path or ".git/" in url.path):
                    with sink.lock:
                        sink.requests.append(self._entry(url, b"", 404, "file"))
                    self._send(404, {"error": "not found"})
                    return
                with sink.lock:
                    sink.seq += 1
                    seq = sink.seq
                    rule = None
                    for prefix, candidate in sink.rules.items():
                        if url.path.startswith(prefix):
                            rule = candidate
                mode, status, seconds = "ok", 200, 0.0
                parts = [p for p in url.path.split("/") if p]
                if rule:
                    mode = rule.get("mode", "ok")
                    status = int(rule.get("status", 500))
                    seconds = float(rule.get("seconds", 0))
                elif len(parts) >= 3 and parts[0] == "hook" and parts[1] == "status":
                    mode, status = "status", int(parts[2])
                elif len(parts) >= 3 and parts[0] == "hook" and parts[1] == "slow":
                    mode, seconds = "slow", float(parts[2])
                elif len(parts) >= 2 and parts[0] == "hook" and parts[1] == "drop":
                    mode = "drop"
                entry = self._entry(url, body, None if mode == "drop" else
                                    (status if mode == "status" else 200), mode)
                entry["seq"] = seq
                with sink.lock:
                    sink.requests.append(entry)
                if mode == "drop":
                    self.close_connection = True
                    try:
                        self.connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    return
                if mode == "slow":
                    if sink.hold_at is not None and seconds >= sink.hold_at:
                        sink.released.wait(120)
                        self.close_connection = True
                        return
                    time.sleep(seconds * sink.scale)
                    status = 200
                if mode == "status":
                    self._send(status, {"error": f"golden sink forced status {status}",
                                        "seq": seq})
                    return
                self._send(status, {"accepted": True, "seq": seq, "path": url.path,
                                    "echo": {"method": self.command, "query": url.query}})

            def _entry(self, url: Any, body: bytes, status: int | None,
                       mode: str) -> dict[str, Any]:
                text = body.decode("utf-8", errors="replace")
                try:
                    parsed = json.loads(text) if text else None
                except ValueError:
                    parsed = None
                return {"receivedAt": time.time(), "method": self.command, "path": url.path,
                        "query": url.query, "headers": [[k, v] for k, v in self.headers.items()],
                        "bodyText": text, "bodyJson": parsed, "responseMode": mode,
                        "responseStatus": status}

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _handle

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def __enter__(self) -> GoldenSink:
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.released.set()
        self.server.shutdown()
        self.server.server_close()

    def clear(self) -> None:
        with self.lock:
            self.requests.clear()
            self.rules.clear()
            self.files.clear()
            self.recorded.clear()

    def received(self, prefix: str = "") -> list[dict[str, Any]]:
        with self.lock:
            return [r for r in self.requests if r["path"].startswith(prefix)]
