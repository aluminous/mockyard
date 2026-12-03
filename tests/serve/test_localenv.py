"""serve/localenv.py: the variables `serve env`/`serve exec`/`yard.env()` set are additive to
the caller's environment and stable when applied to their own output."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from mockyard.core.ca import load_or_create, write_trust_files
from mockyard.core.trust import pem_blocks, trust_base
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
    from cryptography.hazmat.primitives.serialization import pkcs12

    caller = {"PATH": os.environ["PATH"], "JAVA_TOOL_OPTIONS": "-Xmx256m"}
    options = java_options(served, caller, served.ca_bundle.parent / "env")
    assert options.startswith("-Xmx256m -Dhttps.proxyHost=127.0.0.1 -Dhttps.proxyPort=7399")
    assert "-Dhttp.nonProxyHosts=localhost|127.*|[::1]" in options
    store = Path(options.split("-Djavax.net.ssl.trustStore=", 1)[1].split()[0])
    with pytest.warns():  # the JDK's list has a negative serial number (cryptography warns)
        loaded = pkcs12.load_pkcs12(store.read_bytes(), b"changeit")
    assert len(loaded.additional_certs) > 50  # the JDK's own CAs plus ours
    # stable when run inside itself
    assert java_options(served, {**caller, "JAVA_TOOL_OPTIONS": options},
                        served.ca_bundle.parent / "env") == options
