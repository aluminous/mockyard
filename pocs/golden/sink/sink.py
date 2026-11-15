"""Recording HTTP sink for the Spinnaker golden capture.

Runs in-cluster (python:3.12-alpine, stdlib only). Every request except the
control endpoints is stored with arrival time, method, path, query, headers in
received order (original case) and the raw body.

Control endpoints:
  GET    /_requests?since=<seq>&prefix=<path-prefix>   recorded requests (JSON)
  DELETE /_requests                                    clear the journal
  POST   /_control  {"prefix": "/echo/toggle", "mode": "ok|status|drop|slow",
                     "status": 500, "seconds": 5}         per-prefix behaviour rule
  DELETE /_control                                     remove all rules

Built-in path behaviour (when no rule matches):
  /hook/status/<code>[/...]   respond <code> with a small JSON body
  /hook/slow/<seconds>[/...]  sleep, then 200
  /hook/drop[/...]            close the connection without a response
  anything else               200 {"accepted": true, ...}
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import urllib.error
import urllib.request
import sys
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

# Proxy mode (golden capture session 2): with UPSTREAM set, every non-control request is
# forwarded unchanged to UPSTREAM and the exchange (request + upstream response) is journaled.
UPSTREAM = os.environ.get("UPSTREAM", "").rstrip("/")

LOCK = threading.Lock()
# Index only (seq, path, file offset, length); full entries live in JOURNAL_FILE as JSON lines
# so large Echo payloads do not accumulate in memory.
JOURNAL: list[tuple[int, str, int, int]] = []
JOURNAL_FILE = "/data/journal.jsonl"
RULES: dict[str, dict] = {}
SEQ = 0


def _now() -> tuple[float, str]:
    t = time.time()
    return t, datetime.fromtimestamp(t, UTC).isoformat(timespec="milliseconds")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "golden-sink/1"

    def log_message(self, fmt: str, *args: object) -> None:  # noqa: D401
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def _read_body(self) -> bytes:
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            chunks = []
            while True:
                size_line = self.rfile.readline().strip()
                size = int(size_line.split(b";")[0], 16)
                if size == 0:
                    self.rfile.readline()
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.readline()
            return b"".join(chunks)
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def _send(self, status: int, payload: object, headers: dict | None = None) -> None:
        body = json.dumps(payload, indent=2).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _handle(self) -> None:
        global SEQ
        received, received_iso = _now()
        url = urlsplit(self.path)
        body = self._read_body()

        if url.path == "/_requests":
            if self.command == "DELETE":
                with LOCK:
                    JOURNAL.clear()
                    open(JOURNAL_FILE, "w").close()
                self._send(200, {"cleared": True})
                return
            q = parse_qs(url.query)
            since = int(q.get("since", ["0"])[0])
            prefix = q.get("prefix", [""])[0]
            contains = q.get("contains", [""])[0]
            with LOCK:
                picked = [(o, n) for seq, path, o, n in sorted(JOURNAL) if seq > since and path.startswith(prefix)]
                last = SEQ
            # NDJSON stream: first line {"lastSeq": N}, then one recorded request per line.
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            self.wfile.write((json.dumps({"lastSeq": last}) + "\n").encode())
            with open(JOURNAL_FILE, "rb") as fh:
                for offset, length in picked:
                    fh.seek(offset)
                    line = fh.read(length)
                    if contains and contains.encode() not in line:
                        continue
                    self.wfile.write(line)
            return
        if url.path == "/_control":
            if self.command == "DELETE":
                with LOCK:
                    RULES.clear()
                self._send(200, {"rules": {}})
                return
            if self.command == "POST":
                rule = json.loads(body or b"{}")
                with LOCK:
                    if rule.get("mode", "ok") == "ok":
                        RULES.pop(rule["prefix"], None)
                    else:
                        RULES[rule["prefix"]] = rule
                    snapshot = dict(RULES)
                self._send(200, {"rules": snapshot})
                return
            with LOCK:
                snapshot = dict(RULES)
            self._send(200, {"rules": snapshot})
            return

        text = body.decode("utf-8", errors="replace")
        try:
            parsed = json.loads(text) if text else None
        except ValueError:
            parsed = None
        with LOCK:
            SEQ += 1
            seq = SEQ
            rule = None
            for prefix, candidate in RULES.items():
                if url.path.startswith(prefix):
                    rule = candidate
            entry = {
                "seq": seq,
                "receivedAt": received,
                "receivedAtIso": received_iso,
                "client": self.client_address[0],
                "httpVersion": self.request_version,
                "method": self.command,
                "path": url.path,
                "query": url.query,
                "headers": [[k, v] for k, v in self.headers.items()],
                "bodyText": text,
                "bodyIsJson": parsed is not None,
            }

        if UPSTREAM:
            self._proxy(entry, seq, body, url)
            return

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

        entry["responseMode"] = mode
        entry["responseStatus"] = None if mode == "drop" else (status if mode == "status" else 200)
        line = (json.dumps(entry) + "\n").encode()
        with LOCK:
            with open(JOURNAL_FILE, "ab") as fh:
                offset = fh.tell()
                fh.write(line)
            JOURNAL.append((seq, url.path, offset, len(line)))
        del entry, parsed, text, body
        if mode == "drop":
            self.close_connection = True
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            return
        if mode == "slow":
            time.sleep(seconds)
            status = 200
        if mode == "status":
            self._send(status, {"error": f"golden sink forced status {status}", "seq": seq})
            return
        self._send(status, {"accepted": True, "seq": seq, "path": url.path,
                            "echo": {"method": self.command, "query": url.query}})

    def _proxy(self, entry: dict, seq: int, body: bytes, url) -> None:
        req = urllib.request.Request(UPSTREAM + self.path, data=body or None, method=self.command)
        for key, value in self.headers.items():
            if key.lower() not in {"host", "connection", "content-length", "transfer-encoding"}:
                req.add_header(key, value)
        started = time.time()
        try:
            with urllib.request.urlopen(req, timeout=600) as resp:
                status, headers, data = resp.status, resp.getheaders(), resp.read()
        except urllib.error.HTTPError as err:
            status, headers, data = err.code, list(err.headers.items()), err.read()
        except Exception as exc:  # upstream unreachable
            status, headers, data = 502, [("Content-Type", "text/plain")], repr(exc).encode()
        try:
            text = data.decode("utf-8")
            rec_body = {"text": text} if len(data) <= 4 * 1024 * 1024 else {"truncatedText": text[:65536]}
        except UnicodeDecodeError:
            rec_body = {"binaryBase64Prefix": base64.b64encode(data[:4096]).decode()}
        entry["responseMode"] = "proxy"
        entry["responseStatus"] = status
        entry["upstream"] = UPSTREAM
        entry["upstreamElapsedMs"] = round((time.time() - started) * 1000, 1)
        entry["response"] = {"status": status, "headers": [[k, v] for k, v in headers],
                             "length": len(data), "sha256": hashlib.sha256(data).hexdigest(), **rec_body}
        line = (json.dumps(entry) + "\n").encode()
        with LOCK:
            with open(JOURNAL_FILE, "ab") as fh:
                offset = fh.tell()
                fh.write(line)
            JOURNAL.append((seq, url.path, offset, len(line)))
        self.send_response(status)
        for key, value in headers:
            if key.lower() not in {"transfer-encoding", "connection", "content-length"}:
                self.send_header(key, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = _handle


def main() -> None:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
    open(JOURNAL_FILE, "w").close()
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.daemon_threads = True
    print(f"golden sink listening on {port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
