"""The environment an application on this machine runs with to reach a running serve by the
real names it calls (``mockyard serve env``, ``mockyard serve exec``, ``yard.env()``).

Nearly every HTTP client, given ``HTTPS_PROXY``, does not resolve the host itself: it asks the
proxy for ``CONNECT api.vendor.com:443`` and starts TLS on that connection. The serve proxy
port answers every host itself (serve/tls.py ``ProxyProtocol``): nothing is forwarded out. The
client then has to trust the environment CA; each runtime reads another variable
(docs/tls.md, "Clients"). Everything here is **additive** to the caller's environment: the CA
bundles start from what the caller trusts already (core/trust.py), ``NO_PROXY`` is extended,
``NODE_EXTRA_CA_CERTS`` merged, ``JAVA_TOOL_OPTIONS`` kept apart from the properties set here.
Applying the result to its own output changes nothing.

One implementation: the CLI prints or execs :func:`app_env`'s result; the ``yard`` fixture
returns it merged into ``os.environ``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import warnings
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from mockyard.core.errors import MockyardError
from mockyard.core.trust import pem_blocks, pem_der, trust_base, write_bundle
from mockyard_emulators.core.http import trust_env

DEFAULT_CONTROL = "http://127.0.0.1:7300"
PROXY_VARS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
"""Both cases: curl reads only the lowercase ``http_proxy`` (docs/poc-findings/tls.md)."""
NO_PROXY_VARS = ("NO_PROXY", "no_proxy")
BUNDLE_VARS = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "GIT_SSL_CAINFO")
"""Variables that replace a client's trust store: all point at the additive bundle."""
LOOPBACK = ("127.0.0.1", "localhost", "::1")
JAVA_PROPS = ("https.proxyHost", "https.proxyPort", "http.proxyHost", "http.proxyPort",
              "http.nonProxyHosts", "javax.net.ssl.trustStore",
              "javax.net.ssl.trustStorePassword", "javax.net.ssl.trustStoreType")
JAVA_STORE_PASSWORD = "changeit"


class NotServing(MockyardError):
    """No serve answers where we looked."""


@dataclass(frozen=True)
class Served:
    """What the variables point at: the proxy port, the CA files, and the hosts the
    application reaches directly (serve's own ports: never through the proxy)."""

    proxy: str
    ca: Path
    ca_bundle: Path
    direct: tuple[str, ...] = ()

    @classmethod
    def from_info(cls, info: Mapping[str, Any], where: str = "serve") -> Served:
        """From an endpoints file, ``GET /__admin/info`` (its ``tls``), or a mock host's
        health (its ``tls``)."""
        tls = info.get("tls") if isinstance(info.get("tls"), Mapping) else info
        if not tls.get("proxy") or not tls.get("ca"):
            raise NotServing(f"{where} has no proxy port or CA (an older Mockyard, or not "
                             "`serve all` / `mock run`)",
                             hint="restart it with this version of Mockyard")
        ca = Path(str(tls["ca"]))
        if not ca.is_file():
            raise NotServing(f"the CA {ca} named by {where} is not on this machine",
                             hint="serve exec works for a serve on this machine; in a cluster "
                                  "the application mounts the mockyard-ca ConfigMap")
        urls = [str(info.get("control") or ""), *_urls(info.get("components")),
                *_urls(tls.get("https"))]
        hosts = [h for u in urls if u and (h := urlsplit(u).hostname)]
        return cls(str(tls["proxy"]), ca, Path(str(tls.get("ca_bundle") or ca)),
                   tuple(dict.fromkeys(h for h in hosts if h not in ("0.0.0.0", "::"))))


def _urls(value: Any) -> list[str]:
    if isinstance(value, Mapping):
        return [str(v) for v in value.values()]
    if isinstance(value, list):  # /__admin/info: [{name, url}]
        return [str(c.get("url")) for c in value if isinstance(c, Mapping) and c.get("url")]
    return []


