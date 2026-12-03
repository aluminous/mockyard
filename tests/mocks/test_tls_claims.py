"""`hostnames` entries and TLS (docs/mocks.md, "Hostnames and ports"): a bare hostname answers
on HTTP and HTTPS; `host:port` claims a plain port, `https://host:port` a TLS port."""

from __future__ import annotations

from pathlib import Path

import pytest

from mockyard.mocks.check import claimed_ports
from mockyard.mocks.spec import MockConfig, MockSpecError


def parse(hosts: list[str]) -> MockConfig:
    return MockConfig.parse({"name": "vendor", "hostnames": hosts}, where="mock.yaml",
                            folder_name=None)


def test_entries() -> None:
    cfg = parse(["api.vendor.test", "b.vendor.test:9090", "https://c.vendor.test:8443",
                 "https://d.vendor.test", "http://e.vendor.test:8081", "f.vendor.test:80",
                 "https://g.vendor.test:443/"])
    assert cfg.hostnames == ("vendor", "api.vendor.test", "b.vendor.test", "c.vendor.test",
                             "d.vendor.test", "e.vendor.test", "f.vendor.test", "g.vendor.test")
    assert cfg.ports == (8081, 9090) and cfg.tls_ports == (8443,)


@pytest.mark.parametrize(("entry", "message"), [
    ("x.test:443", "port 443 is the HTTPS port of every claimed hostname"),
    ("https://x.test:80", "port 80 is the plain HTTP port"),
    ("https://x.test/v1", "no path"),
    ("ftp://x.test", "no path"),
    ("https://x.test:0", "the port must be 1-65535"),
])
def test_bad_entries(entry: str, message: str) -> None:
    with pytest.raises(MockSpecError, match=message):
        parse([entry])


def test_a_port_speaks_one_protocol() -> None:
    with pytest.raises(MockSpecError, match="claimed both as plain HTTP"):
        parse(["a.test:9090", "https://b.test:9090"])


def test_claimed_tls_ports(tmp_path: Path) -> None:
    (tmp_path / "vendor").mkdir()
    (tmp_path / "vendor" / "mock.yaml").write_text(
        "name: vendor\nhostnames: [a.test, 'a.test:9090', 'https://a.test:8443']\n")
    assert claimed_ports(tmp_path) == [9090]
    assert claimed_ports(tmp_path, tls=True) == [8443]


def test_mock_new_accepts_urls(tmp_path: Path) -> None:
    from mockyard.mocks.scaffold import new_mock

    folder = new_mock(tmp_path, "vendor", ["https://api.vendor.com/v1?x=1",
                                           "https://pay.vendor.com:8443", "http://old.vendor.com",
                                           "metrics.vendor.com:9090"])
    cfg = MockConfig.load(folder)
    assert cfg.hostnames == ("vendor", "api.vendor.com", "pay.vendor.com", "old.vendor.com",
                             "metrics.vendor.com")
    assert cfg.tls_ports == (8443,) and cfg.ports == (9090,)


def test_scan_treats_https_urls_as_it_treats_http_ones(tmp_path: Path) -> None:
    """`mock scan` proposes the same client_calls for `https://` URLs as for `http://` ones
    (path, method, confidence; the host is only a note)."""
    from mockyard.mocks.scan import scan

    def proposals(scheme: str) -> list[tuple[str, str, str]]:
        (tmp_path / scheme).mkdir()
        (tmp_path / scheme / "app.py").write_text(
            "import requests\n\n"
            f"def a():\n    return requests.get('{scheme}://api.vendor.test/v1/items?x=1')\n\n"
            f"def b(i):\n    return requests.post(f'{scheme}://api.vendor.test/v1/items/{{i}}')\n")
        found = scan(tmp_path / scheme, name="vendor", relative_to=tmp_path / scheme)
        return sorted((p["method"], p["path"], p["confidence"]) for p in found["proposals"])

    assert proposals("https") == proposals("http") == [
        ("GET", "/v1/items", "high"), ("POST", "/v1/items/{i}", "high")]
