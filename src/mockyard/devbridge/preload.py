"""Mockyard dev-bridge preload for Python applications. Standard library only.

Loaded by ``_site/sitecustomize.py`` in every Python process that has that directory first on
``PYTHONPATH`` (so also reload parents, workers, gunicorn and multiprocessing children, which
inherit the environment). Inert unless ``MOCKYARD_DEV_CONTROL`` names the agent's control socket.
This file runs inside the application's own interpreter (any CPython >= 3.8): it must not import
Mockyard or anything outside the standard library.

What it changes -- one layer, the standard library ``socket`` module:

* ``socket.getaddrinfo``, ``gethostbyname``, ``gethostbyname_ex``: a name is resolved by the
  server (the pod's resolver, search list and ndots). A name it knows gets a stable synthetic
  address (198.18.0.0/15); a name it does not know is resolved by the laptop.
* ``socket.socket.connect``, ``connect_ex``, ``sendto``: a TCP or UDP destination that belongs to
  the cluster (a synthetic address, the cluster CIDRs, port 53 of the laptop's DNS servers or of
  any explicitly addressed DNS server) is replaced by a local forwarder port that the agent
  allocates per destination. No proxy handshake runs in the application's socket, so non-blocking
  sockets and asyncio behave as usual.
* ``recvfrom``, ``recvfrom_into``, ``recvmsg``, ``getpeername``: the forwarder's address is
  replaced by the original destination (DNS clients check the reply's source).
* ``listen``: the port is reported to the agent (inbound port discovery).

Plus one ``sys.meta_path`` finder: modules in ``MOCKYARD_DEV_HIDE`` (default ``uvloop``) cannot
be imported, and importing a module known to bypass the socket layer (``aiodns``, ``pycares``,
``grpc``, an unhidden ``uvloop``) prints one notice. The finder only observes those modules.

Without a reachable agent the preload fails open: one line on stderr, then the laptop's network.
"""

import os
import sys

_ENV_CONTROL = "MOCKYARD_DEV_CONTROL"
_ENV_HIDE = "MOCKYARD_DEV_HIDE"
_ENV_DIRECT = "MOCKYARD_DEV_DIRECT"
_ENV_VERBOSE = "MOCKYARD_DEV_VERBOSE"
#: Notices already printed in this process tree (children inherit it and stay quiet).
_ENV_NOTICED = "MOCKYARD_DEV_NOTICED"
DEFAULT_HIDE = "uvloop"
SYNTHETIC_NET = "198.18.0.0/15"
#: Seconds to stop asking an unreachable agent before trying again.
AGENT_RETRY = 2.0
#: Seconds a "the server does not know this name" answer is cached.
NEGATIVE_TTL = 10.0

BYPASS = {
    "aiodns": "it resolves names with c-ares in C (aiohttp uses it when it is installed), so its "
              "lookups bypass the dev bridge and cluster names fail; to use the bridge, run "
              "with MOCKYARD_DEV_HIDE=uvloop,aiodns",
    "pycares": "c-ares sends its own DNS queries from C, bypassing the dev bridge; if it comes "
               "with aiodns, run with MOCKYARD_DEV_HIDE=uvloop,aiodns",
    "uvloop": "an event loop running on uvloop resolves and connects in C, so its connections "
              "bypass the dev bridge; hide it with MOCKYARD_DEV_HIDE=uvloop (the default)",
}


def _say(msg):
    try:
        sys.stderr.write(f"[mockyard-dev] {msg}\n")
        sys.stderr.flush()
    except Exception:
        pass


def _notice_once(key, msg):
    """Print ``msg`` once per process tree."""
    seen = set(filter(None, os.environ.get(_ENV_NOTICED, "").split(",")))
    if key in seen:
        return
    seen.add(key)
    os.environ[_ENV_NOTICED] = ",".join(sorted(seen))
    _say(msg)


def _split(value):
    return [p.strip() for p in (value or "").split(",") if p.strip()]


# --------------------------------------------------------------------------- import switch


