"""Load a mock folder (``mock.yaml``, ``mock.py``, ``stubs.yaml``) under an isolated module name.

Each load imports the folder as a fresh package ``_mockyard_mock_<name>_<n>``, so two mocks can
both have ``mock.py`` and a ``helpers.py`` (imported as ``from .helpers import x``), and a reload
never sees stale modules. Bytecode is neither read nor written: edits are always picked up and
the consumer's folder stays clean.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.abc
import importlib.machinery
import itertools
import sys
import threading
import traceback
import types
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from starlette.types import ASGIApp

from mockyard.mocks.helper import Mock, route_list, route_template
from mockyard.mocks.spec import MockConfig, MockSpecError, Stub, load_stubs

_counter = itertools.count(1)
_lock = threading.Lock()


class _Finder(importlib.abc.MetaPathFinder):
    """Resolves ``<package>.<module>`` for registered mock packages, straight from source."""

    def __init__(self) -> None:
        self.packages: dict[str, Path] = {}

    def find_spec(self, fullname: str, path: Any = None, target: Any = None) -> Any:
        pkg, _, rest = fullname.partition(".")
        folder = self.packages.get(pkg)
        if folder is None or not rest:
            return None
        rel = Path(*rest.split("."))
        candidates = ((folder / rel / "__init__.py", True), (folder / f"{rel}.py", False))
        for candidate, is_pkg in candidates:
            if candidate.is_file():
                spec = importlib.machinery.ModuleSpec(
                    fullname, _Loader(candidate), origin=str(candidate), is_package=is_pkg
                )
                if is_pkg:
                    spec.submodule_search_locations = [str(candidate.parent)]
                spec.has_location = True
                return spec
        return None


class _Loader(importlib.abc.Loader):
    def __init__(self, path: Path) -> None:
        self.path = path

    def create_module(self, spec: importlib.machinery.ModuleSpec) -> None:
        return None

    def exec_module(self, module: types.ModuleType) -> None:
        source = self.path.read_bytes()
        module.__file__ = str(self.path)
        exec(compile(source, str(self.path), "exec", dont_inherit=True), module.__dict__)


_finder = _Finder()


def _install_finder() -> None:
    if _finder not in sys.meta_path:
        sys.meta_path.insert(0, _finder)


def folder_digest(folder: Path) -> str:
    """sha256 over every non-hidden file (relative path + bytes); ignores caches."""
    h = hashlib.sha256()
    for path in sorted(folder.rglob("*")):
        rel = path.relative_to(folder)
        if any(p.startswith(".") or p == "__pycache__" for p in rel.parts) or not path.is_file():
            continue
        if path.suffix == ".pyc":
            continue
        h.update(rel.as_posix().encode() + b"\0")
        h.update(hashlib.sha256(path.read_bytes()).digest())
    return h.hexdigest()


def is_mock_folder(path: Path) -> bool:
    return path.is_dir() and (path / "mock.yaml").is_file() and not path.name.startswith(".")


@dataclass
class LoadedMock:
    """One imported version of a mock folder."""

    folder: Path
    config: MockConfig
    stubs: list[Stub]
    app: ASGIApp | None
    mock: Mock | None
    module: types.ModuleType | None
    package: str | None
    digest: str
    _routes: Any = field(default=None, repr=False)
    spec: dict[str, Any] | None = field(default=None, repr=False)
    """The parsed ``openapi`` document, when mock.yaml names one that loads."""
    spec_error: str | None = None

    @property
    def name(self) -> str:
        return self.config.name

    @property
    def opaque(self) -> bool:
        """True for a plain ASGI app whose routes cannot be listed (every call goes to it)."""
        return self.app is not None and self._routes is None

    def routes(self) -> list[tuple[str, str]]:
        """Handler routes ``[(method, template)]`` (empty for an opaque app)."""
        return route_list(self._routes) if self._routes is not None else []

    def handler_route(self, method: str, path: str) -> str | None:
        if self.app is None:
            return None
        if self._routes is None:
            return path
        return route_template(self._routes, method, path)

    def stub_for(self, method: str, path: str, headers: Any, body: Any) -> tuple[int, Stub] | None:
        for i, stub in enumerate(self.stubs):
            if stub.pattern.matches(method, path, headers, body):
                return i, stub
        return None

    def reset(self) -> None:
        if self.mock is not None:
            self.mock.reset()
        elif self.module is not None and callable(getattr(self.module, "reset", None)):
            self.module.reset()

    def import_submodule(self, name: str) -> types.ModuleType:
        """Import ``<folder>/<name>.py`` inside this mock's package (self-tests)."""
        if self.package is None:
            raise MockSpecError(f"mock {self.name!r} has no mock.py")
        full = f"{self.package}.{name}"
        sys.modules.pop(full, None)
        return importlib.import_module(full)

    def unload(self) -> None:
        if self.package is None:
            return
        with _lock:
            _finder.packages.pop(self.package, None)
            prefix = self.package + "."
            for key in [k for k in sys.modules if k == self.package or k.startswith(prefix)]:
                del sys.modules[key]


