"""`mockyard doctor`: folders mounted from outside the workspace, proxy variables."""

from __future__ import annotations

from pathlib import Path

import pytest
from fakes import FakeRunner

from mockyard.cluster.doctor import check_folder_shared, check_loopback_proxy, outside_folders
from mockyard.cluster.engine import ContainerEngine
from mockyard.cluster.topology import load_topology


@pytest.fixture
def vm(monkeypatch: pytest.MonkeyPatch) -> tuple[FakeRunner, set[Path]]:
    """A Podman VM that sees the files under the folders in the returned set."""
    monkeypatch.setattr("mockyard.cluster.doctor.sys.platform", "darwin")
    monkeypatch.setattr("mockyard.cluster.engine.sys.platform", "darwin")
    runner, shared = FakeRunner(), set()

    def cat(argv: tuple[str, ...], _i: str | None) -> tuple[int, str, str]:
        path = Path(argv[-1].split(" ", 1)[1].strip("'"))
        if path.exists() and any(path.is_relative_to(s) for s in shared):
            return 0, path.read_text(), ""
        return 1, "", "no such file"

    runner.on("machine", "ssh", fn=cat)
    return runner, shared


def test_cache_and_mocks_outside_the_workspace_are_checked(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vm: tuple[FakeRunner, set[Path]]
) -> None:
    runner, shared = vm
    ws, cache, mocks = tmp_path / "ws", tmp_path / "cache", tmp_path / "mocks"
    ws.mkdir()
    mocks.mkdir()
    topo = ws / "mockyard.yaml"
    topo.write_text(f"schema: 1\nname: d\nclusters:\n  main: {{roles: [hub, target]}}\n"
                    f"mounts: {{mocks: {mocks}}}\n")
    monkeypatch.setenv("MOCKYARD_CACHE", str(cache / "not-yet"))  # checked through its parent
    found = outside_folders(load_topology(topo), ws)
    assert [(n, f) for n, f, _ in found] == [("cache-shared", (cache / "not-yet").resolve()),
                                             ("mocks-shared", mocks.resolve())]
    engine = ContainerEngine("podman", runner)
    cache.mkdir()
    shared.add(cache.resolve())
    checks = [check_folder_shared(engine, n, f, m) for n, f, m in found]
    assert [(c.name, c.level) for c in checks if c] == [("cache-shared", "ok"),
                                                         ("mocks-shared", "fail")]
    assert "registry proxy" not in checks[1].detail and "mocks mount" in checks[1].detail
    assert not list(cache.iterdir()) and not list(mocks.iterdir())  # sentinels removed
    monkeypatch.setenv("MOCKYARD_CACHE", str(ws / ".tools" / "cache"))
    assert [n for n, _, _ in outside_folders(None, ws)] == []  # inside: the workspace check


def test_proxy_without_loopback_in_no_proxy_is_information() -> None:
    assert check_loopback_proxy({}) is None
    assert check_loopback_proxy({"NO_PROXY": "localhost"}) is None
    check = check_loopback_proxy({"HTTPS_PROXY": "http://proxy:3128", "no_proxy": "localhost"})
    assert check is not None and check.level == "ok" and check.ok
    assert "HTTPS_PROXY" in check.detail and "lacks 127.0.0.1" in check.detail
    assert check_loopback_proxy({"http_proxy": "http://p:1",
                                 "NO_PROXY": "127.0.0.1, localhost,.corp"}) is None