class _ImportSwitch:
    """The one generic switch: hide modules, observe bypassing ones. Patches nothing."""

    def __init__(self, hidden, watched):
        self.hide_value = ",".join(hidden)
        self.hidden = frozenset(hidden)
        self.watched = dict(watched)
        self.seen = set()

    def find_spec(self, name, path=None, target=None):
        top = name.partition(".")[0]
        if top in self.hidden:
            hidden = self.hide_value
            _notice_once("hide:" + top,
                         f"{top} is hidden (MOCKYARD_DEV_HIDE={hidden}): code that uses it when "
                         "installed falls back to the standard library; set MOCKYARD_DEV_HIDE= "
                         "to allow it (its connections then bypass the dev bridge)")
            raise ModuleNotFoundError(f"No module named {name!r} (hidden by mockyard dev, "
                                      "MOCKYARD_DEV_HIDE)", name=name)
        if name in self.watched and name not in self.seen:
            self.seen.add(name)
            spec = self._find_elsewhere(name, path, target)
            noticed = os.environ.get(_ENV_NOTICED, "").split(",")
            if name == "pycares" and "bypass:aiodns" in noticed:
                return spec  # aiodns's notice already covers its c-ares binding
            if spec is not None:
                _notice_once("bypass:" + name, f"{name} is imported: {self.watched[name]}")
            return spec
        return None

    def _find_elsewhere(self, name, path, target):
        for finder in sys.meta_path:
            if finder is self or not hasattr(finder, "find_spec"):
                continue
            spec = finder.find_spec(name, path, target)
            if spec is not None:
                return spec
        return None

    def invalidate_caches(self):
        pass


def install_import_switch(environ=None):
    environ = os.environ if environ is None else environ
    hide = _split(environ.get(_ENV_HIDE, DEFAULT_HIDE))
    watched = {m: why for m, why in BYPASS.items() if m not in hide}
    proxy = environ.get("grpc_proxy") or environ.get("GRPC_PROXY")
    if proxy:
        watched["grpc"] = ("the gRPC C core does not use Python sockets; its channels reach "
                           f"the cluster through grpc_proxy={proxy} (already set; a channel "
                           "created with grpc.enable_http_proxy=0 bypasses the dev bridge)")
    else:
        watched["grpc"] = ("the gRPC C core resolves and connects in C, bypassing the dev bridge; "
                           "set grpc_proxy=http://127.0.0.1:<agent proxy port> (mockyard dev "
                           "sets it) to route its channels through the bridge")
    switch = _ImportSwitch(hide, watched)
    sys.meta_path.insert(0, switch)
    return switch


# ------------------------------------------------------------------------- socket layer