def discover(*, control: str | None = None, url: str | None = None,
             endpoints_file: Path | None = None, timeout: float = 5.0) -> Served:
    """The running serve: from ``endpoints_file`` (``--endpoints-file``), from a mock host at
    ``url`` (``mock run``), else from control (``control``, ``$MOCKYARD_CONTROL_URL`` or
    ``http://127.0.0.1:7300``, ``serve all``'s default)."""
    if endpoints_file is not None:
        try:
            info = json.loads(endpoints_file.read_text())
        except (OSError, ValueError) as exc:
            raise NotServing(f"cannot read the endpoints file {endpoints_file}: {exc}") from None
        return Served.from_info(info, str(endpoints_file))
    if url:
        base = url.rstrip("/")
        info = _get(base + "/__mocks/healthz", timeout,
                    f"no mock host answers at {base}",
                    "start one with `mockyard mock run --detach`, or pass --url")
        return Served.from_info(info, f"the mock host at {base}")
    base = (control or os.environ.get("MOCKYARD_CONTROL_URL") or DEFAULT_CONTROL).rstrip("/")
    info = _get(base + "/__admin/info", timeout, f"no `mockyard serve all` answers at {base}",
                "start one (`mockyard serve all --config config --state state --mocks mocks`), "
                "or pass --control <url>, --endpoints-file <file>, or --url <mock run URL>")
    return Served.from_info({**info, "control": base}, f"serve at {base}")


def _get(url: str, timeout: float, message: str, hint: str) -> dict[str, Any]:
    try:
        resp = httpx.get(url, timeout=timeout, trust_env=trust_env(url))
        data = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise NotServing(f"{message} ({type(exc).__name__})", hint=hint) from None
    if resp.status_code != 200 or not isinstance(data, dict):
        raise NotServing(f"{message} (HTTP {resp.status_code})", hint=hint)
    return data


def _cached_file(directory: Path, prefix: str, pems: Sequence[str]) -> Path:
    """``pems`` (de-duplicated) in a file named by their content: the same input always
    gives the same path, so running inside its own output is stable."""
    seen, unique = set(), []
    for pem in pems:
        try:
            der = pem_der(pem)
        except ValueError:
            continue
        if der not in seen:
            seen.add(der)
            unique.append(pem.strip())
    digest = hashlib.sha256("\n".join(unique).encode()).hexdigest()[:16]
    path = directory / f"{prefix}-{digest}.pem"
    if not path.is_file():
        write_bundle(path, unique)
    return path


def _no_proxy(served: Served, caller: Mapping[str, str]) -> str:
    entries: list[str] = []
    for var in NO_PROXY_VARS:
        entries += [e.strip() for e in caller.get(var, "").split(",") if e.strip()]
    return ",".join(dict.fromkeys([*entries, *LOOPBACK, *served.direct]))


def app_env(served: Served, caller: Mapping[str, str], *, java: bool = False,
            workspace: Path | None = None) -> dict[str, str]:
    """The variables to set (only those; merge into ``caller`` to run something)."""
    out = {var: served.proxy for var in PROXY_VARS}
    no_proxy = _no_proxy(served, caller)
    out.update({var: no_proxy for var in NO_PROXY_VARS})
    out["NODE_USE_ENV_PROXY"] = "1"
    folder = served.ca_bundle.parent / "env"
    out.update(ca_env(served.ca, caller, folder, workspace=workspace))
    if java:
        out["JAVA_TOOL_OPTIONS"] = java_options(served, caller, folder)
    return out


