"""The proxy the developer's shell already uses (a corporate one), read from its variables.

The agent's proxy port replaces ``HTTP_PROXY``/``HTTPS_PROXY`` for the programs a bridged process
starts, so what it dials from the laptop goes through the proxy those variables named before.
Credentials stay in memory: never printed, never written, never on a command line.
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass, field

from mockyard.devbridge import wire
from mockyard.devbridge.wire import WireError


@dataclass(frozen=True)
class Upstream:
    host: str
    port: int
    auth: str = field(default="", repr=False)
    """The ``Proxy-Authorization`` header line, or empty."""

    @property
    def name(self) -> str:
        return wire.fmt_hostport(self.host, self.port)

    async def connect(self, r: asyncio.StreamReader, w: asyncio.StreamWriter, host: str,
                      port: int) -> None:
        """Open a CONNECT tunnel on a connection to this proxy."""
        dest = wire.fmt_hostport(host, port)
        w.write(f"CONNECT {dest} HTTP/1.1\r\nHost: {dest}\r\n{self.auth}\r\n".encode("latin-1"))
        await w.drain()
        status = (await r.readuntil(b"\r\n\r\n")).split(b"\r\n", 1)[0].decode("latin-1")
        if not status.partition(" ")[2].startswith("2"):
            raise WireError("unreachable", f"{dest}: the upstream proxy {self.name} answered "
                                           f"{status!r}")


@dataclass
class Upstreams:
    http: Upstream | None = None
    https: Upstream | None = None
    no_proxy: list[str] = field(default_factory=list)
    note: str = ""
    """What to tell the developer about variables that cannot be used."""

    def __bool__(self) -> bool:
        return bool(self.http or self.https)

    def drop_own(self, port: int) -> None:
        """Forget entries that are the agent's own proxy port."""
        def own(u: Upstream | None) -> bool:
            return u is not None and u.port == port and u.host in ("127.0.0.1", "localhost", "::1")

        self.http = None if own(self.http) else self.http
        self.https = None if own(self.https) else self.https

    def pick(self, host: str, port: int, *, plain: bool) -> Upstream | None:
        """The proxy for ``host:port`` (``plain``: an ``http://`` request, else a tunnel)."""
        up = self.http if plain else self.https
        return None if up is None or self._skips(host.lower().rstrip("."), port) else up

    def _skips(self, host: str, port: int) -> bool:
        for item in self.no_proxy:
            if item == "*":
                return True
            name, _, p = item.rpartition(":")
            if name and p.isdigit() and (":" not in name or name.endswith("]")):
                if int(p) != port:
                    continue
                item = name
            item = item.strip("[]")
            if wire.is_ip(host):
                try:
                    if ipaddress.ip_address(host.split("%", 1)[0]) in ipaddress.ip_network(
                            item, strict=False):
                        return True
                except ValueError:
                    pass
                continue
            item = item.removeprefix("*").strip(".").lower()
            if item and (host == item or host.endswith("." + item)):
                return True
        return False


def _parse(url: str) -> Upstream | None:
    try:
        u = urllib.parse.urlsplit(url if "://" in url else f"http://{url}")
        host, port = u.hostname, u.port or 80
    except ValueError:
        return None
    if u.scheme.lower() != "http" or not host:
        return None
    auth = ""
    if u.username is not None:
        pair = f"{urllib.parse.unquote(u.username)}:{urllib.parse.unquote(u.password or '')}"
        auth = f"Proxy-Authorization: Basic {base64.b64encode(pair.encode()).decode()}\r\n"
    return Upstream(host, port, auth)


def from_env(environ: Mapping[str, str]) -> Upstreams:
    """The shell's proxies. Those another ``mockyard dev`` set (a nested run, an env file that
    was sourced) are not upstreams."""
    agent = environ.get("grpc_proxy") if environ.get("MOCKYARD_DEV_CONTROL") else None
    out = Upstreams()
    unusable = []
    for scheme in ("http", "https"):
        var = f"{scheme}_proxy"
        url = environ.get(var) or environ.get(var.upper())
        if not url or url == agent:
            continue
        up = _parse(url)
        if up is None:
            unusable.append(var.upper())
        setattr(out, scheme, up)
    text = environ.get("no_proxy") or environ.get("NO_PROXY") or ""
    out.no_proxy = text.replace(",", " ").split()
    if unusable:
        out.note = (f"note: this shell's {' and '.join(unusable)} is not an http:// proxy, which "
                    "is the only kind the dev bridge can chain to: connections the agent's proxy "
                    "makes from this machine are direct")
    return out
