"""Runs inside a pod: each check prints ok/fail and the time it took (JSON on the last line)."""
import json, socket, ssl, sys, time, urllib.error, urllib.request

out = {}

def check(name, fn):
    t0 = time.monotonic()
    try:
        detail = fn()
        out[name] = {"ok": True, "s": round(time.monotonic() - t0, 2), "detail": str(detail)[:120]}
    except Exception as e:  # noqa: BLE001
        out[name] = {"ok": False, "s": round(time.monotonic() - t0, 2),
                     "detail": f"{type(e).__name__}: {e}"[:160]}

def dns(n):
    return sorted({a[4][0] for a in socket.getaddrinfo(n, None, proto=socket.IPPROTO_TCP)})

def tcp(host, port, timeout=5):
    socket.create_connection((host, port), timeout=timeout).close()
    return "connected"

def tls_ip(ip):
    ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
    with socket.create_connection((ip, 443), timeout=5) as s:
        with ctx.wrap_socket(s) as t:
            return t.version()

def http(url):
    try:
        with urllib.request.urlopen(url, timeout=8) as r:
            return r.status
    except urllib.error.HTTPError as e:  # any HTTP answer means the request got through
        return e.code

def udp_dns(server, name):
    q = b"\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00" + b"".join(
        bytes([len(p)]) + p.encode() for p in name.split(".")) + b"\x00\x00\x01\x00\x01"
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(3)
    s.sendto(q, (server, 53)); data = s.recv(512); return f"{len(data)} bytes rcode={data[3] & 15}"

args = sys.argv[1:]
spec = dict(a.split("=", 1) for a in args)
check("dns example.com", lambda: dns("example.com"))
check("http example.com", lambda: http("http://example.com/"))
check("https 1.1.1.1", lambda: tls_ip("1.1.1.1"))
if spec.get("allowed"):
    check(f"http {spec['allowed']}", lambda: http(f"http://{spec['allowed']}/"))
check(f"tcp {spec['other']}:8080", lambda: tcp(spec["other"], 8080))
check(f"tcp {spec['node']}:6443", lambda: tcp(spec["node"], 6443))
check(f"udp-dns gateway {spec['gw']}", lambda: udp_dns(spec["gw"], spec["other"]))
if spec.get("nodeport"):
    check(f"tcp nodeport {spec['nodeport']}", lambda: tcp(*spec["nodeport"].rsplit(":", 1)))
check("tcp6 2606:4700:4700::1111", lambda: tcp("2606:4700:4700::1111", 443, 3))
print(json.dumps(out))
