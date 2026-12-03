"""The environment CA: created once and reused, or provided by the user; leaves for any name.

``ca.pem`` and ``ca-key.pem`` (mode 0600) live in one directory. The CA is created on first use
and loaded on every later start, so an application started earlier keeps trusting it. A CA the
user provides (``serve --ca-dir``: a directory with ``ca.pem`` and ``ca-key.pem``, such as a
corporate test CA their images already trust) is checked and used as is; Mockyard never writes
into that directory. An application is handed ``ca.pem`` and ``ca-bundle.pem`` (what the process
trusts already, core/trust.py, plus the CA: :func:`write_trust_files`). See docs/tls.md.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import ipaddress
import os
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from mockyard.core.errors import MockyardError
from mockyard.core.trust import TrustBase, write_bundle

CA_CERT = "ca.pem"
CA_KEY = "ca-key.pem"
CA_BUNDLE = "ca-bundle.pem"
CA_NAME = "Mockyard environment CA"
LEAF_DAYS = 397
"""Under Apple's 398-day limit for TLS server certificates."""


class CAError(MockyardError):
    """A provided CA cannot be used, or the CA directory is unusable."""


@dataclass(frozen=True)
class CA:
    cert: x509.Certificate
    key: Any
    """An EC or RSA private key."""
    directory: Path
    origin: str
    """``created``, ``loaded`` or ``provided``."""

    @property
    def fingerprint(self) -> str:
        """SHA-256 of the certificate (``AB:CD:...``, as ``openssl x509 -fingerprint``)."""
        digest = hashlib.sha256(self.cert.public_bytes(serialization.Encoding.DER)).hexdigest()
        return ":".join(digest[i:i + 2] for i in range(0, len(digest), 2)).upper()

    def pem(self) -> str:
        return self.cert.public_bytes(serialization.Encoding.PEM).decode()


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _private_pem(key: Any) -> bytes:
    return bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                   serialization.NoEncryption()))


def _same_key(cert: x509.Certificate, key: Any) -> bool:
    fmt = (serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return bool(cert.public_key().public_bytes(*fmt) == key.public_key().public_bytes(*fmt))


def _new_ca_cert(key: ec.EllipticCurvePrivateKey) -> x509.Certificate:
    name = x509.Name([x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Mockyard"),
                      x509.NameAttribute(NameOID.COMMON_NAME, CA_NAME)])
    now = _now()
    return (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(hours=1))
            .not_valid_after(now + dt.timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False,
                                         key_encipherment=False, data_encipherment=False,
                                         key_agreement=False, key_cert_sign=True,
                                         crl_sign=True, encipher_only=False,
                                         decipher_only=False), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
                           critical=False)
            .sign(key, hashes.SHA256()))


def _read(cert_p: Path, key_p: Path) -> tuple[x509.Certificate, Any]:
    cert = x509.load_pem_x509_certificate(cert_p.read_bytes())
    key = serialization.load_pem_private_key(key_p.read_bytes(), None)
    return cert, key


