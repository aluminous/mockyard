"""mockyard dev preload for Python (PoC). Loaded by any Python process that has this directory on
PYTHONPATH (site imports `sitecustomize` at startup), including child processes.

Active only when MOCKYARD_DEV_AGENT=127.0.0.1:<port> is set. Mechanism:
  * socket.getaddrinfo / gethostbyname(_ex): names are resolved by the bridge SERVER (pod resolver:
    cluster DNS, pod search domains and ndots); fallback to the laptop resolver on NXDOMAIN.
  * socket.socket.connect/connect_ex/sendto/recvfrom*/getpeername: a destination that belongs to the
    cluster (addresses learned from remote resolution, the cluster CIDRs) or any DNS server
    (port 53) is rewritten to a local forwarder port the agent allocates per destination
    (TCP and UDP). Replies on UDP are given back with the original source address.
  * listen(): reported to the agent (port discovery for the inbound direction).
  * one generic switch: modules named in MOCKYARD_DEV_HIDE (default "uvloop") cannot be imported,
    so "use it if installed" code falls back to the standard library.
  * diagnostics: a warning when a known native-networking module is imported.
"""
import os
import sys

_AGENT = os.environ.get("MOCKYARD_DEV_AGENT")


def _install():
    import _socket
    import ipaddress
    import json
    import socket
    import threading
    import urllib.parse

    ah, ap = _AGENT.rsplit(":", 1)
    agent_addr = (ah, int(ap))
    verbose = os.environ.get("MOCKYARD_DEV_VERBOSE") == "1"

    def note(msg):
        if verbose:
            print(f"[mockyard-dev pid {os.getpid()}] {msg}", file=sys.stderr, flush=True)

    def api(call, **q):
        # raw _socket: never goes through the patched methods
        s = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
        s.settimeout(20)
        try:
            s.connect(agent_addr)
            s.sendall(f"GET /_mockyard/{call}?{urllib.parse.urlencode(q)} HTTP/1.0\r\n\r\n".encode())
            data = b""
            while True:
                d = s.recv(65536)
                if not d:
                    break
                data += d
        finally:
            s.close()
        return json.loads(data.split(b"\r\n\r\n", 1)[1])

    def warn(msg):
        print(f"[mockyard-dev] WARNING: {msg}", file=sys.stderr, flush=True)
        try:
            api("event", msg=msg, pid=os.getpid())
        except Exception:
            pass

    try:
        cfg = api("config")
    except OSError as e:
        print(f"[mockyard-dev] agent at {_AGENT} not reachable ({e}); bridge disabled", file=sys.stderr)
        return
    laptop_dns = set(cfg["laptop_dns"])
    cidrs = [ipaddress.ip_network(c) for c in cfg["remote_cidrs"]]
    pod = cfg["pod_resolv"]
    remote_ips = set()
    lock = threading.Lock()
    resolve_cache = {}
    fwd = {}  # (proto, ip, port) -> local port
    rev = {}  # (proto, local port) -> (ip, port)
    direct_names = {"localhost"} | set(filter(None, os.environ.get("MOCKYARD_DEV_DIRECT", "").split(",")))

    _orig = {n: getattr(socket, n) for n in ("getaddrinfo", "gethostbyname", "gethostbyname_ex")}
    S = socket.socket
    _orig_m = {n: getattr(S, n) for n in ("connect", "connect_ex", "sendto", "recvfrom", "recvfrom_into",
                                          "recvmsg", "getpeername", "listen")}

    def is_ip(h):
        try:
            ipaddress.ip_address(h.split("%")[0])
            return True
        except ValueError:
            return False

    def remote_resolve(host):
        """-> list of addresses resolved by the server, or None (not known there)."""
        with lock:
            if host in resolve_cache:
                return resolve_cache[host]
        try:
            addrs = api("resolve", host=host).get("addrs")
        except OSError:
            addrs = None
        with lock:
            resolve_cache[host] = addrs
            if addrs:
                remote_ips.update(addrs)
        note(f"resolve {host} -> {addrs}")
        return addrs

    def route(ip, port, proto):
        """-> local forwarder port, or None for a direct connection."""
        try:
            a = ipaddress.ip_address(ip.split("%")[0])
        except ValueError:
            return None
        if a.is_loopback or a.is_unspecified:
            return None
        if not (port == 53 or ip in remote_ips or any(a in n for n in cidrs)):
            return None
        key = (proto, ip, port)
        with lock:
            if key in fwd:
                return fwd[key]
        res = api("route", ip=ip, port=port, proto=proto)
        lp = res.get("port")
        if lp:
            with lock:
                fwd[key] = lp
                rev[(proto, lp)] = (ip, port)
            note(f"{proto} {ip}:{port} -> 127.0.0.1:{lp} (route {res['route']})")
        return lp

    # ---------------- name resolution ----------------
    def getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        h = host.decode() if isinstance(host, bytes) else host
        if (not h or is_ip(h) or h.lower() in direct_names or h.lower().endswith(".localhost")
                or flags & socket.AI_NUMERICHOST):
            return _orig["getaddrinfo"](host, port, family, type, proto, flags)
        addrs = remote_resolve(h)
        if not addrs:
            return _orig["getaddrinfo"](host, port, family, type, proto, flags)
        if isinstance(port, (str, bytes)):
            p = port.decode() if isinstance(port, bytes) else port
            port = int(p) if p.isdigit() else socket.getservbyname(p)
        port = port or 0
        out = []
        for a in addrs:
            fam = socket.AF_INET6 if ":" in a else socket.AF_INET
            if family not in (0, socket.AF_UNSPEC, fam):
                continue
            for st, pr in ((socket.SOCK_STREAM, socket.IPPROTO_TCP), (socket.SOCK_DGRAM, socket.IPPROTO_UDP)):
                if type and type != st:
                    continue
                if proto and proto != pr:
                    continue
                sa = (a, port) if fam == socket.AF_INET else (a, port, 0, 0)
                out.append((fam, st, pr, h if (flags & socket.AI_CANONNAME and not out) else "", sa))
        if not out:
            raise socket.gaierror(socket.EAI_NONAME, "nodename nor servname provided, or not known")
        return out

    def gethostbyname(host):
        for fam, *_, sa in getaddrinfo(host, 0, socket.AF_INET, socket.SOCK_STREAM):
            return sa[0]

    def gethostbyname_ex(host):
        if is_ip(host) or remote_resolve(host) is None:
            return _orig["gethostbyname_ex"](host)
        ips = [sa[0] for *_, sa in getaddrinfo(host, 0, socket.AF_INET, socket.SOCK_STREAM)]
        return host, [], ips

    socket.getaddrinfo = getaddrinfo
    socket.gethostbyname = gethostbyname
    socket.gethostbyname_ex = gethostbyname_ex

    # ---------------- connect / datagrams ----------------
    def proto_of(sock):
        t = sock.type & 0xF  # strip SOCK_NONBLOCK/CLOEXEC flags (Linux)
        return "tcp" if t == socket.SOCK_STREAM else "udp" if t == socket.SOCK_DGRAM else None

    def loopback(sock, lp):
        return ("127.0.0.1", lp) if sock.family == socket.AF_INET else ("::ffff:127.0.0.1", lp, 0, 0)

    def rewrite(sock, address):
        if sock.family not in (socket.AF_INET, socket.AF_INET6) or not isinstance(address, tuple):
            return address
        pr = proto_of(sock)
        if pr is None:
            return address
        host, port = address[0], address[1]
        if isinstance(host, bytes):
            host = host.decode()
        if not is_ip(host):
            infos = getaddrinfo(host, port, sock.family, sock.type & 0xF)
            if not infos:
                return address
            host = infos[0][4][0]
            address = infos[0][4]
        lp = route(host, port, pr)
        return loopback(sock, lp) if lp else address

    def unrewrite(sock, addr):
        if isinstance(addr, tuple) and len(addr) >= 2 and addr[0] in ("127.0.0.1", "::ffff:127.0.0.1"):
            pr = proto_of(sock)
            orig = rev.get((pr, addr[1]))
            if orig:
                return orig if sock.family == socket.AF_INET else (orig[0], orig[1], 0, 0)
        return addr

    def connect(self, address):
        return _orig_m["connect"](self, rewrite(self, address))

    def connect_ex(self, address):
        return _orig_m["connect_ex"](self, rewrite(self, address))

    def sendto(self, data, *args):
        if len(args) == 1:
            return _orig_m["sendto"](self, data, rewrite(self, args[0]))
        return _orig_m["sendto"](self, data, args[0], rewrite(self, args[1]))

    def recvfrom(self, *a):
        d, addr = _orig_m["recvfrom"](self, *a)
        return d, unrewrite(self, addr)

    def recvfrom_into(self, *a):
        n, addr = _orig_m["recvfrom_into"](self, *a)
        return n, unrewrite(self, addr)

    def recvmsg(self, *a):
        d, anc, fl, addr = _orig_m["recvmsg"](self, *a)
        return d, anc, fl, unrewrite(self, addr)

    def getpeername(self):
        return unrewrite(self, _orig_m["getpeername"](self))

    reported = set()

    def report_listen(port, host, how):
        key = (port, how)
        if key in reported:
            return
        reported.add(key)
        try:
            api("listen", port=port, host=host, pid=os.getpid(), how=how)
        except OSError:
            pass

    def listen(self, *a):
        r = _orig_m["listen"](self, *a)
        if self.family in (socket.AF_INET, socket.AF_INET6) and proto_of(self) == "tcp":
            h, p = self.getsockname()[:2]
            report_listen(p, h, "socket.listen")
        return r

    for name, fn in (("connect", connect), ("connect_ex", connect_ex), ("sendto", sendto),
                     ("recvfrom", recvfrom), ("recvfrom_into", recvfrom_into), ("recvmsg", recvmsg),
                     ("getpeername", getpeername), ("listen", listen)):
        setattr(S, name, fn)

    # ---------------- post-import hooks ----------------
    import importlib.abc
    import importlib.machinery

    hooks = {}
    hidden = set()
    announced = set()

    class Finder(importlib.abc.MetaPathFinder):
        def find_spec(self, name, path, target=None):
            if name in hidden:
                if name not in announced:
                    announced.add(name)
                    print(f"[mockyard-dev] {name} is hidden in dev mode (MOCKYARD_DEV_HIDE); code that uses it "
                          f"if installed falls back to the standard library", file=sys.stderr, flush=True)
                raise ModuleNotFoundError(f"No module named '{name}' (hidden by mockyard dev)", name=name)
            if name not in hooks:
                return None
            for f in sys.meta_path:
                if f is self or not hasattr(f, "find_spec"):
                    continue
                spec = f.find_spec(name, path, target)
                if spec is not None and spec.loader is not None:
                    orig_exec = spec.loader.exec_module

                    def exec_module(module, _orig=orig_exec, _name=name):
                        _orig(module)
                        hooks[_name](module)

                    spec.loader.exec_module = exec_module
                    return spec
            return None

    sys.meta_path.insert(0, Finder())

    # uvloop: resolves and connects in C. EVALUATION ONLY (MOCKYARD_DEV_UVLOOP=patch-eval): wrap the
    # Python-visible Loop methods to see whether that would work. Not the recommended mechanism.
    uv_mode = os.environ.get("MOCKYARD_DEV_UVLOOP", "")

    def patch_uvloop(mod):
        L = mod.Loop
        o_gai, o_cc = L.getaddrinfo, L.create_connection
        o_dg, o_sc, o_cs = L.create_datagram_endpoint, L.sock_connect, L.create_server

        async def u_getaddrinfo(self, host, port, *, family=0, type=0, proto=0, flags=0):
            return await self.run_in_executor(None, getaddrinfo, host, port, family, type, proto, flags)

        def tcp_target(host, port):
            h = host.decode() if isinstance(host, bytes) else host
            ip = h
            if not is_ip(h):
                if h.lower() in direct_names:
                    return None
                addrs = remote_resolve(h)
                if not addrs:
                    return None
                ip = addrs[0]
            lp = route(ip, int(port), "tcp")
            return ("127.0.0.1", lp) if lp else None

        async def u_create_connection(self, protocol_factory, host=None, port=None, *, ssl=None,
                                      server_hostname=None, sock=None, **kw):
            if sock is None and host is not None and not isinstance(host, (list, tuple)):
                t = await self.run_in_executor(None, tcp_target, host, port)
                if t:
                    if ssl and server_hostname is None:
                        server_hostname = host
                    host, port = t
            if ssl:
                kw["server_hostname"] = server_hostname
            return await o_cc(self, protocol_factory, host, port, ssl=ssl, sock=sock, **kw)

        async def u_sock_connect(self, sock, address):
            address = await self.run_in_executor(None, rewrite, sock, address)
            return await o_sc(self, sock, address)

        class _TransportProxy:
            def __init__(self, tr, dst_map):
                self._tr, self._map = tr, dst_map

            def sendto(self, data, addr=None):
                if addr is not None:
                    s = self._tr.get_extra_info("socket")
                    fam = s.family if s is not None else socket.AF_INET
                    lp = route(addr[0], addr[1], "udp") if is_ip(addr[0]) else None
                    if lp:
                        addr = ("127.0.0.1", lp) if fam == socket.AF_INET else ("::ffff:127.0.0.1", lp, 0, 0)
                return self._tr.sendto(data, addr)

            def __getattr__(self, n):
                return getattr(self._tr, n)

        async def u_create_datagram_endpoint(self, protocol_factory, local_addr=None, remote_addr=None, **kw):
            if remote_addr is not None:
                h, p = remote_addr[0], remote_addr[1]
                if not is_ip(h):
                    addrs = await self.run_in_executor(None, remote_resolve, h)
                    if addrs:
                        h = addrs[0]
                lp = await self.run_in_executor(None, route, h, p, "udp") if is_ip(h) else None
                if lp:
                    remote_addr = ("127.0.0.1", lp)

            def factory():
                proto = protocol_factory()
                o_made, o_recv = proto.connection_made, proto.datagram_received

                def made(tr):
                    o_made(_TransportProxy(tr, rev))

                def recv(data, addr):
                    if isinstance(addr, tuple) and addr[0] in ("127.0.0.1", "::ffff:127.0.0.1"):
                        addr = rev.get(("udp", addr[1]), addr)
                    o_recv(data, addr)

                proto.connection_made, proto.datagram_received = made, recv
                return proto

            tr, proto = await o_dg(self, factory, local_addr=local_addr, remote_addr=remote_addr, **kw)
            return tr, proto

        async def u_create_server(self, *a, **kw):
            srv = await o_cs(self, *a, **kw)
            for s in srv.sockets:
                if s.family in (socket.AF_INET, socket.AF_INET6):
                    h, p = s.getsockname()[:2]
                    report_listen(p, h, "uvloop.create_server")
            return srv

        L.getaddrinfo = u_getaddrinfo
        L.create_connection = u_create_connection
        L.sock_connect = u_sock_connect
        L.create_datagram_endpoint = u_create_datagram_endpoint
        L.create_server = u_create_server
        note("uvloop patched")

    # ONE generic switch: modules listed in MOCKYARD_DEV_HIDE (default: uvloop) are made
    # unimportable, so frameworks that "use it if installed" (uvicorn --loop auto, aiohttp's default
    # resolver with aiodns) fall back to the standard library path that the socket patch covers.
    for m in filter(None, os.environ.get("MOCKYARD_DEV_HIDE", "uvloop").split(",")):
        hidden.add(m.strip())
    if uv_mode == "patch-eval":  # evaluation only, not recommended (per-library patch)
        hidden.discard("uvloop")
        hooks["uvloop"] = patch_uvloop
    # Diagnostics only (no behaviour change): native-networking modules that bypass the bridge.
    native = {"uvloop": "uvloop resolves and connects in C",
              "pycares": "c-ares (pycares/aiodns) sends its own DNS queries from C",
              "grpc": "the gRPC C core resolves and connects in C (set grpc_proxy to use the bridge)"}
    for mod, why in native.items():
        if mod not in hidden and mod not in hooks and not (mod == "grpc" and os.environ.get("grpc_proxy")):
            hooks[mod] = (lambda m, _why=why: warn(f"{m.__name__} imported: {_why}; its traffic bypasses the dev bridge"))

    note(f"active: agent {_AGENT}, cidrs {cfg['remote_cidrs']}, laptop resolvers {sorted(laptop_dns)}")


if _AGENT:
    _install()
    del _install
