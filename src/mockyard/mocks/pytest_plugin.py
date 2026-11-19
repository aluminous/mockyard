"""Run mock self-tests (``mocks/<name>/test_mock.py``) under the project's own pytest.

Enable in the application's root ``conftest.py``::

    pytest_plugins = ["mockyard.mocks.pytest_plugin"]

Each ``test_mock.py`` next to a ``mock.yaml`` is imported inside its mock's isolated package
(so several mocks' ``test_mock.py`` files do not collide), and gets the ``mock`` and ``client``
fixtures, with state reset before each test, exactly as ``mockyard mock check`` runs them
(``client`` reaches the mock as the host serves it: handlers, then ``stubs.yaml``, then the
spec fallback, never the proxy).
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from mockyard.mocks.loader import LoadedMock, load_mock

_LOADED: dict[Path, LoadedMock] = {}


def _loaded_for(folder: Path) -> LoadedMock:
    folder = folder.resolve()
    if folder not in _LOADED:
        _LOADED[folder] = load_mock(folder)
    return _LOADED[folder]


class MockTestModule(pytest.Module):
    def _getobj(self) -> Any:
        module = _loaded_for(self.path.parent).import_submodule("test_mock")
        # module-level fixtures win over the project's conftest ones (a web project's own
        # `client` fixture must not reach a mock's self-tests)
        module._mockyard_mock_fixture = mock
        module._mockyard_client_fixture = client
        return module


def pytest_pycollect_makemodule(module_path: Path, parent: Any) -> Any:
    if module_path.name == "test_mock.py" and (module_path.parent / "mock.yaml").is_file():
        return MockTestModule.from_parent(parent, path=module_path)
    return None


def pytest_sessionfinish(session: Any) -> None:
    for loaded in _LOADED.values():
        loaded.unload()
    _LOADED.clear()


@pytest.fixture(name="mock")
def mock(request: pytest.FixtureRequest) -> Any:
    loaded = _loaded_for(Path(request.node.path).parent)
    if loaded.mock is None:
        pytest.fail("the `mock` fixture needs mock.py to export `mock = Mock(...)`")
    loaded.reset()
    return loaded.mock


@pytest.fixture(name="client")
def client(request: pytest.FixtureRequest) -> Iterator[TestClient]:
    loaded = _loaded_for(Path(request.node.path).parent)
    if loaded.app is None:
        pytest.fail("the `client` fixture needs mock.py")
    loaded.reset()
    from mockyard.mocks.check import self_test_client

    c, _ = self_test_client(loaded)  # served like the host: handlers, then stubs.yaml
    with c:
        yield c