def ca_env(ca: Path, caller: Mapping[str, str], folder: Path, *,
           workspace: Path | None = None) -> dict[str, str]:
    """The trust variables alone (``app_env`` without the proxy; ``mockyard dev`` uses this):
    ``SSL_CERT_FILE``, ``REQUESTS_CA_BUNDLE``, ``CURL_CA_BUNDLE`` and ``GIT_SSL_CAINFO`` at one
    bundle in ``folder`` (what ``caller`` trusts, core/trust.py, plus the CA ``ca``), and
    ``NODE_EXTRA_CA_CERTS`` (``ca``, or merged with the caller's own)."""
    out: dict[str, str] = {}
    ca_pem = ca.read_text()
    base = trust_base(caller, workspace=workspace)
    bundle = _cached_file(folder, "ca-bundle", [*base.pems(), ca_pem])
    out.update({var: str(bundle) for var in BUNDLE_VARS})
    extra = caller.get("NODE_EXTRA_CA_CERTS")
    if extra and Path(extra).is_file() and Path(extra).resolve() != ca.resolve():
        mine = [pem_der(p) for p in pem_blocks(ca_pem)]
        theirs = pem_blocks(Path(extra).read_text(errors="replace"))
        if [pem_der(p) for p in theirs] == mine:
            out["NODE_EXTRA_CA_CERTS"] = extra
        else:
            out["NODE_EXTRA_CA_CERTS"] = str(_cached_file(folder, "node-extra",
                                                          [*theirs, ca_pem]))
    else:
        out["NODE_EXTRA_CA_CERTS"] = str(ca)
    return out


# ------------------------------------------------------------------------------------ Java

_JAVA_PROP_RE = re.compile(r"^-D(" + "|".join(re.escape(p) for p in JAVA_PROPS) + r")=")


def java_home(caller: Mapping[str, str]) -> Path:
    """``JAVA_HOME``, else ``java.home`` as the ``java`` on the caller's ``PATH`` reports it."""
    if caller.get("JAVA_HOME"):
        return Path(caller["JAVA_HOME"])
    try:
        res = subprocess.run(["java", "-XshowSettings:properties", "-version"],
                             capture_output=True, text=True, timeout=30,
                             env={**caller, "JAVA_TOOL_OPTIONS": ""})
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MockyardError(f"--java: no `java` to ask for its home ({exc})",
                            hint="set JAVA_HOME") from None
    m = re.search(r"^\s*java\.home = (.+)$", res.stderr + res.stdout, re.M)
    if not m:
        raise MockyardError("--java: `java -XshowSettings:properties` did not print java.home",
                            hint="set JAVA_HOME")
    return Path(m.group(1).strip())


def _java_props(options: str) -> tuple[list[str], dict[str, str]]:
    """``JAVA_TOOL_OPTIONS`` split into the tokens kept and the properties managed here."""
    kept, managed = [], {}
    for token in options.split():
        m = _JAVA_PROP_RE.match(token)
        if m:
            managed[m.group(1)] = token[m.end():]
        else:
            kept.append(token)
    return kept, managed


_JKS_MAGICS = (b"\xfe\xed\xfe\xed", b"\xce\xce\xce\xce")
"""JKS and JCEKS: the same layout for certificate entries."""


def _jks_certs(data: bytes, password: str | None) -> list[bytes]:
    """The trusted certificates (DER) of a JKS or JCEKS store; private keys are skipped. The
    digest that ends the store is checked only with a ``password``, as Java does: without one
    Java reads the store unverified, and so must we (``cacerts`` may have any password)."""
    pos = 4

    def take(n: int) -> bytes:
        nonlocal pos
        if pos + n > len(data):
            raise ValueError("the JKS store is truncated")
        pos += n
        return data[pos - n:pos]

    def number(size: int = 4) -> int:
        return int.from_bytes(take(size), "big")

    def cert() -> bytes:
        if version == 2:
            take(number(2))  # the certificate's type: "X.509"
        return take(number())

    version = number()
    if version not in (1, 2):
        raise ValueError(f"JKS version {version} is unknown")
    ders = []
    for _ in range(number()):
        tag = number()
        take(number(2))  # alias
        take(8)  # creation time
        if tag == 1:
            take(number())  # the encrypted key, then its chain
            for _ in range(number()):
                cert()
        elif tag == 2:
            ders.append(cert())
        else:  # a JCEKS secret key: a serialized Java object, without a length to skip it by
            raise ValueError(f"the JKS store has an entry of an unsupported kind ({tag})")
    body = data[:pos]
    digest = take(20)
    if password and digest != hashlib.sha1(
            password.encode("utf-16-be") + b"Mighty Aphrodite" + body).digest():
        raise ValueError("the JKS store is damaged, or "
                         "-Djavax.net.ssl.trustStorePassword is not its password")
    return ders


