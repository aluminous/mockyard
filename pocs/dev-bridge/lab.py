"""Process/port/cert plumbing shared by run.py and the test modules."""
import atexit
import json
import os
import signal
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "out")
VENV_PY = os.path.join(OUT, "venv", "bin", "python")
SYS_PY = sys.executable
PROCS = []


def port_free(p):
    for typ in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
        s = socket.socket(socket.AF_INET, typ)
        try:
            s.bind(("127.0.0.1", p))
        except OSError:
            return False
        finally:
            s.close()
    return True


_next = [47100]


def ports(n):
    out = []
    while len(out) < n:
        p = _next[0]
        _next[0] += 1
        if p > 48999:
            raise RuntimeError("ran out of ports")
        if port_free(p):
            out.append(p)
    return out


def start(name, argv, env=None, cwd=None, log=None):
    logf = open(log or os.path.join(OUT, "logs", f"{name}.log"), "ab")
    e = dict(os.environ)
    e.pop("MOCKYARD_DEV_AGENT", None)
    e.update(env or {})
    p = subprocess.Popen(argv, env=e, cwd=cwd or HERE, stdout=logf, stderr=subprocess.STDOUT,
                         start_new_session=True)
    p.name = name
    PROCS.append(p)
    return p


def stop(p, sig=signal.SIGTERM):
    try:
        os.killpg(p.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        p.wait(5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        p.wait(5)
    if p in PROCS:
        PROCS.remove(p)


def stop_all():
    for p in list(PROCS):
        stop(p)


atexit.register(stop_all)


def _sig(signum, frame):
    stop_all()
    sys.exit(130)


signal.signal(signal.SIGTERM, _sig)
signal.signal(signal.SIGINT, _sig)


def wait_port(port, timeout=20, proc=None):
    t = time.time() + timeout
    while time.time() < t:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"{proc.name} exited with {proc.returncode}")
        try:
            socket.create_connection(("127.0.0.1", port), 0.5).close()
            return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError(f"port {port} not listening after {timeout}s")


def gen_certs(d):
    os.makedirs(d, exist_ok=True)
    if os.path.exists(os.path.join(d, "server.crt")):
        return
    sans = ("DNS:target-a-control-plane,DNS:catalog.corp.test,DNS:ghes.acme.test,DNS:gate,"
            "DNS:gate.default.svc.cluster.local,DNS:kubernetes.default.svc.cluster.local,DNS:grpc.corp.test")

    def run(*a):
        subprocess.run(a, cwd=d, check=True, capture_output=True)

    run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.crt",
        "-days", "2", "-subj", "/CN=mockyard dev-bridge test CA",
        "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    run("openssl", "req", "-newkey", "rsa:2048", "-nodes", "-keyout", "server.key", "-out", "server.csr",
        "-subj", "/CN=target-a-control-plane")
    with open(os.path.join(d, "ext.cnf"), "w") as f:
        f.write(f"subjectAltName={sans}\nbasicConstraints=CA:FALSE\nkeyUsage=digitalSignature,keyEncipherment\n"
                "extendedKeyUsage=serverAuth\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n")
    run("openssl", "x509", "-req", "-in", "server.csr", "-CA", "ca.crt", "-CAkey", "ca.key", "-CAcreateserial",
        "-out", "server.crt", "-days", "2", "-extfile", "ext.cnf")