class _Bridge:
    def __init__(self, control_path):
        import _socket
        import socket
        import threading

        self._socket = _socket
        self.socket = socket
        self.control = control_path
        self.verbose = os.environ.get(_ENV_VERBOSE) == "1"
        self.lock = threading.Lock()
        self.config = None
        self.down_until = 0.0
        self.resolved = {}  # name -> (synthetic address or None, expiry or None)
        self.fwd = {}  # (proto, ip, port) -> local port
        self.rev = {}  # (proto, local port) -> (ip, port)
        self.reported = set()
        self.direct_names = set()
        self.direct_suffixes = []
        self.direct_nets = []
        self._direct = _split(os.environ.get(_ENV_DIRECT))
        self.local_names = {"localhost", "localhost.localdomain", "ip6-localhost"}
        try:
            self.local_names.add(socket.gethostname().lower())
        except Exception:
            pass
        self.orig = {n: getattr(socket, n) for n in ("getaddrinfo", "gethostbyname",
                                                    "gethostbyname_ex")}
        self.orig_m = {n: getattr(socket.socket, n) for n in (
            "connect", "connect_ex", "sendto", "recvfrom", "recvfrom_into", "recvmsg",
            "getpeername", "listen")}
        if hasattr(os, "register_at_fork"):
            os.register_at_fork(after_in_child=self._after_fork)

    def _after_fork(self):
        import threading
        self.lock = threading.Lock()

    def note(self, msg):
        if self.verbose:
            _say(f"pid {os.getpid()}: {msg}")

    # -------------------------------------------------------------- agent

    def call(self, req):
        """One request to the agent; None when it cannot be reached (fail open)."""
        import json
        import time

        if time.monotonic() < self.down_until:
            return None
        _socket = self._socket
        s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        try:
            s.settimeout(30)
            s.connect(self.control)
            s.sendall((json.dumps(req) + "\n").encode())
            data = b""
            while not data.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
            res = json.loads(data.decode() or "{}")
        except (OSError, ValueError) as e:
            self.down_until = time.monotonic() + AGENT_RETRY
            _notice_once("agent", "the dev bridge agent is not reachable at {} ({}): this "
                                  "process uses the laptop's network directly until it is back; "
                                  "start it with `python -m mockyard.devbridge.run` (or keep "
                                  "its terminal open)".format(self.control, getattr(e, "strerror",
                                                                                None) or e))
            return None
        finally:
            s.close()
        return res if isinstance(res, dict) else None

    def get_config(self):
        cfg = self.config
        if cfg is not None:
            return cfg
        import ipaddress

        res = self.call({"op": "config"})
        if res is None or "error" in res:
            return {"cidrs": [], "laptop_dns": set(), "synthetic":
                    ipaddress.ip_network(SYNTHETIC_NET), "final": False}
        cfg = {"cidrs": [ipaddress.ip_network(c) for c in res.get("cidrs", [])],
               "laptop_dns": set(res.get("laptop_dns", [])),
               "synthetic": ipaddress.ip_network(res.get("synthetic_net", SYNTHETIC_NET)),
               "final": True}
        for item in self._direct:
            try:
                self.direct_nets.append(ipaddress.ip_network(item, strict=False))
            except ValueError:
                item = item.lower().rstrip(".")
                if item.startswith("*."):
                    self.direct_suffixes.append(item[1:])
                elif item.startswith("."):
                    self.direct_suffixes.append(item)
                else:
                    self.direct_names.add(item)
        self.config = cfg
        self.note("active: control {}, cidrs {}, laptop DNS {}".format(
            self.control, [str(c) for c in cfg["cidrs"]], sorted(cfg["laptop_dns"])))
        return cfg

    # -------------------------------------------------------------- names

    def is_ip(self, host):
        import ipaddress
        try:
            ipaddress.ip_address(host.split("%", 1)[0])
            return True
        except ValueError:
            return False

    def stays_local(self, name):
        n = name.lower().rstrip(".")
        if n in self.local_names or n.endswith(".localhost"):
            return True
        self.get_config()
        return n in self.direct_names or any(n.endswith(s) for s in self.direct_suffixes)

    def remote_address(self, name):
        """The synthetic address for a name the server resolves, else None."""
        import time

        key = name.lower().rstrip(".")
        with self.lock:
            hit = self.resolved.get(key)
        if hit is not None and (hit[1] is None or hit[1] > time.monotonic()):
            return hit[0]
        res = self.call({"op": "resolve", "name": name})
        if res is None or "error" in res:
            return None  # agent or server unavailable: do not cache
        addr = res.get("address")
        with self.lock:
            self.resolved[key] = (addr, None if addr else time.monotonic() + NEGATIVE_TTL)
        self.note("resolve {} -> {}".format(name, addr or "not known in the cluster"))
        return addr

    def getaddrinfo(self, host, port, family=0, type=0, proto=0, flags=0):
        socket = self.socket
        orig = self.orig["getaddrinfo"]
        h = host.decode("idna") if isinstance(host, bytes) else host
        if (not h or flags & socket.AI_NUMERICHOST or self.is_ip(h) or self.stays_local(h)):
            return orig(host, port, family, type, proto, flags)
        addr = self.remote_address(h)
        if addr is None:
            return orig(host, port, family, type, proto, flags)
        if family not in (0, socket.AF_UNSPEC, socket.AF_INET, socket.AF_INET6):
            raise socket.gaierror(socket.EAI_FAMILY, "ai_family not supported")
        if isinstance(port, bytes):
            port = port.decode()
        if port is None or port == "":
            port = 0
        elif isinstance(port, str):
            if port.isdigit():
                port = int(port)
            elif flags & getattr(socket, "AI_NUMERICSERV", 0):
                raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
            else:
                try:
                    port = socket.getservbyname(port)
                except OSError:
                    raise socket.gaierror(socket.EAI_SERVICE, "Servname not supported for "
                                                              "ai_socktype") from None
        out = []
        fam = socket.AF_INET6 if family == socket.AF_INET6 else socket.AF_INET
        sa = (addr, port) if fam == socket.AF_INET else ("::ffff:" + addr, port, 0, 0)
        for st, pr in ((socket.SOCK_STREAM, socket.IPPROTO_TCP),
                       (socket.SOCK_DGRAM, socket.IPPROTO_UDP)):
            if type and type != st:
                continue
            if proto and proto != pr:
                continue
            canon = h if (flags & socket.AI_CANONNAME and not out) else ""
            out.append((socket.AddressFamily(fam), socket.SocketKind(st), pr, canon, sa))
        if not out:
            raise socket.gaierror(socket.EAI_SOCKTYPE, "ai_socktype not supported")
        return out

    def gethostbyname(self, host):
        if not self.is_ip(host) and not self.stays_local(host):
            addr = self.remote_address(host)
            if addr:
                return addr
        return self.orig["gethostbyname"](host)

    def gethostbyname_ex(self, host):
        if not self.is_ip(host) and not self.stays_local(host):
            addr = self.remote_address(host)
            if addr:
                return host, [], [addr]
        return self.orig["gethostbyname_ex"](host)

    # -------------------------------------------------------------- routing

    def proto_of(self, sock):
        socket = self.socket
        t = sock.type & 0xF  # strip SOCK_NONBLOCK/SOCK_CLOEXEC where they show
        if t == socket.SOCK_STREAM:
            return "tcp"
        if t == socket.SOCK_DGRAM:
            return "udp"
        return None

    def bridged(self, ip, port):
        """True when ``ip:port`` belongs to the cluster side."""
        import ipaddress

        try:
            a = ipaddress.ip_address(ip.split("%", 1)[0])
        except ValueError:
            return False
        if a.version == 6 and a.ipv4_mapped is not None:
            a = a.ipv4_mapped
        cfg = self.get_config()
        if a in cfg["synthetic"]:
            return True
        if any(a in n for n in self.direct_nets):
            return False
        if port == 53 and str(a) in cfg["laptop_dns"]:
            return True
        if a.is_loopback or a.is_unspecified:
            return False
        return port == 53 or any(a in n for n in cfg["cidrs"])

    def local_port(self, proto, ip, port):
        key = (proto, ip, port)
        with self.lock:
            lp = self.fwd.get(key)
        if lp:
            return lp
        res = self.call({"op": "route", "proto": proto, "ip": ip, "port": port})
        if res is None or "error" in res:
            import errno
            if self._synthetic(ip):
                # a synthetic address only works through the agent: fail fast, not after a
                # connect timeout to an unroutable address
                raise ConnectionRefusedError(
                    errno.ECONNREFUSED, "mockyard dev agent not reachable for {}:{} ({})".format(
                        ip, port, (res or {}).get("error", "agent down")))
            return None
        lp = res.get("local")
        if lp:
            with self.lock:
                self.fwd[key] = lp
                self.rev[(proto, lp)] = (ip, port)
            self.note(f"{proto} {ip}:{port} -> 127.0.0.1:{lp} ({res.get('target')})")
        return lp

    def _synthetic(self, ip):
        import ipaddress
        try:
            a = ipaddress.ip_address(ip.split("%", 1)[0])
        except ValueError:
            return False
        if a.version == 6 and a.ipv4_mapped is not None:
            a = a.ipv4_mapped
        return a in ipaddress.ip_network(SYNTHETIC_NET)

    def rewrite(self, sock, address):
        socket = self.socket
        if sock.family not in (socket.AF_INET, socket.AF_INET6) or not isinstance(address, tuple) \
                or len(address) < 2:
            return address
        proto = self.proto_of(sock)
        if proto is None:
            return address
        host, port = address[0], address[1]
        if isinstance(host, bytes):
            host = host.decode("idna")
        if not isinstance(host, str) or not isinstance(port, int):
            return address
        if not self.is_ip(host):
            if not host or self.stays_local(host):
                return address
            infos = self.getaddrinfo(host, port, sock.family,
                                     socket.SOCK_STREAM if proto == "tcp" else socket.SOCK_DGRAM)
            if not infos:
                return address
            address = infos[0][4]
            host = address[0]
        if not self.bridged(host, port):
            return address
        lp = self.local_port(proto, host, port)
        if not lp:
            return address
        if sock.family == socket.AF_INET:
            return ("127.0.0.1", lp)
        return ("::ffff:127.0.0.1", lp, 0, 0)

    def unrewrite(self, sock, addr):
        if not self.rev or not isinstance(addr, tuple) or len(addr) < 2:
            return addr
        if addr[0] not in ("127.0.0.1", "::ffff:127.0.0.1"):
            return addr
        orig = self.rev.get((self.proto_of(sock), addr[1]))
        if orig is None:
            return addr
        ip, port = orig
        if sock.family == self.socket.AF_INET6:
            if ":" not in ip:
                ip = "::ffff:" + ip
            return (ip, port, 0, 0)
        return (ip, port)

    def report_listen(self, sock):
        socket = self.socket
        if sock.family not in (socket.AF_INET, socket.AF_INET6) or self.proto_of(sock) != "tcp":
            return
        try:
            host, port = sock.getsockname()[:2]
        except OSError:
            return
        if port in self.reported:
            return
        self.reported.add(port)
        self.call({"op": "listen", "port": port, "host": host, "pid": os.getpid()})

    # -------------------------------------------------------------- install

    def install(self):
        socket = self.socket
        bridge = self
        orig_m = self.orig_m

        def connect(self, address):
            return orig_m["connect"](self, bridge.rewrite(self, address))

        def connect_ex(self, address):
            return orig_m["connect_ex"](self, bridge.rewrite(self, address))

        def sendto(self, data, *args):
            if len(args) == 1:
                return orig_m["sendto"](self, data, bridge.rewrite(self, args[0]))
            if len(args) == 2:
                return orig_m["sendto"](self, data, args[0], bridge.rewrite(self, args[1]))
            return orig_m["sendto"](self, data, *args)

        def recvfrom(self, *args):
            data, addr = orig_m["recvfrom"](self, *args)
            return data, bridge.unrewrite(self, addr)

        def recvfrom_into(self, *args):
            n, addr = orig_m["recvfrom_into"](self, *args)
            return n, bridge.unrewrite(self, addr)

        def recvmsg(self, *args):
            data, anc, flags, addr = orig_m["recvmsg"](self, *args)
            return data, anc, flags, bridge.unrewrite(self, addr)

        def getpeername(self):
            return bridge.unrewrite(self, orig_m["getpeername"](self))

        def listen(self, *args):
            result = orig_m["listen"](self, *args)
            try:
                bridge.report_listen(self)
            except Exception:
                pass
            return result

        for name, fn in (("connect", connect), ("connect_ex", connect_ex), ("sendto", sendto),
                         ("recvfrom", recvfrom), ("recvfrom_into", recvfrom_into),
                         ("recvmsg", recvmsg), ("getpeername", getpeername),
                         ("listen", listen)):
            fn.__name__ = name
            fn.__qualname__ = "socket." + name
            fn.__doc__ = getattr(orig_m[name], "__doc__", None)
            setattr(socket.socket, name, fn)

        def getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
            return bridge.getaddrinfo(host, port, family, type, proto, flags)

        def gethostbyname(host):
            return bridge.gethostbyname(host)

        def gethostbyname_ex(host):
            return bridge.gethostbyname_ex(host)

        for fn, orig in ((getaddrinfo, self.orig["getaddrinfo"]),
                         (gethostbyname, self.orig["gethostbyname"]),
                         (gethostbyname_ex, self.orig["gethostbyname_ex"])):
            fn.__doc__ = orig.__doc__
            setattr(socket, fn.__name__, fn)


_STATE = {}


def activate(environ=None):
    """Install the import switch and the socket layer when the control socket is configured."""
    environ = os.environ if environ is None else environ
    control = environ.get(_ENV_CONTROL)
    if not control or _STATE.get("active"):
        return False
    _STATE["active"] = True
    install_import_switch(environ)
    bridge = _Bridge(control)
    bridge.install()
    _STATE["bridge"] = bridge
    return True
