"""core/ca.py and core/trust.py: the environment CA, provided CAs, the additive bundle."""

from __future__ import annotations

import base64
import datetime as dt
import threading
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from mockyard.core import trust
from mockyard.core.ca import CAError, load_or_create, load_provided, write_trust_files


def test_ca_is_created_once_and_reused(tmp_path: Path) -> None:
    first = load_or_create(tmp_path / "ca")
    assert first.origin == "created"
    assert (tmp_path / "ca" / "ca-key.pem").stat().st_mode & 0o777 == 0o600
    again = load_or_create(tmp_path / "ca")
    assert again.origin == "loaded" and again.fingerprint == first.fingerprint


def test_processes_starting_together_share_one_ca(tmp_path: Path) -> None:
    found: list[str] = []

    def start() -> None:
        found.append(load_or_create(tmp_path / "ca").fingerprint)

    threads = [threading.Thread(target=start) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(found) == 6 and len(set(found)) == 1


def test_a_certificate_without_its_key_is_replaced(tmp_path: Path) -> None:
    old = load_or_create(tmp_path / "a")
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "ca.pem").write_text(old.pem())
    assert load_or_create(tmp_path / "b").fingerprint != old.fingerprint


def _cert(key: ec.EllipticCurvePrivateKey, *, ca: bool, days: int = 30) -> bytes:
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "corp test CA")])
    now = dt.datetime.now(dt.UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(1)
            .not_valid_before(now - dt.timedelta(days=60))
            .not_valid_after(now + dt.timedelta(days=days))
            .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.PEM)


def _write(d: Path, cert: bytes, key: ec.EllipticCurvePrivateKey) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    (d / "ca.pem").write_bytes(cert)
    (d / "ca-key.pem").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()))
    return d


def test_provided_ca_is_checked(tmp_path: Path) -> None:
    key, other = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    good = load_provided(_write(tmp_path / "good", _cert(key, ca=True), key))
    assert good.origin == "provided"
    cases = {
        "missing": (tmp_path / "missing", "ca.pem is missing"),
        "not-ca": (_write(tmp_path / "not-ca", _cert(key, ca=False), key),
                   "not a CA certificate"),
        "expired": (_write(tmp_path / "expired", _cert(key, ca=True, days=-1), key), "expired"),
        "mismatch": (_write(tmp_path / "mismatch", _cert(key, ca=True), other),
                     "is not the key of ca.pem"),
    }
    for directory, message in cases.values():
        with pytest.raises(CAError, match=message):
            load_provided(directory)
    (tmp_path / "garbage").mkdir()
    (tmp_path / "garbage" / "ca.pem").write_text("nope")
    (tmp_path / "garbage" / "ca-key.pem").write_text("nope")
    with pytest.raises(CAError, match="not a PEM certificate"):
        load_provided(tmp_path / "garbage")


def test_provided_ca_by_file_names_with_a_label(tmp_path: Path) -> None:
    """The topology's `tls.ca` names the two files; messages carry its key."""
    key = ec.generate_private_key(ec.SECP256R1())
    d = _write(tmp_path / "corp", _cert(key, ca=True), key)
    (d / "ca.pem").rename(d / "corp-ca.crt")
    ca = load_provided(cert_file=d / "corp-ca.crt", key_file=d / "ca-key.pem", label="tls.ca")
    assert ca.origin == "provided"
    with pytest.raises(CAError, match=r"^tls\.ca: .*corp-ca\.key is missing"):
        load_provided(cert_file=d / "corp-ca.crt", key_file=d / "corp-ca.key", label="tls.ca")
    with pytest.raises(CAError, match=r"^tls\.ca: ca-key\.pem is not the key of corp-ca\.crt"):
        load_provided(cert_file=d / "corp-ca.crt", key_file=_write(
            tmp_path / "other", _cert(key, ca=True), ec.generate_private_key(ec.SECP256R1()))
            / "ca-key.pem", label="tls.ca")


def test_trust_base_uses_the_variable_first(tmp_path: Path) -> None:
    corp = tmp_path / "corp.pem"
    corp.write_text(load_or_create(tmp_path / "corp").pem())
    base = trust.trust_base({"SSL_CERT_FILE": str(corp)}, workspace=tmp_path)
    assert base.file == corp and base.source == "$SSL_CERT_FILE" and base.extra == []
    assert base.describe() == f"SSL_CERT_FILE={corp}"
    # CURL_CA_BUNDLE comes first, as for the system curl; a variable naming no file is ignored
    assert trust.trust_base({"CURL_CA_BUNDLE": str(corp), "SSL_CERT_FILE": "/nope"},
                            workspace=tmp_path).source == "$CURL_CA_BUNDLE"


def test_trust_base_without_variables_adds_the_exported_corporate_ca(tmp_path: Path) -> None:
    corp = load_or_create(tmp_path / "corp")
    (tmp_path / ".tools").mkdir()
    (tmp_path / ".tools" / "corp-ca.pem").write_text(corp.pem())
    base = trust.trust_base({}, workspace=tmp_path, os_store=False)
    assert base.source in ("platform", "none") and base.extra == [corp.pem().strip()]
    assert str(tmp_path / ".tools" / "corp-ca.pem") in base.describe()


def test_bundle_is_additive_stable_and_copies_what_it_cannot_parse(tmp_path: Path) -> None:
    env_ca = load_or_create(tmp_path / "ca")
    corp = load_or_create(tmp_path / "corp")
    # a certificate cryptography would refuse, copied as text (macOS cert.pem has one)
    odd = ("-----BEGIN CERTIFICATE-----\n"
           + base64.b64encode(b"not a certificate cryptography can load").decode() + "\n"
           + "-----END CERTIFICATE-----")
    system = tmp_path / "system.pem"
    system.write_text(corp.pem() + odd + "\n")
    base = trust.trust_base({"SSL_CERT_FILE": str(system)})
    files = write_trust_files(tmp_path / "ca", env_ca, base)
    text = files["ca_bundle"].read_text()
    assert corp.pem().strip() in text and odd in text and env_ca.pem().strip() in text
    assert files["ca"] == tmp_path / "ca" / "ca.pem"
    first = text
    # rebuilt with SSL_CERT_FILE pointing at the bundle itself: unchanged
    write_trust_files(tmp_path / "ca", env_ca,
                      trust.trust_base({"SSL_CERT_FILE": str(files["ca_bundle"])}))
    assert files["ca_bundle"].read_text() == first