class Env:
    """A fake cluster + bridge server + agent. Ports are allocated fresh."""

    CIDRS = ["10.96.0.0/16", "10.97.0.0/16", "fd00:96::/64"]

    def __init__(self, tag, inbound=(), maps=(), auto_map=False, udp_idle=60, grace=10, fake=None, port_offset=0):
        self.port_offset = port_offset
        self.tag = tag
        os.makedirs(os.path.join(OUT, "logs"), exist_ok=True)
        self.certdir = os.path.join(OUT, "certs")
        gen_certs(self.certdir)
        if fake is None:
            names = ["dns1", "dns2", "catalog", "gate", "ghes", "targeta", "echo", "eofsha", "udpecho", "grpc"]
            self.fp = dict(zip(names, ports(len(names))))
            self.fp["certdir"] = self.certdir
            self.fakecfg = os.path.join(OUT, f"fake-{tag}.json")
            json.dump(self.fp, open(self.fakecfg, "w"))
            self.fake_proc = start(f"fakecluster-{tag}", [SYS_PY, "fakecluster.py", self.fakecfg])
            self.grpc_proc = start(f"grpc-{tag}", [VENV_PY, "grpc_target.py", str(self.fp["grpc"])])
            for k in ("catalog", "targeta", "echo"):
                wait_port(self.fp[k], proc=self.fake_proc)
            wait_port(self.fp["grpc"], proc=self.grpc_proc)
        else:
            self.fp, self.fake_proc = fake.fp, None
        fp = self.fp
        L = "127.0.0.1"
        self.server_fake = {
            "tcp": {"10.96.0.10:53": f"{L}:{fp['dns1']}", "10.97.0.53:53": f"{L}:{fp['dns2']}",
                    "10.96.0.11:80": f"{L}:{fp['catalog']}", "10.96.0.12:80": f"{L}:{fp['gate']}",
                    "10.96.0.13:80": f"{L}:{fp['ghes']}", "10.96.0.14:6443": f"{L}:{fp['targeta']}",
                    "10.96.0.1:443": f"{L}:{fp['targeta']}", "10.96.0.15:7": f"{L}:{fp['echo']}",
                    "fd00:96::15:7": f"{L}:{fp['echo']}", "10.96.0.15:9": f"{L}:{fp['eofsha']}",
                    "10.96.0.16:50051": f"{L}:{fp['grpc']}"},
            "udp": {"10.96.0.10:53": f"{L}:{fp['dns1']}", "10.97.0.53:53": f"{L}:{fp['dns2']}",
                    "10.96.0.15:7": f"{L}:{fp['udpecho']}", "fd00:96::15:7": f"{L}:{fp['udpecho']}"},
            "dns_local": [L, fp["dns1"]],
            "dns_cluster_ip": ["10.96.0.10", 53],
            "resolv": {"nameservers": ["10.96.0.10"],
                       "search": ["default.svc.cluster.local", "svc.cluster.local", "cluster.local"],
                       "ndots": 5},
            "fake_prefixes": ["10.96.", "10.97.", "fd00:96:"],
        }
        self.server_fake_path = os.path.join(OUT, f"server-fake-{tag}.json")
        json.dump(self.server_fake, open(self.server_fake_path, "w"))
        self.server_port, self.agent_port = ports(2)
        self.inbound = list(inbound)
        self.maps = list(maps)
        self.auto_map = auto_map
        self.udp_idle = udp_idle
        self.grace = grace
        self.start_server()
        self.start_agent()

    def start_server(self):
        self.server = start(f"server-{self.tag}", [SYS_PY, "bridge_server.py", "--port", str(self.server_port),
                                                   "--fake-cluster", self.server_fake_path, "--grace", str(self.grace),
                                                   "--port-offset", str(self.port_offset), "--inbound", *map(str, self.inbound)])
        wait_port(self.server_port, proc=self.server)

    def start_agent(self):
        argv = [SYS_PY, "bridge_agent.py", "--server", f"127.0.0.1:{self.server_port}",
                "--proxy-port", str(self.agent_port), "--udp-idle", str(self.udp_idle),
                "--remote-cidr", *self.CIDRS]
        if self.maps:
            argv += ["--map", *self.maps]
        if self.auto_map:
            argv += ["--auto-map"]
        self.agent = start(f"agent-{self.tag}", argv)
        wait_port(self.agent_port, proc=self.agent)
        self.wait_connected()

    def wait_connected(self, timeout=15):
        t = time.time() + timeout
        while time.time() < t:
            try:
                if self.api("config")["connected"]:
                    return
            except OSError:
                pass
            time.sleep(0.1)
        raise RuntimeError("agent did not connect")

    def api(self, call, **q):
        import urllib.parse
        s = socket.create_connection(("127.0.0.1", self.agent_port), 10)
        s.sendall(f"GET /_mockyard/{call}?{urllib.parse.urlencode(q)} HTTP/1.0\r\n\r\n".encode())
        data = b""
        while True:
            d = s.recv(65536)
            if not d:
                break
            data += d
        s.close()
        return json.loads(data.split(b"\r\n\r\n", 1)[1])

    def dev_env(self, **extra):
        """What `mockyard dev` would export for a Python process."""
        e = {"MOCKYARD_DEV_AGENT": f"127.0.0.1:{self.agent_port}",
             "PYTHONPATH": os.path.join(HERE, "preload"),
             "SSL_CERT_FILE": os.path.join(self.certdir, "ca.crt"),
             "REQUESTS_CA_BUNDLE": os.path.join(self.certdir, "ca.crt")}
        e.update(extra)
        return e

    def base_env(self, **extra):
        """No bridge: only the trust settings (what the pod image would provide)."""
        e = {"SSL_CERT_FILE": os.path.join(self.certdir, "ca.crt"),
             "REQUESTS_CA_BUNDLE": os.path.join(self.certdir, "ca.crt"), "PYTHONPATH": ""}
        e.update(extra)
        return e
