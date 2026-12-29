"""The ``yard`` pytest fixture (registered through the ``pytest11`` entry point).

Inert unless a test requests ``yard``: options are added, nothing is started or imported
beyond this module. Per test: set the test id, reset to baseline; after a failure, copy the
epoch's state tree and journal slice to ``artifacts/mockyard/<test id>/``; after a pass,
verify mocks (unmatched calls and unmet expectations fail the test; never on top of a real
failure). See ``docs/testing.md``.
"""

from __future__ import annotations

import os
from collections.abc import Generator, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from mockyard.testing.backend import Backend
    from mockyard.testing.yard import Yard, YardSession

_YARD_KEY = pytest.StashKey["Yard"]()
_ARTIFACTS_KEY = pytest.StashKey[list[str]]()
_TIMINGS_KEY = pytest.StashKey["SessionTimings"]()
_START_KEY = pytest.StashKey[float]()


def pytest_configure(config: pytest.Config) -> None:
    import time

    config.stash[_START_KEY] = time.monotonic()  # "pytest start" for yard.timings


def pytest_addhooks(pluginmanager: pytest.PytestPluginManager) -> None:
    from mockyard.testing import hookspec

    pluginmanager.add_hookspecs(hookspec)


def _conftest_reset_hook(config: pytest.Config, session: YardSession) -> None:
    """`def pytest_mockyard_reset(yard)` in a conftest.py becomes a reset hook of the session
    (after the topology's `reset_hook`); with none, nothing is added."""
    hook = config.hook.pytest_mockyard_reset
    files = sorted({str(i.plugin_name) for i in hook.get_hookimpls()})  # the conftest's path
    if files:
        session.add_reset_hook(lambda yard: hook(yard=yard),
                               label=f"pytest_mockyard_reset ({', '.join(files)})")


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("mockyard", "mockyard test environment (the yard fixture)")
    group.addoption("--mockyard-backend", choices=["local", "attach", "cluster"], default=None,
                    help="where the stack runs (default local; env MOCKYARD_BACKEND)")
    group.addoption("--mockyard-config", default=None,
                    help="config directory (ghes.yaml, ghes/...); env MOCKYARD_CONFIG")
    group.addoption("--mockyard-mocks", default=None,
                    help="mocks directory (default ./mocks if present); env MOCKYARD_MOCKS")
    group.addoption("--mockyard-attach", default=None, metavar="URL",
                    help="attach to a running control (implies --mockyard-backend attach); "
                         "env MOCKYARD_ATTACH")
    group.addoption("--mockyard-keep", action="store_true", default=None,
                    help="keep the local workspace (state, journal, logs) after the run")
    group.addoption("--mockyard-workspace", default=None,
                    help="local backend workspace (default .mockyard/pytest); cluster backend: "
                         "the environment workspace (default: the topology's folder)")
    group.addoption("--mockyard-artifacts", default=None,
                    help="failure artifacts root (default artifacts/mockyard)")
    group.addoption("--mockyard-topology", default=None, metavar="FILE",
                    help="cluster backend: the topology file (env MOCKYARD_TOPOLOGY)")
    group.addoption("--mockyard-no-up", action="store_true", default=None,
                    help="cluster backend: attach only; fail if the environment is not up")
    group.addoption("--mockyard-env-name", default=None,
                    help="cluster backend: override the topology's environment name")
    group.addoption("--mockyard-offline", action="store_true", default=None,
                    help="cluster backend: bring the environment up with no network access "
                         "(every artifact from the cache); env MOCKYARD_OFFLINE=1")
    group.addoption("--mockyard-timings", action="store_true", default=None,
                    help="print where the session's time went (setup, resets, waits) in the "
                         "summary; env MOCKYARD_TIMINGS=1 (yard.timings has it either way)")
    group.addoption("--mockyard-bundle", default=None, metavar="TAR",
                    help="cluster backend: import this offline bundle and run offline; "
                         "env MOCKYARD_BUNDLE")
    for name, help_text in (("mockyard_config", "default for --mockyard-config"),
                            ("mockyard_mocks", "default for --mockyard-mocks"),
                            ("mockyard_backend", "default for --mockyard-backend"),
                            ("mockyard_topology", "default for --mockyard-topology")):
        parser.addini(name, help_text, default=None)


def _setting(config: pytest.Config, name: str) -> Any:
    """Command line, then environment ``MOCKYARD_<NAME>``, then ini ``mockyard_<name>``."""
    value = config.getoption(f"--mockyard-{name.replace('_', '-')}")
    if value is None:
        value = os.environ.get(f"MOCKYARD_{name.upper()}") or None
    if value is None and name in ("config", "mocks", "backend", "topology"):
        value = config.getini(f"mockyard_{name}") or None
    return value


TRUE = ("1", "true", "yes", "on")
FALSE = ("", "0", "false", "no", "off")


def _flag(config: pytest.Config, name: str) -> bool:
    """A boolean setting: the command-line flag, else ``MOCKYARD_<NAME>`` (1/true/yes/on or
    0/false/no/off, any case; anything else is a usage error)."""
    if config.getoption(f"--mockyard-{name.replace('_', '-')}"):
        return True
    variable = f"MOCKYARD_{name.upper()}"
    raw = os.environ.get(variable, "")
    if raw.strip().lower() in TRUE:
        return True
    if raw.strip().lower() in FALSE:
        return False
    raise pytest.UsageError(f"{variable}={raw!r} is not a boolean: use 1, true, yes or on "
                            "(or 0, false, no, off)")


