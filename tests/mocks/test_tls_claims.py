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
