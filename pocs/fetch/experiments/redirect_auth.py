#!/usr/bin/env python3
"""Does the system curl forward a bearer token across a redirect?

Two local HTTP servers: an origin on 127.0.0.1 that answers 307 to a "CDN" target, and the
target, which records the Authorization header it received. Cases: redirect to another host
(localhost vs 127.0.0.1) and to the same host on another port. Prints one line per case.
"""
import http.server
import subprocess
import sys
import threading

seen: dict[str, str] = {}


class Target(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        seen[self.path] = self.headers.get("Authorization", "<none>")
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *a):
        pass


def origin_for(target_base):
    class Origin(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(307)
            self.send_header("Location", target_base + self.path)
            self.end_headers()

        def log_message(self, *a):
            pass

    return Origin


def serve(host, handler):
    srv = http.server.ThreadingHTTPServer((host, 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def main():
    tgt = serve("127.0.0.1", Target)
    tport = tgt.server_address[1]
    cases = {
        "other-host": f"http://localhost:{tport}",
        "same-host-other-port": f"http://127.0.0.1:{tport}",
    }
    flags = {
        "-H Authorization": ["-H", "Authorization: Bearer SECRET"],
        "--oauth2-bearer": ["--oauth2-bearer", "SECRET"],
        "-H + --location-trusted": ["-H", "Authorization: Bearer SECRET", "--location-trusted"],
        "-K stdin header": ["-K", "-"],
    }
    leaked_default = False
    for cname, base in cases.items():
        org = serve("127.0.0.1", origin_for(base))
        oport = org.server_address[1]
        for fname, f in flags.items():
            path = f"/{cname}/{fname.replace(' ', '_')}"
            stdin = 'header = "Authorization: Bearer SECRET"\n' if "-K" in f else None
            subprocess.run(["curl", "-sS", "-L", "-o", "/dev/null", *f,
                            f"http://127.0.0.1:{oport}{path}"], input=stdin, text=True, check=True)
            got = seen.get(path, "<not reached>")
            print(f"{cname:22} {fname:26} target saw: {got}")
            if "trusted" not in fname and got != "<none>":
                leaked_default = True
        org.shutdown()
    tgt.shutdown()
    print("RESULT:", "LEAK without --location-trusted" if leaked_default else
          "no leak without --location-trusted")
    return 1 if leaked_default else 0


if __name__ == "__main__":
    sys.exit(main())
