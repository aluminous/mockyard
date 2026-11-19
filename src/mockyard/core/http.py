"""HTTP client settings for URLs on this machine.

httpx honours ``HTTP_PROXY``/``HTTPS_PROXY``/``ALL_PROXY`` for every URL whose host is not in
``NO_PROXY``, loopback included, so a proxy set in the shell would carry calls to a local
port-forward or a local ``mockyard serve`` to the proxy. Pass ``trust_env=trust_env(url)`` to
``httpx.Client``/``httpx.get``: loopback URLs then skip the proxy variables, any other URL (a
remote ``--mockyard-attach`` control) keeps them.
"""

from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit


def loopback(url: str) -> bool:
    """True when the URL's host is ``localhost`` (or ``*.localhost``) or a loopback address."""
    host = urlsplit(str(url)).hostname
    if not host:
        return False
    host = host.lower()
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def trust_env(url: str) -> bool:
    """The ``trust_env`` value for an httpx client or call to ``url``: False for a loopback
    URL (proxy variables ignored), True otherwise (httpx's default)."""
    return not loopback(url)
