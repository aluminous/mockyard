"""serve/localenv.py: the variables `serve env`/`serve exec`/`yard.env()` set are additive to
the caller's environment and stable when applied to their own output."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import warnings
from pathlib import Path

import pytest

from mockyard.core.ca import load_or_create, write_trust_files
from mockyard.core.errors import MockyardError
from mockyard.core.trust import pem_blocks, pem_der, trust_base
from mockyard.serve.localenv import Served, app_env, java_options

PROXY = "http://127.0.0.1:7399"


@pytest.fixture
def served(tmp_path: Path) -> Served:
    ca = load_or_create(tmp_path / "data" / "ca")
    files = write_trust_files(tmp_path / "data" / "ca", ca, trust_base({}, os_store=False))
    return Served(PROXY, files["ca"], files["ca_bundle"], ("127.0.0.1",))


def test_defaults(served: Served) -> None:
    env = app_env(served, {})
    for var in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        assert env[var] == PROXY
    assert env["NO_PROXY"] == env["no_proxy"] == "127.0.0.1,localhost,::1"
    assert env["NODE_USE_ENV_PROXY"] == "1" and env["NODE_EXTRA_CA_CERTS"] == str(served.ca)
    bundle = Path(env["SSL_CERT_FILE"])
    assert {env[v] for v in ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "GIT_SSL_CAINFO")} == {
        str(bundle)}
    assert served.ca.read_text().strip() in bundle.read_text()
    assert len(pem_blocks(bundle.read_text())) > 1  # the platform's roots are kept


def test_additive_and_idempotent(served: Served, tmp_path: Path) -> None:
    corp = load_or_create(tmp_path / "corp")
    other = load_or_create(tmp_path / "other")
    (tmp_path / "corp.pem").write_text(corp.pem())
    (tmp_path / "node-extra.pem").write_text(other.pem())
    caller = {"SSL_CERT_FILE": str(tmp_path / "corp.pem"),
              "NODE_EXTRA_CA_CERTS": str(tmp_path / "node-extra.pem"),
              "NO_PROXY": "corp.internal,.svc", "no_proxy": "lower.internal"}
    env = app_env(served, caller)
    bundle = Path(env["SSL_CERT_FILE"]).read_text()
    assert corp.pem().strip() in bundle and served.ca.read_text().strip() in bundle
    assert len(pem_blocks(bundle)) == 2  # the corporate bundle replaces the platform roots
    merged = Path(env["NODE_EXTRA_CA_CERTS"]).read_text()
    assert other.pem().strip() in merged and served.ca.read_text().strip() in merged
    assert env["NO_PROXY"] == "corp.internal,.svc,lower.internal,127.0.0.1,localhost,::1"
    # applied to its own output: the same variables, the same files
    assert app_env(served, {**caller, **env}) == env
    assert app_env(served, {**caller, **env, **app_env(served, {**caller, **env})}) == env


def test_java_trust_store_starts_from_the_jdk(served: Served) -> None:
    java = shutil.which("java")
    if java is None or subprocess.run([java, "-version"], capture_output=True).returncode:
        pytest.skip("no working java on PATH")
    caller = {"PATH": os.environ["PATH"], "JAVA_TOOL_OPTIONS": "-Xmx256m"}
    options = java_options(served, caller, served.ca_bundle.parent / "env")
    assert options.startswith("-Xmx256m -Dhttps.proxyHost=127.0.0.1 -Dhttps.proxyPort=7399")
    assert "-Dhttp.nonProxyHosts=localhost|127.*|[::1]" in options
    assert len(_store_ders(options)) > 50  # the JDK's own CAs plus ours
    # stable when run inside itself
    assert java_options(served, {**caller, "JAVA_TOOL_OPTIONS": options},
                        served.ca_bundle.parent / "env") == options


def _store_ders(options: str) -> set[bytes]:
    """The certificates of the trust store ``options`` names."""
    from cryptography.hazmat.primitives.serialization import Encoding, pkcs12

    store = Path(options.split("-Djavax.net.ssl.trustStore=", 1)[1].split()[0])
    with warnings.catch_warnings():  # some JDKs' lists have serial numbers of 0
        warnings.simplefilter("ignore")
        loaded = pkcs12.load_pkcs12(store.read_bytes(), b"changeit")
    return {c.certificate.public_bytes(Encoding.DER) for c in loaded.additional_certs}


def _jks(ders: list[bytes], password: str = "changeit", *, key_chain: tuple[bytes, ...] = (),
         tag: int = 2) -> bytes:
    """A version 2 JKS store: ``ders`` as trusted certificates, after a private key entry with
    ``key_chain`` when given."""
    def sized(value: bytes, size: int = 4) -> bytes:
        return len(value).to_bytes(size, "big") + value

    def u4(n: int) -> bytes:
        return n.to_bytes(4, "big")

    def cert(der: bytes) -> bytes:
        return sized(b"X.509", 2) + sized(der)

    body = u4(0xFEEDFEED) + u4(2) + u4(len(ders) + bool(key_chain))
    if key_chain:
        body += u4(1) + sized(b"key", 2) + bytes(8) + sized(b"not a real key")
        body += u4(len(key_chain)) + b"".join(cert(d) for d in key_chain)
    for i, der in enumerate(ders):
        body += u4(tag) + sized(f"cert-{i}".encode(), 2) + bytes(8) + cert(der)
    return body + hashlib.sha1(
        password.encode("utf-16-be") + b"Mighty Aphrodite" + body).digest()


def _java(served: Served, store: Path, password: str | None = None) -> str:
    options = f"-Djavax.net.ssl.trustStore={store}"
    if password is not None:
        options += f" -Djavax.net.ssl.trustStorePassword={password}"
    return java_options(served, {"JAVA_TOOL_OPTIONS": options}, served.ca_bundle.parent / "env")


def _ders(served: Served, tmp_path: Path) -> tuple[list[bytes], bytes]:
    """Two certificates of others, and the environment CA."""
    return ([pem_der(load_or_create(tmp_path / n).pem()) for n in ("one", "two")],
            pem_der(served.ca.read_text()))


def test_java_reads_a_jks_store(served: Served, tmp_path: Path) -> None:
    ders, ca = _ders(served, tmp_path)
    store = tmp_path / "cacerts"
    store.write_bytes(_jks(ders, "secret"))
    options = _java(served, store, "secret")
    assert _store_ders(options) == {*ders, ca}
    assert java_options(served, {"JAVA_TOOL_OPTIONS": options},
                        served.ca_bundle.parent / "env") == options
    # the JDK's own list, found through JAVA_HOME
    cacerts = tmp_path / "jdk" / "lib" / "security" / "cacerts"
    cacerts.parent.mkdir(parents=True)
    cacerts.write_bytes(_jks(ders))
    assert java_options(served, {"JAVA_HOME": str(tmp_path / "jdk")},
                        served.ca_bundle.parent / "env") == options
    # a private key entry is skipped, with its chain
    store.write_bytes(_jks(ders[:1], key_chain=(ders[1], ca)))
    assert _store_ders(_java(served, store, "changeit")) == {ders[0], ca}


def test_java_checks_a_jks_store_as_java_does(served: Served, tmp_path: Path) -> None:
    ders, ca = _ders(served, tmp_path)
    store = tmp_path / "store.jks"
    good = _jks(ders, "secret")
    store.write_bytes(good)
    assert _store_ders(_java(served, store)) == {*ders, ca}  # no password: not verified
    with pytest.raises(MockyardError, match="trustStorePassword is not its password"):
        _java(served, store, "wrong")
    store.write_bytes(good[:-1] + bytes([good[-1] ^ 1]))
    with pytest.raises(MockyardError, match="damaged"):
        _java(served, store, "secret")
    for cut in (6, 40, len(good) // 2, len(good) - 1):  # with or without a password
        store.write_bytes(good[:cut])
        with pytest.raises(MockyardError, match="truncated"):
            _java(served, store)
    store.write_bytes(_jks(ders, tag=3))
    with pytest.raises(MockyardError, match="unsupported kind"):
        _java(served, store)


@pytest.mark.parametrize("kind", ["JKS", "JCEKS"])
def test_java_reads_what_keytool_writes(served: Served, tmp_path: Path, kind: str) -> None:
    keytool = shutil.which("keytool")
    if keytool is None or subprocess.run([keytool, "-help"], capture_output=True).returncode:
        pytest.skip("no working keytool on PATH")
    ders, ca = _ders(served, tmp_path)
    store = tmp_path / "store.jks"
    for i, der in enumerate(ders):
        (tmp_path / "cert.der").write_bytes(der)
        subprocess.run([keytool, "-importcert", "-noprompt", "-storetype", kind,
                        "-keystore", str(store), "-storepass", "secret", "-alias", f"é-{i}",
                        "-file", str(tmp_path / "cert.der")], check=True, capture_output=True)
    assert store.read_bytes()[:4] == bytes.fromhex(
        {"JKS": "feedfeed", "JCEKS": "cececece"}[kind])
    assert _store_ders(_java(served, store, "secret")) == {*ders, ca}
