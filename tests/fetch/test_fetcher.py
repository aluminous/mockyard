from __future__ import annotations

import shutil
import subprocess
import threading
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path

import pytest

from mockyard.fetch.cache import Cache, sha256_bytes
from mockyard.fetch.curl import Curl, parse_certs
from mockyard.fetch.errors import (
    DigestMismatchError,
    HTTPStatusError,
    OfflineMissError,
    TLSVerifyError,
)
from mockyard.fetch.fetcher import BearerToken, Fetcher

from .fakeregistry import FakeServer, RecordingRunner, all_argv_text

DATA = bytes(range(256)) * 4096  # 1 MiB


def test_pinned_download_is_cached_and_not_repeated(server: FakeServer, fetcher: Fetcher):
    server.state.files["a.bin"] = DATA
    p = fetcher.download(f"{server.url}/files/a.bin", sha256=sha256_bytes(DATA))
    assert p.read_bytes() == DATA
    assert p.parent == fetcher.cache.blobs_dir and p.name == sha256_bytes(DATA)[7:]
    n = len(server.requests())
    assert fetcher.download(f"{server.url}/files/a.bin", sha256=sha256_bytes(DATA)) == p
    assert len(server.requests()) == n
    assert not list(fetcher.cache.tmp_dir.glob("*.partial"))


def test_unpinned_first_fetch_records_url_and_reuses_it(server: FakeServer, fetcher: Fetcher,
                                                         tmp_path: Path):
    url = f"{server.url}/files/b.txt"
    server.state.files["b.txt"] = b"version 1"
    p = fetcher.download(url, dest=tmp_path / "out" / "b.txt", mode=0o755)
    assert p.read_bytes() == b"version 1" and p.stat().st_mode & 0o777 == 0o755
    assert fetcher.cache.lookup_url(url) == sha256_bytes(b"version 1")
    server.state.files["b.txt"] = b"version 2"
    assert fetcher.download(url).read_bytes() == b"version 1"  # index hit, no request
    assert fetcher.download(url, refresh=True).read_bytes() == b"version 2"


def test_digest_mismatch_names_both_values_and_stores_nothing(server: FakeServer,
                                                              fetcher: Fetcher):
    server.state.files["c"] = b"actual content"
    wanted = sha256_bytes(b"something else")
    with pytest.raises(DigestMismatchError) as e:
        fetcher.download(f"{server.url}/files/c", sha256=wanted, what="c-file")
    assert wanted in e.value.message and sha256_bytes(b"actual content") in e.value.message
    assert "c-file" in e.value.message
    assert not fetcher.cache.has(sha256_bytes(b"actual content"))
    assert not list(fetcher.cache.tmp_dir.glob("*.partial"))


def test_resume_after_cut_connection(server: FakeServer, fetcher: Fetcher):
    server.state.files["big"] = DATA
    server.state.cut_after["/files/big"] = 300_000
    p = fetcher.download(f"{server.url}/files/big", sha256=sha256_bytes(DATA))
    assert p.read_bytes() == DATA
    gets = server.requests("/files/big")
    assert len(gets) == 2
    assert "range" not in gets[0].headers
    assert gets[1].headers["range"] == "bytes=300000-"


def test_retry_on_503_then_success(server: FakeServer, fetcher: Fetcher):
    server.state.files["flaky"] = b"ok now"
    server.state.fail_times["/files/flaky"] = 2
    assert fetcher.download(f"{server.url}/files/flaky").read_bytes() == b"ok now"
    assert len(server.requests("/files/flaky")) == 3


def test_404_is_an_http_error_with_hint(server: FakeServer, fetcher: Fetcher):
    with pytest.raises(HTTPStatusError) as e:
        fetcher.download(f"{server.url}/files/missing")
    assert e.value.status == 404 and e.value.hint and "does not exist" in e.value.hint


def test_redirect_to_other_host_never_forwards_credentials(server: FakeServer, cdn: FakeServer,
                                                           fetcher: Fetcher,
                                                           runner: RecordingRunner):
    cdn.state.files["x"] = DATA
    server.state.redirect_files["x"] = f"{cdn.url}/files/x?signature=s3cr3t-sig"
    token = "very-secret-bearer-token-value"
    p = fetcher.download(f"{server.url}/files/x", sha256=sha256_bytes(DATA),
                         credentials=BearerToken(token))
    assert p.read_bytes() == DATA
    assert server.requests("/files/x")[0].headers["authorization"] == f"Bearer {token}"
    assert all("authorization" not in r.headers for r in cdn.requests())
    # The token travels on curl's stdin, never on its command line.
    assert token not in all_argv_text(runner)
    assert any(token in (stdin or "") for _, stdin in runner.calls)
    assert fetcher.stats.redirect_hosts == {"127.0.0.1"}


def test_offline_miss_names_the_artifact(server: FakeServer, cache: Cache):
    offline = Fetcher(cache, offline=True)
    with pytest.raises(OfflineMissError) as e:
        offline.download(f"{server.url}/files/k", sha256="ab" * 32, what="kind binary")
    assert "kind binary" in e.value.message and "ab" * 32 in e.value.message
    assert server.requests() == []


def test_offline_hit_after_online_fetch(server: FakeServer, fetcher: Fetcher):
    server.state.files["t"] = b"tool"
    url = f"{server.url}/files/t"
    fetcher.download(url)
    offline = Fetcher(fetcher.cache, offline=True)
    assert offline.download(url).read_bytes() == b"tool"
    assert offline.download(url, sha256=sha256_bytes(b"tool")).read_bytes() == b"tool"


def test_user_agent_defaults_to_curls_own_and_is_configurable(server: FakeServer,
                                                              fetcher: Fetcher, cache: Cache):
    assert fetcher.request(f"{server.url}/ua").body.startswith(b"curl/")
    custom = Fetcher(cache, curl=Curl(user_agent="corp-agent/1.0"), offline=False)
    assert custom.request(f"{server.url}/ua").body == b"corp-agent/1.0"


def test_parse_certs_reads_curl_cert_output():
    text = ("Subject:CN = example.com\nIssuer:C = US, O = Example CA, CN = Example R1\n"
            "Cert:-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"
            "Subject:C = US, O = Example CA, CN = Example R1\nIssuer:CN = Example Root\n")
    certs = parse_certs(text)
    assert [c.subject for c in certs] == ["CN = example.com",
                                          "C = US, O = Example CA, CN = Example R1"]
    assert certs[-1].issuer == "CN = Example Root"
    assert certs[0].pem.startswith("-----BEGIN CERTIFICATE-----")


@pytest.fixture
def tls_server(tmp_path: Path):
    if not shutil.which("openssl"):
        pytest.skip("openssl not available")
    key, cert = tmp_path / "key.pem", tmp_path / "cert.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=127.0.0.1/O=Mockyard Test Interception CA",
                    "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
    import ssl

    httpd = HTTPServer(("127.0.0.1", 0), SimpleHTTPRequestHandler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield httpd.server_address[1]
    httpd.shutdown()
    httpd.server_close()


def test_tls_failure_reports_issuer_and_what_to_do(tls_server: int, fetcher: Fetcher):
    with pytest.raises(TLSVerifyError) as e:
        fetcher.download(f"https://127.0.0.1:{tls_server}/x", sha256="cd" * 32)
    err = e.value
    assert err.issuer and "Mockyard Test Interception CA" in err.issuer
    assert "Mockyard Test Interception CA" in err.message
    assert err.hint and "keychain" in err.hint and "mockyard doctor" in err.hint