def java_options(served: Served, caller: Mapping[str, str], folder: Path) -> str:
    """``JAVA_TOOL_OPTIONS``: the caller's own options, the proxy properties (Java ignores
    the proxy variables) and a PKCS12 trust store that starts from the store the caller's
    options name, else the JDK's own ``lib/security/cacerts``, plus the environment CA
    (``javax.net.ssl.trustStore`` replaces the JDK's list, so it must hold it). The source is
    PKCS12 or JKS (Debian's and Ubuntu's ``cacerts``)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.serialization import pkcs12

    kept, managed = _java_props(caller.get("JAVA_TOOL_OPTIONS", ""))
    source = Path(managed["javax.net.ssl.trustStore"]) if managed.get(
        "javax.net.ssl.trustStore") else java_home(caller) / "lib" / "security" / "cacerts"
    password = managed.get("javax.net.ssl.trustStorePassword")
    try:
        # the JDK's list holds certificates with the serial number 0, which
        # cryptography warns about (and may refuse one day: then copy cacerts and add the CA
        # with `keytool -importcert` instead)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            data = source.read_bytes()
            if data[:4] in _JKS_MAGICS:
                certs = [x509.load_der_x509_certificate(d) for d in _jks_certs(data, password)]
            else:
                secret = JAVA_STORE_PASSWORD if password is None else password
                store = pkcs12.load_pkcs12(data, secret.encode() or None)
                certs = [c.certificate for c in store.additional_certs]
    except (OSError, ValueError) as exc:
        raise MockyardError(f"--java: cannot read the trust store {source}: {exc}",
                            hint="it must be a PKCS12 or JKS store; name its password with "
                                 "-Djavax.net.ssl.trustStorePassword in JAVA_TOOL_OPTIONS "
                                 "(another format: convert it with `keytool -importkeystore "
                                 "-deststoretype PKCS12`)") from None
    ca = x509.load_pem_x509_certificate(served.ca.read_bytes())
    ders = [c.public_bytes(serialization.Encoding.DER) for c in certs]
    if ca.public_bytes(serialization.Encoding.DER) not in ders:  # else: our own output
        certs.append(ca)
        ders.append(ca.public_bytes(serialization.Encoding.DER))
    digest = hashlib.sha256(b"".join(ders)).hexdigest()[:16]
    target = folder / f"truststore-{digest}.p12"
    if source.resolve() == target.resolve():
        pass
    elif not target.is_file():
        folder.mkdir(parents=True, exist_ok=True)
        entries = [pkcs12.PKCS12Certificate(c, f"cert-{i}".encode())
                   for i, c in enumerate(certs)]
        data = pkcs12.serialize_java_truststore(
            entries, serialization.BestAvailableEncryption(JAVA_STORE_PASSWORD.encode()))
        tmp = target.with_name(f".{target.name}.tmp")
        tmp.write_bytes(data)
        os.replace(tmp, target)
    proxy = urlsplit(served.proxy)
    non_proxy = "|".join(dict.fromkeys(["localhost", "127.*", "[::1]", *served.direct]))
    props = {"https.proxyHost": proxy.hostname or "127.0.0.1",
             "https.proxyPort": str(proxy.port or 80),
             "http.proxyHost": proxy.hostname or "127.0.0.1",
             "http.proxyPort": str(proxy.port or 80),
             "http.nonProxyHosts": non_proxy,
             "javax.net.ssl.trustStore": str(target),
             "javax.net.ssl.trustStorePassword": JAVA_STORE_PASSWORD,
             "javax.net.ssl.trustStoreType": "PKCS12"}
    return " ".join([*kept, *(f"-D{k}={v}" for k, v in props.items())])