def _path(config: pytest.Config, name: str) -> Path | None:
    """A path setting: relative to the directory pytest was started in when it came from the
    command line or the environment (as a shell user expects), to the rootdir from the ini."""
    value = _setting(config, name)
    if value is None:
        return None
    path = Path(value)
    if path.is_absolute():
        return path
    given = config.getoption(f"--mockyard-{name.replace('_', '-')}") is not None or \
        os.environ.get(f"MOCKYARD_{name.upper()}")
    base = config.invocation_params.dir if given else config.rootpath
    return Path(base) / path


def make_backend(config: pytest.Config) -> Backend:
    from mockyard.testing.backend import AttachBackend, ClusterBackend, LocalBackend

    attach = _setting(config, "attach")
    kind = _setting(config, "backend") or ("attach" if attach else "local")
    if kind == "attach":
        if not attach:
            raise pytest.UsageError("--mockyard-backend attach needs --mockyard-attach URL")
        return AttachBackend(attach)
    if kind == "cluster":
        topology = _path(config, "topology")
        if topology is None:
            raise pytest.UsageError("--mockyard-backend cluster needs --mockyard-topology FILE")
        keep, no_up, offline = (_flag(config, n) for n in ("keep", "no_up", "offline"))
        # --mockyard-workspace: where .mockyard/ and .tools/ live (default: the topology's folder)
        return ClusterBackend(topology, workspace=_path(config, "workspace"),
                              env_name=_setting(config, "env_name"), up=not no_up, keep=keep,
                              offline=offline, bundle=_path(config, "bundle"))
    root = Path(config.rootpath)
    mocks = _path(config, "mocks")
    if mocks is None and (root / "mocks").is_dir():
        mocks = root / "mocks"
    keep = _flag(config, "keep")
    workspace = _path(config, "workspace")
    return LocalBackend(workspace or root / ".mockyard" / "pytest",
                        config=_path(config, "config"), mocks=mocks, keep=keep,
                        default=workspace is None)


@pytest.fixture(scope="session")
def mockyard_session(request: pytest.FixtureRequest) -> Iterator[YardSession]:
    """The stack for this session, started on first use of ``yard``."""
    from mockyard.testing.backend import BackendError
    from mockyard.testing.timings import SessionTimings
    from mockyard.testing.yard import YardSession

    try:
        backend = make_backend(request.config)
        _timings_wanted(request.config)  # a bad MOCKYARD_TIMINGS fails here, not in the summary
    except pytest.UsageError as exc:
        pytest.fail(f"mockyard: {exc}", pytrace=False)
    timings = SessionTimings(getattr(backend, "name", type(backend).__name__))
    timings.created = request.config.stash.get(_START_KEY, timings.created)
    request.config.stash[_TIMINGS_KEY] = timings
    try:
        with timings.session_start():
            endpoints = backend.start()
    except (BackendError, NotImplementedError) as exc:
        try:  # what start() created (a cluster backend's environment unless --mockyard-keep)
            backend.stop()
        except Exception as stop_exc:  # noqa: BLE001 - never hide the error that matters
            exc = BackendError(f"{exc} (and cleaning up failed: {type(stop_exc).__name__}: "
                               f"{stop_exc})")
        pytest.fail(f"mockyard: {exc}", pytrace=False)
    session = YardSession(endpoints, timings=timings)
    _conftest_reset_hook(request.config, session)
    try:
        yield session
    finally:
        timings.close()
        try:
            session.set_test(None)
        except Exception:
            pass
        session.close()
        if endpoints.close is not None:
            endpoints.close()
        backend.stop()


@pytest.fixture
def yard(mockyard_session: YardSession, request: pytest.FixtureRequest) -> Iterator[Yard]:
    """A clean, baseline stack for this test (see docs/testing.md)."""
    from mockyard.testing.yard import ResetFailed, Yard

    timings = mockyard_session.timings
    test = request.node.nodeid
    handle = Yard(mockyard_session, test)
    try:
        with timings.test_phase(test, "setup"):
            handle.begin()
    except ResetFailed as exc:
        pytest.fail(str(exc), pytrace=False)
    request.node.stash[_YARD_KEY] = handle
    yield handle
    with timings.test_phase(test, "teardown"):
        handle.end()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item: pytest.Item) -> Generator[None, None, None]:
    handle = item.stash.get(_YARD_KEY, None)
    if handle is None:
        return (yield)
    with handle.timings.test_phase(item.nodeid, "body"):
        result = yield  # a failing test raises here: no verification on top of a real failure
    try:
        handle.verify_mocks()
        handle.verify_egress()
        handle.verify_images()
    except AssertionError as exc:
        pytest.fail(str(exc), pytrace=False)
    return result


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]
                              ) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    handle = item.stash.get(_YARD_KEY, None)
    if handle is not None and report.when == "call" and report.failed:
        root = _path(item.config, "artifacts") or (
            Path(item.config.rootpath) / "artifacts" / "mockyard")
        try:
            dest = handle.write_artifacts(root)
            message = f"state tree and journal slice of epoch {handle.epoch}: {dest}"
            item.config.stash.setdefault(_ARTIFACTS_KEY, []).append(str(dest))
        except Exception as exc:  # never hide the real failure behind an artifact problem
            message = f"could not write artifacts: {type(exc).__name__}: {exc}"
        report.sections.append(("mockyard", message))
    return report


def _timings_wanted(config: pytest.Config) -> bool:
    return _flag(config, "timings")


def pytest_terminal_summary(terminalreporter: Any, config: pytest.Config) -> None:
    paths = config.stash.get(_ARTIFACTS_KEY, [])
    timings = config.stash.get(_TIMINGS_KEY, None)
    show = timings is not None and _timings_wanted(config)
    if paths or show:
        terminalreporter.section("mockyard")
        for path in paths:
            terminalreporter.write_line(f"failure artifacts: {path}")
        if show and timings is not None:
            for line in timings.summary_lines():
                terminalreporter.write_line(line)
