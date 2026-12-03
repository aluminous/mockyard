"""The trust Mockyard resolves once, for its own downloads and for the application under test.

Mockyard's downloads are made by the system ``curl`` (fetch/curl.py), so what that curl trusts
is Mockyard's trust: a file named by ``CURL_CA_BUNDLE`` or ``SSL_CERT_FILE``, else the
platform's roots (macOS: ``/etc/ssl/cert.pem`` plus the keychains; Linux: the distribution
bundle, which holds CAs installed with ``update-ca-certificates``/``update-ca-trust``).
:func:`trust_base` returns that source; ``doctor`` describes it and the environment CA's
``ca-bundle.pem`` (core/ca.py) starts from it, so a corporate CA configured once for Mockyard
reaches the application too (docs/tls.md, "Trust").

System bundles are copied as PEM text, never parsed: they may hold certificates that the
``cryptography`` package warns about or will refuse (macOS ``cert.pem`` has one with a negative
serial number), and they are not Mockyard's to judge.
"""

from __future__ import annotations

import base64
import contextlib
import os
import platform as pyplatform
import re
import warnings
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from mockyard.core.runner import CommandRunner

LINUX_BUNDLES = (
    "/etc/ssl/certs/ca-certificates.crt",  # Debian, Ubuntu, Alpine
    "/etc/pki/tls/certs/ca-bundle.crt",  # Fedora, RHEL
    "/etc/ssl/ca-bundle.pem",  # openSUSE
    "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem",
    "/etc/ssl/cert.pem",
)
MAC_BUNDLE = "/etc/ssl/cert.pem"
MAC_KEYCHAINS = ("/Library/Keychains/System.keychain",)
REPLACING_VARS = ("CURL_CA_BUNDLE", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE")
"""Variables that replace a client's trust store; the first one set names the base file."""
CORP_CA = Path(".tools") / "corp-ca.pem"
"""Where ``mockyard doctor`` exports a corporate CA (relative to the workspace)."""

_PEM_RE = re.compile(r"-----BEGIN CERTIFICATE-----[A-Za-z0-9+/=\s]+?-----END CERTIFICATE-----")


def pem_blocks(text: str) -> list[str]:
    return [m.group(0).strip() for m in _PEM_RE.finditer(text)]


def pem_der(pem: str) -> bytes:
    """DER of one PEM block (base64 body; raises ``ValueError`` when it is not base64)."""
    return base64.b64decode("".join(pem.strip().splitlines()[1:-1]))


def os_trust_store_pems(runner: CommandRunner | None = None) -> list[str]:
    """Every certificate of the OS trust store: the System and login keychains on macOS, the
    distribution bundle on Linux."""
    runner = runner or CommandRunner()
    pems: list[str] = []
    if pyplatform.system() == "Darwin":
        keychains = [k for k in MAC_KEYCHAINS if Path(k).exists()]
        login = Path.home() / "Library/Keychains/login.keychain-db"
        if login.exists():
            keychains.append(str(login))
        for k in keychains:
            res = runner.run(["security", "find-certificate", "-a", "-p", k], check=False,
                             timeout=60)
            pems += pem_blocks(res.stdout)
    else:
        for b in LINUX_BUNDLES:
            if Path(b).is_file():
                pems += pem_blocks(Path(b).read_text(errors="replace"))
                break
    return pems


def public_pems() -> list[str]:
    """Mozilla's public roots as shipped in ``certifi`` (a dependency of httpx)."""
    try:
        import certifi
    except ImportError:
        return []
    return pem_blocks(Path(certifi.where()).read_text())


def is_ca(pem: str) -> bool:
    """basicConstraints CA:TRUE (True when the certificate cannot be read: keep it)."""
    from cryptography import x509

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            cert = x509.load_pem_x509_certificate(pem.encode())
        return bool(cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca)
    except x509.ExtensionNotFound:
        return False
    except ValueError:
        return True


def private_cas(runner: CommandRunner | None = None) -> list[str]:
    """The OS trust store's CA certificates that are not public roots: a TLS-inspection CA
    installed by IT, typically (what ``doctor --export-ca`` writes)."""
    public = set()
    for p in public_pems():
        with contextlib.suppress(ValueError):
            public.add(pem_der(p))
    out, seen = [], set()
    for pem in os_trust_store_pems(runner):
        try:
            der = pem_der(pem)
        except ValueError:
            continue
        if der not in public and der not in seen and is_ca(pem):
            seen.add(der)
            out.append(pem)
    return out


@dataclass
class TrustBase:
    """What a process already trusts: ``file`` (copied as text) plus ``extra`` certificates
    the platform trusts outside that file."""

    file: Path | None
    source: str
    """``$SSL_CERT_FILE``-style variable name, ``platform`` or ``none``."""
    extra: list[str] = field(default_factory=list)
    extra_from: list[str] = field(default_factory=list)

    def describe(self) -> str:
        if self.source.startswith("$"):
            text = f"{self.source[1:]}={self.file}"
        elif self.file is None:
            text = "no CA bundle found"
        elif pyplatform.system() == "Darwin" and str(self.file) == MAC_BUNDLE:
            text = (f"macOS: {MAC_BUNDLE}, falling back to the keychain trust settings "
                    "(System keychain CAs are trusted)")
        else:
            text = f"system bundle {self.file}"
        if self.extra:
            text += f"; plus {len(self.extra)} CA(s) from {' and '.join(self.extra_from)}"
        return text

    def pems(self) -> list[str]:
        base = pem_blocks(self.file.read_text(errors="replace")) if self.file else []
        return [*base, *self.extra]


def trust_base(env: Mapping[str, str] | None = None, *, workspace: Path | None = None,
               os_store: bool = True, runner: CommandRunner | None = None) -> TrustBase:
    """The one trust source: a file named by ``CURL_CA_BUNDLE``, ``SSL_CERT_FILE`` or
    ``REQUESTS_CA_BUNDLE`` (first set wins) as is; else the platform bundle, plus (macOS,
    ``os_store``) the keychains' private CAs that the system curl trusts but the bundle file
    lacks; plus ``<workspace>/.tools/corp-ca.pem`` when ``doctor`` exported one there."""
    env = os.environ if env is None else env
    for var in REPLACING_VARS:
        value = env.get(var)
        if value and Path(value).is_file():
            return TrustBase(Path(value), f"${var}")
    out = TrustBase(None, "none")
    if pyplatform.system() == "Darwin":
        if Path(MAC_BUNDLE).is_file():
            out = TrustBase(Path(MAC_BUNDLE), "platform")
        if os_store:
            found = private_cas(runner)
            if found:
                out.extra += found
                out.extra_from.append("the keychains")
    else:
        for b in LINUX_BUNDLES:
            if Path(b).is_file():
                out = TrustBase(Path(b), "platform")
                break
    corp = (workspace or Path.cwd()) / CORP_CA
    if corp.is_file():
        found = pem_blocks(corp.read_text(errors="replace"))
        if found:
            out.extra += found
            out.extra_from.append(str(corp))
    if out.file is None and not out.extra:
        try:
            import certifi

            out = TrustBase(Path(certifi.where()), "certifi")
        except ImportError:
            pass
    return out


def bundle_pems(pems: Sequence[str]) -> list[str]:
    """``pems`` in order, de-duplicated by DER (unreadable blocks dropped)."""
    seen, parts = set(), []
    for pem in pems:
        try:
            der = pem_der(pem)
        except ValueError:
            continue
        if der not in seen:
            seen.add(der)
            parts.append(pem.strip() + "\n")
    return parts


def write_bundle(dest: Path, pems: Sequence[str]) -> int:
    """``pems`` in order, de-duplicated by DER (a bundle rebuilt from itself is unchanged),
    written atomically. Returns the number of certificates."""
    parts = bundle_pems(pems)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.tmp")
    tmp.write_text("".join(parts))
    os.replace(tmp, dest)
    return len(parts)
