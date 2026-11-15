from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from mockyard.fetch.cache import Cache
from mockyard.fetch.curl import Curl
from mockyard.fetch.fetcher import Fetcher
from mockyard.fetch.oci import RegistryClient

from .fakeregistry import FakeServer, RecordingRunner


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers", "network: real downloads from the internet (opt in with MOCKYARD_NETWORK=1)")
    config.addinivalue_line(
        "markers", "jenkins: slow Jenkins start under Podman (opt in with MOCKYARD_JENKINS=1)")


@pytest.fixture(autouse=True)
def _hermetic_env(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory,
                  request: pytest.FixtureRequest) -> None:
    if request.node.get_closest_marker("network"):
        return
    for var in ("https_proxy", "HTTPS_PROXY", "http_proxy", "ALL_PROXY", "all_proxy",
                "MOCKYARD_CACHE", "MOCKYARD_OFFLINE", "MOCKYARD_USER_AGENT",
                "MOCKYARD_REGISTRY_AUTH_FILE", "REGISTRY_AUTH_FILE", "MOCKYARD_REGISTRY_MIRRORS"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    # Ignore the developer's ~/.curlrc in hermetic tests.
    monkeypatch.setenv("CURL_HOME", str(tmp_path_factory.mktemp("curlhome")))


@pytest.fixture
def server() -> Iterator[FakeServer]:
    s = FakeServer()
    yield s
    s.close()


@pytest.fixture
def cdn() -> Iterator[FakeServer]:
    s = FakeServer()
    yield s
    s.close()


@pytest.fixture
def cache(tmp_path: Path) -> Cache:
    return Cache(tmp_path / "cache")


@pytest.fixture
def runner() -> RecordingRunner:
    return RecordingRunner()


@pytest.fixture
def fetcher(cache: Cache, runner: RecordingRunner) -> Fetcher:
    return Fetcher(cache, curl=Curl(runner=runner, connect_timeout=5), offline=False,
                   attempts=4, backoff=0.01)


@pytest.fixture
def client(fetcher: Fetcher) -> RegistryClient:
    return RegistryClient(fetcher, mirrors={})