def load_mock(folder: Path) -> LoadedMock:
    """Import one mock folder. Raises :class:`MockSpecError` with an actionable message."""
    folder = folder.resolve()
    digest = folder_digest(folder)
    config = MockConfig.load(folder)
    stubs = load_stubs(folder / "stubs.yaml")
    spec, spec_error = _load_spec(folder, config)
    source = folder / "mock.py"
    if not source.is_file():
        if not stubs and not config.proxy and not config.spec_fallback:
            raise MockSpecError(
                f"{folder}: no mock.py, no stubs.yaml entries, no proxy and no spec_fallback; "
                "add a mock.py that exports `mock = Mock(...)` (see `mockyard mock new`), or "
                f"generate stubs (`mockyard mock capture {config.name}` after recording "
                f"through a proxy, or `mockyard mock from-spec {config.name}`)"
            )
        return LoadedMock(folder, config, stubs, None, None, None, None, digest,
                          spec=spec, spec_error=spec_error)

    safe = config.name.replace("-", "_")
    package = f"_mockyard_mock_{safe}_{next(_counter)}"
    pkg_module = types.ModuleType(package)
    pkg_module.__path__ = [str(folder)]
    pkg_module.__package__ = package
    with _lock:
        _install_finder()
        _finder.packages[package] = folder
        sys.modules[package] = pkg_module
    loaded = LoadedMock(folder, config, stubs, None, None, None, package, digest,
                        spec=spec, spec_error=spec_error)
    try:
        module = importlib.import_module(f"{package}.mock")
    except BaseException as exc:
        loaded.unload()
        if isinstance(exc, KeyboardInterrupt | SystemExit):
            raise
        raise MockSpecError(_import_error(folder, exc)) from exc
    loaded.module = module
    exported_mock = getattr(module, "mock", None)
    app = getattr(module, "app", None)
    if isinstance(exported_mock, Mock):
        if exported_mock.name != config.name:
            loaded.unload()
            raise MockSpecError(
                f"{source}: Mock({exported_mock.name!r}) does not match name {config.name!r} in "
                "mock.yaml; use the same name in both"
            )
        loaded.mock = exported_mock
        loaded.app = exported_mock
        loaded._routes = exported_mock.routes
    elif app is not None and callable(app):
        loaded.app = app
        routes = getattr(app, "routes", None)
        loaded._routes = list(routes) if isinstance(routes, list) else None
    else:
        loaded.unload()
        raise MockSpecError(
            f"{source}: export `mock = Mock({config.name!r})` (mockyard.mocks.Mock) or `app` "
            "(any ASGI application)"
        )
    return loaded


def _load_spec(folder: Path, config: MockConfig) -> tuple[dict[str, Any] | None, str | None]:
    """Parse the mock's API description. A broken one is a load error only with spec_fallback
    (it would answer calls); otherwise it only disables spec-based suggestions."""
    if not config.openapi:
        return None, None
    from mockyard.mocks.openapi import load_spec

    try:
        return load_spec((folder / config.openapi).resolve()), None
    except MockSpecError as exc:
        if config.spec_fallback:
            raise MockSpecError(f"{folder.name}/mock.yaml spec_fallback: {exc}") from exc
        return None, str(exc)


def _import_error(folder: Path, exc: BaseException) -> str:
    frames = [
        f"{Path(f.filename).name}:{f.lineno}"
        for f in traceback.extract_tb(exc.__traceback__)
        if f.filename.startswith(str(folder))
    ]
    where = f" at {frames[-1]}" if frames else ""
    if isinstance(exc, SyntaxError) and exc.filename:
        where = f" at {Path(exc.filename).name}:{exc.lineno}"
    msg = f"{folder.name}/mock.py failed to import{where}: {type(exc).__name__}: {exc}"
    if isinstance(exc, ModuleNotFoundError) and exc.name and (
        (folder / f"{exc.name}.py").is_file() or (folder / exc.name).is_dir()
    ):
        msg += f"; import local modules relatively: `from .{exc.name} import ...`"
    if isinstance(exc, MockSpecError):
        msg = f"{folder.name}/mock.py{where}: {exc}"
    return msg
