"""``python laptop.py MODULE ARGS``: run an agent module on a fake laptop network, so that no test
reaches the real one. The names and addresses below lead to 127.0.0.1; other names are unknown
and other addresses refused."""

import runpy
import socket
import sys

NAMES = ("laptop-only.example", "catalog.corp.test", "proxy.corp.example")
ADDRESSES = ("192.0.2.80", "10.96.0.11")
_getaddrinfo, _connect = socket.getaddrinfo, socket.socket.connect


def getaddrinfo(host, port, *args, **kw):
    if host in NAMES:
        host = "127.0.0.1"
    elif host not in ("localhost", "127.0.0.1", "::1"):
        raise socket.gaierror(socket.EAI_NONAME, "not known on the fake laptop")
    return _getaddrinfo(host, port, *args, **kw)


def connect(self, address):
    if isinstance(address, tuple) and address[0] not in ("127.0.0.1", "::1"):
        if address[0] not in ADDRESSES:
            raise ConnectionRefusedError(61, "refused on the fake laptop")
        address = ("127.0.0.1", address[1])
    return _connect(self, address)


if __name__ == "__main__":
    socket.getaddrinfo, socket.socket.connect = getaddrinfo, connect
    del sys.argv[0]
    sys.path[0] = ""
    runpy.run_module(sys.argv[0], run_name="__main__", alter_sys=True)