def load_or_create(directory: Path, *, wait: float = 10.0) -> CA:
    """The CA in ``directory``: loaded when ``ca.pem`` and ``ca-key.pem`` belong together,
    else created (an old ``ca.pem`` without its key is replaced). Safe when several
    processes start at once: the one that creates ``ca-key.pem`` exclusively writes both
    files, the others wait for a matching pair."""
    directory.mkdir(parents=True, exist_ok=True)
    cert_p, key_p = directory / CA_CERT, directory / CA_KEY
    try:
        fd = os.open(key_p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return _wait_for_pair(directory, wait)
    except OSError as exc:
        raise CAError(f"cannot create the CA in {directory}: {exc}") from None
    key = ec.generate_private_key(ec.SECP256R1())
    cert = _new_ca_cert(key)
    with os.fdopen(fd, "wb") as f:
        f.write(_private_pem(key))
    tmp = directory / f".{CA_CERT}.tmp"
    tmp.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    os.replace(tmp, cert_p)
    return CA(cert, key, directory, "created")


def _wait_for_pair(directory: Path, wait: float) -> CA:
    """Load ``ca.pem`` + ``ca-key.pem``; another process may be writing them right now."""
    deadline = time.monotonic() + wait
    while True:
        try:
            cert, key = _read(directory / CA_CERT, directory / CA_KEY)
            if _same_key(cert, key):
                return CA(cert, key, directory, "loaded")
            problem = f"{CA_CERT} does not belong to {CA_KEY}"
        except (OSError, ValueError, TypeError) as exc:
            problem = f"{type(exc).__name__}: {exc}"
        if time.monotonic() > deadline:
            raise CAError(f"the CA in {directory} cannot be loaded: {problem}",
                          hint=f"delete {directory} to create a new CA (applications must "
                               "then be handed the new ca.pem)")
        time.sleep(0.05)


def load_provided(directory: Path | None = None, *, cert_file: Path | None = None,
                  key_file: Path | None = None, label: str | None = None) -> CA:
    """A CA the user provides: ``<directory>/ca.pem`` and ``ca-key.pem`` (or ``cert_file`` and
    ``key_file``), checked (readable, a CA that may sign certificates, not expired, the key
    belongs to it). Messages start with ``label`` (default ``--ca-dir <directory>``)."""
    cert_p = cert_file or Path(directory or ".") / CA_CERT
    key_p = key_file or Path(directory or ".") / CA_KEY
    where = label or f"--ca-dir {directory}"
    for p in (cert_p, key_p):
        if not p.is_file():
            raise CAError(f"{where}: {p.name if directory else p} is missing",
                          hint=f"the directory needs {CA_CERT} (the CA certificate, PEM) and "
                               f"{CA_KEY} (its unencrypted private key, PEM)" if directory
                          else "the CA certificate and its unencrypted private key, both PEM")
    try:
        cert = x509.load_pem_x509_certificate(cert_p.read_bytes())
    except (OSError, ValueError) as exc:
        raise CAError(f"{where}: {cert_p.name} is not a PEM certificate: {exc}") from None
    try:
        key = serialization.load_pem_private_key(key_p.read_bytes(), None)
    except (OSError, ValueError, TypeError) as exc:
        raise CAError(f"{where}: {key_p.name} is not an unencrypted PEM private key: "
                      f"{exc}") from None
    if not isinstance(key, (ec.EllipticCurvePrivateKey, rsa.RSAPrivateKey)):
        raise CAError(f"{where}: {key_p.name} is a {type(key).__name__}; use an EC or RSA key")
    try:
        is_ca = cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    except x509.ExtensionNotFound:
        is_ca = False
    if not is_ca:
        raise CAError(f"{where}: {cert_p.name} is not a CA certificate "
                      "(basicConstraints CA:TRUE missing)")
    try:
        usage = cert.extensions.get_extension_for_class(x509.KeyUsage).value
        if not usage.key_cert_sign:
            raise CAError(f"{where}: {cert_p.name} may not sign certificates "
                          "(keyUsage without keyCertSign)")
    except x509.ExtensionNotFound:
        pass
    if cert.not_valid_after_utc <= _now():
        raise CAError(f"{where}: {cert_p.name} expired on {cert.not_valid_after_utc:%Y-%m-%d}")
    if not _same_key(cert, key):
        raise CAError(f"{where}: {key_p.name} is not the key of {cert_p.name}")
    return CA(cert, key, cert_p.parent, "provided")


def _san(name: str) -> x509.GeneralName:
    try:
        return x509.IPAddress(ipaddress.ip_address(name))
    except ValueError:
        return x509.DNSName(name)


def mint_leaf(ca: CA, leaf_key: ec.EllipticCurvePrivateKey, names: Sequence[str],
              days: int = LEAF_DAYS) -> x509.Certificate:
    """A server certificate for ``names`` (DNS or IP SANs) signed by the CA. The subject CN is
    the first name only when it fits the 64-character limit (the SAN decides anyway)."""
    now = _now()
    first = names[0]
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, first)]
                        if len(first) <= 64 else [])
    try:
        aki = x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(
            ca.cert.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value)
    except x509.ExtensionNotFound:
        aki = x509.AuthorityKeyIdentifier.from_issuer_public_key(ca.cert.public_key())
    sign_hash = hashes.SHA256()
    return (x509.CertificateBuilder().subject_name(subject).issuer_name(ca.cert.subject)
            .public_key(leaf_key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(hours=1))
            .not_valid_after(min(now + dt.timedelta(days=days), ca.cert.not_valid_after_utc))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False,
                                         key_encipherment=False, data_encipherment=False,
                                         key_agreement=False, key_cert_sign=False,
                                         crl_sign=False, encipher_only=False,
                                         decipher_only=False), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
                           critical=False)
            .add_extension(x509.SubjectAlternativeName([_san(n) for n in names]),
                           critical=not len(subject))
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(leaf_key.public_key()),
                           critical=False)
            .add_extension(aki, critical=False)
            .sign(ca.key, sign_hash))


def write_trust_files(directory: Path, ca: CA, base: TrustBase) -> dict[str, Path]:
    """``ca-bundle.pem`` in ``directory``: ``base`` plus the CA, for the variables that
    replace a client's store. Returns it with ``ca``, the CA's own ``ca.pem`` (in the
    provided directory for a provided CA: nothing is copied out of it)."""
    bundle = directory / CA_BUNDLE
    write_bundle(bundle, [*base.pems(), ca.pem()])
    return {"ca": ca.directory / CA_CERT, "ca_bundle": bundle}
