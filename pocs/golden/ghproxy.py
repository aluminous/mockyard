"""Host-side recording reverse proxy in front of the GHES emulator (stdlib only).

    python ghproxy.py <listen-port> <upstream-base-url> <journal.json>

Every request is forwarded unchanged (Host header preserved, so the emulator builds
URLs such as download_url against the proxy) and appended to the journal with its
headers, body and the upstream response status/headers/body.
"""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOCK = threading.Lock()
JOURNAL: list[dict] = []


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: object) -> None:
        pass

    def _handle(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        req = urllib.request.Request(UPSTREAM + self.path, data=body or None, method=self.command)
        for k, v in self.headers.items():
            if k.lower() not in {"connection", "accept-encoding"}:
                req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                status, headers, data = resp.status, resp.getheaders(), resp.read()
        except urllib.error.HTTPError as err:
            status, headers, data = err.code, err.headers.items(), err.read()
        entry = {
            "receivedAt": time.time(), "method": self.command, "path": self.path,
            "headers": [[k, v] for k, v in self.headers.items()],
            "body": body.decode("utf-8", "replace"),
            "response": {"status": status, "headers": [[k, v] for k, v in headers],
                         "body": data.decode("utf-8", "replace")},
        }
        with LOCK:
            JOURNAL.append(entry)
            with open(OUT, "w") as fh:
                json.dump(JOURNAL, fh, indent=2)
        self.send_response(status)
        for k, v in headers:
            if k.lower() not in {"transfer-encoding", "connection", "content-length"}:
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = _handle


if __name__ == "__main__":
    PORT, UPSTREAM, OUT = int(sys.argv[1]), sys.argv[2].rstrip("/"), sys.argv[3]
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
