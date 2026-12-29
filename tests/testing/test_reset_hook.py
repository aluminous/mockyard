"""The project reset hook: topology ``reset_hook``, ``pytest_mockyard_reset`` in a conftest.py
and ``YardSession.add_reset_hook`` (docs/testing.md, "Reset hook")."""

from __future__ import annotations

import shutil
import textwrap
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest

from mockyard.cluster.topology import load_topology
from mockyard.core.errors import TopologyError
from mockyard.testing import jenkins
from mockyard.testing.backend import Endpoints, reset_hook_info
from mockyard.testing.facades import App
from mockyard.testing.reset_hook import ResetHook
from mockyard.testing.timings import SessionTimings
from mockyard.testing.yard import ResetFailed, Yard, YardSession

TOPOLOGY = "schema: 1\nname: demo\nclusters:\n  hub: {roles: [hub, target]}\n"


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text))
    return path


class Session:
    """What ``Yard.reset`` uses of a session, recording the order of the steps."""

    def __init__(self, order: list[str], *, app: App | None = None,
                 hooks: list[ResetHook] | None = None, with_hooks: bool = True) -> None:
        self.order, self.app = order, app
        self.timings = SessionTimings("fake")
        if with_hooks:
            self.reset_hooks = hooks or []

    def reset(self) -> dict[str, Any]:
        self.order.append("control reset")
        return {"epoch": 3, "bump_seq": 9}

    def has(self, component: str) -> bool:
        return False


@pytest.fixture
def order(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    steps: list[str] = []
    monkeypatch.setattr(jenkins, "reset", lambda y: steps.append("jenkins reset"))
    return steps


def fake_app(order: list[str]) -> App:
    def handler(request: httpx.Request) -> httpx.Response:
        order.append(f"app {request.method} {request.url.path}")
        return httpx.Response(200, json={"reset": True})

    app = App("http://127.0.0.1:1", reset_path="/admin/reset", reset_quiet=0.01)
    app.http = httpx.Client(base_url=app.url, transport=httpx.MockTransport(handler))
    return app


# -- the order, and what the hook gets ---------------------------------------------------------
def test_hook_runs_last_with_the_yard_on_every_reset(order: list[str]) -> None:
    seen: list[Any] = []

    def hook(yard: Any) -> None:
        order.append(f"hook epoch={yard.epoch}")
        seen.append(yard)

    session = Session(order, app=fake_app(order), hooks=[ResetHook(hook, label="hook")])
    y = Yard(session, "t::one")  # type: ignore[arg-type]
    assert y.reset() == 3
    assert order == ["jenkins reset", "control reset", "app POST /admin/reset",
                     "app POST /admin/reset", "hook epoch=3"]  # the new epoch is already set
    assert seen == [y]
    y.reset()  # `yard.reset()` mid-test runs it again
    assert order.count("hook epoch=3") == 2
    entry = session.timings.resets[-1]
    assert entry["reset_hook"] >= 0 and "app_reset" in entry  # next to the app's reset
    assert "reset hook" in session.timings.tree()


def test_without_a_hook_nothing_changes(order: list[str]) -> None:
    for with_hooks in (True, False):  # an empty list, and a session object without the list
        order.clear()
        session = Session(order, app=fake_app(order), with_hooks=with_hooks)
        before = threading.active_count()
        assert Yard(session, "t").reset() == 3  # type: ignore[arg-type]
        assert order == ["jenkins reset", "control reset", "app POST /admin/reset",
                         "app POST /admin/reset"]
        assert "reset_hook" not in session.timings.resets[-1]
        assert threading.active_count() == before
    assert YardSession(Endpoints(control="http://127.0.0.1:1", components={})).reset_hooks == []


def test_hooks_run_in_the_order_added_and_spans_of_the_hook_nest(order: list[str]) -> None:
    from mockyard.core import timing

    def first(yard: Any) -> None:
        with timing.span("truncate tables"):
            order.append("first")

    session = Session(order, hooks=[ResetHook(first, label="first"),
                                    ResetHook(lambda yard: order.append("second"))])
    Yard(session, "t").reset()  # type: ignore[arg-type]
    assert order[-2:] == ["first", "second"]
    tree = session.timings.tree()
    assert tree.index("reset hook") < tree.index("truncate tables")


# -- failure and timeout -----------------------------------------------------------------------
def test_an_exception_fails_the_reset_naming_file_function_and_line(
        order: list[str], tmp_path: Path) -> None:
    path = write(tmp_path / "reset_app.py", """\
        def truncate(yard):
            raise RuntimeError("psql: connection refused")

        def reset_app(yard):
            truncate(yard)
        """)
    session = Session(order, hooks=[ResetHook.from_file(path, "reset_app")])
    with pytest.raises(ResetFailed) as ei:
        Yard(session, "t").reset()  # type: ignore[arg-type]
    text = str(ei.value)
    assert text.startswith(f"reset hook {path}:reset_app failed: RuntimeError: psql: connection")
    assert "Traceback" in text and f'File "{path}", line 5, in reset_app' in text
    assert f'File "{path}", line 2, in truncate' in text
    assert "reset_hook.py" not in text  # Mockyard's own frames are left out
    assert isinstance(ei.value.__cause__, RuntimeError)
    assert session.timings.recorder.find("reset hook")[0].error  # the span shows the failure


def test_a_hung_hook_fails_the_reset_after_its_timeout(order: list[str]) -> None:
    release = threading.Event()

    def stuck(yard: Any) -> None:
        release.wait(30)

    hook = ResetHook(stuck, label="tests/reset_app.py:stuck", timeout=0.2)
    y = Yard(Session(order, hooks=[hook]), "t")  # type: ignore[arg-type]
    try:
        with pytest.raises(ResetFailed) as ei:
            y.reset()
        text = str(ei.value)
        assert "reset hook tests/reset_app.py:stuck did not finish in 0.2s" in text
        assert "reset_hook.timeout" in text and "release.wait(30)" in text  # where it hangs
        with pytest.raises(ResetFailed, match="still running from an earlier reset"):
            y.reset()  # never two at once
    finally:
        release.set()
    hook._running.join(5)  # type: ignore[union-attr]
    y.reset()  # finished: the next reset runs it again


@pytest.mark.parametrize(("source", "function", "expected"), [
    ("def other(yard): pass\n", "reset_app",
     "reset_app.py has no function 'reset_app' (it defines: other)"),
    ("async def reset_app(yard): pass\n", "reset_app", "is `async def`"),
    ("import nonexistent_module_for_this_test\n", "reset_app",
     "importing reset_app.py failed"),
])
def test_a_file_that_cannot_be_used_fails_the_first_reset(
        order: list[str], tmp_path: Path, source: str, function: str, expected: str) -> None:
    path = write(tmp_path / "reset_app.py", source)
    y = Yard(Session(order, hooks=[ResetHook.from_file(path, function)]), "t")  # type: ignore[arg-type]
    with pytest.raises(ResetFailed) as ei:
        y.reset()
    assert f"reset hook {path}:{function}" in str(ei.value) and expected in str(ei.value)


# -- the topology setting ----------------------------------------------------------------------
def test_topology_names_the_hook_relative_to_its_file_and_the_session_runs_it(
        order: list[str], tmp_path: Path) -> None:
    hook = write(tmp_path / "tests" / "reset_app.py", """\
        CALLS = []

        def reset_app(yard):
            CALLS.append(yard.test_id)
            yard.marker = len(CALLS)
        """)
    topo = load_topology(write(tmp_path / "mockyard.yaml",
                               TOPOLOGY + "reset_hook: tests/reset_app.py:reset_app\n"))
    assert topo.reset_hook is not None and topo.reset_hook.path == hook.resolve()
    assert (topo.reset_hook.function, topo.reset_hook.timeout) == ("reset_app", 60.0)
    info = reset_hook_info(topo)
    assert info == {"path": str(hook.resolve()), "function": "reset_app", "timeout": 60.0}

    # no pytest involved: a YardSession built from the backend's endpoints has the hook
    session = YardSession(Endpoints(control="http://127.0.0.1:1", components={},
                                    info={"reset_hook": info}))
    try:
        assert [h.label for h in session.reset_hooks] == [f"{hook.resolve()}:reset_app"]
        y = Yard(Session(order, hooks=session.reset_hooks), "t::topology")  # type: ignore[arg-type]
        y.reset()
        y.reset()
        assert y.marker == 2  # type: ignore[attr-defined]  # imported once, called per reset
    finally:
        session.close()
    assert reset_hook_info(load_topology(write(tmp_path / "plain.yaml", TOPOLOGY))) is None


def test_topology_mapping_form_and_default_function(tmp_path: Path) -> None:
    write(tmp_path / "hook.py", "def reset(yard): pass\ndef other(yard): pass\n")
    short = load_topology(write(tmp_path / "a.yaml", TOPOLOGY + "reset_hook: hook.py\n"))
    assert short.reset_hook is not None and short.reset_hook.function == "reset"
    full = load_topology(write(tmp_path / "b.yaml", TOPOLOGY
                               + "reset_hook: {path: hook.py, function: other, timeout: 240}\n"))
    assert full.reset_hook is not None
    assert (full.reset_hook.function, full.reset_hook.timeout) == ("other", 240.0)


@pytest.mark.parametrize(("setting", "source", "expected"), [
    ("absent.py:reset_app", None, "reset_hook.path: file not found:"),
    ("hook.py:reset_app", "def reset(yard): pass\n",
     "reset_hook.function: {file} defines no function 'reset_app'"),
    ("hook.py", "def reset_app(yard): pass\n", "defines no function 'reset'"),
    ("hook.py:reset_app", "def reset_app(yard) pass\n", "is not valid Python"),
    ("hook.sh:reset_app", "true\n", "is not a Python file (.py)"),
    ("hook.py:reset-app", "pass\n", "'reset-app' is not a Python function name"),
    ("{path: hook.py, timeout: 0}", "def reset(yard): pass\n", "reset_hook.timeout"),
    ("{path: hook.py, retries: 2}", "def reset(yard): pass\n", "reset_hook.retries"),
])
def test_a_bad_setting_is_rejected_when_the_topology_loads(
        tmp_path: Path, setting: str, source: str | None, expected: str) -> None:
    file = tmp_path / setting.split(":")[1 if setting.startswith("{") else 0].split(",")[0].strip()
    if source is not None:
        write(file, source)
    with pytest.raises(TopologyError) as ei:
        load_topology(write(tmp_path / "mockyard.yaml", TOPOLOGY + f"reset_hook: {setting}\n"))
    assert expected.format(file=file.resolve()) in "\n".join(ei.value.problems)


@pytest.mark.parametrize("source", [
    "from helpers import *\n",                             # cannot be told without running it
    "try:\n    from fast import reset_app\nexcept ImportError:\n    reset_app = print\n",
    "import os\nif os.name:\n    def reset_app(yard): pass\n",
])
def test_a_function_bound_another_way_is_accepted(tmp_path: Path, source: str) -> None:
    write(tmp_path / "hook.py", source)
    topo = load_topology(write(tmp_path / "mockyard.yaml",
                               TOPOLOGY + "reset_hook: hook.py:reset_app\n"))
    assert topo.reset_hook is not None


def test_topology_check_summary_names_the_hook(tmp_path: Path) -> None:
    from mockyard.cluster.topology_check import check_topology, summary_lines

    write(tmp_path / "hook.py", "def reset(yard): pass\n")
    report = check_topology(write(tmp_path / "mockyard.yaml", TOPOLOGY + "reset_hook: hook.py\n"))
    assert report.ok, [p.line for p in report.problems]
    assert any(line.strip().startswith(f"reset hook {tmp_path.resolve() / 'hook.py'}:reset")
               for line in summary_lines(report.summary))


# -- pytest: `pytest_mockyard_reset` in a conftest.py ------------------------------------------
pytest_mark_e2e = pytest.mark.timeout(120)

CONFTEST = """\
import pathlib

LOG = pathlib.Path(__file__).parent / "hook.log"

def pytest_mockyard_reset(yard):
    with LOG.open("a") as fh:
        fh.write(f"{yard.test_id} epoch={yard.epoch} repos={len(yard.ghes.repos())}\\n")
    if "broken" in yard.test_id:
        raise RuntimeError("cannot truncate table orders")
"""

TESTS = """\
def test_first(yard):
    yard.github.create_repo("acme/one", {"README.md": "x"})
    yard.reset()

def test_broken(yard):
    raise AssertionError("the body must not run")
"""


@pytest_mark_e2e
def test_conftest_hook_runs_before_each_test_and_mid_test_and_its_failure_is_shown(
        pytester: pytest.Pytester) -> None:
    shutil.copytree(Path(__file__).parent / "project" / "config", pytester.path / "config")
    pytester.makeini("[pytest]\nmockyard_config = config\n")  # a GHES emulator to look at
    pytester.makeconftest(CONFTEST)
    pytester.makepyfile(test_app=TESTS)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-rA", timeout=110)
    result.assert_outcomes(passed=1, errors=1)
    log = (pytester.path / "hook.log").read_text().splitlines()
    assert [line.split(" epoch=")[0] for line in log] == [
        "test_app.py::test_first", "test_app.py::test_first", "test_app.py::test_broken"]
    # the emulators are at baseline when it runs: the repository test_first created is gone
    assert len({line.split(" repos=")[1] for line in log}) == 1
    out = result.stdout.str()
    assert "reset hook pytest_mockyard_reset (" in out and "conftest.py) failed: " in out
    assert "RuntimeError: cannot truncate table orders" in out
    assert "conftest.py\", line 9, in pytest_mockyard_reset" in out
    assert "the body must not run" not in out


@pytest_mark_e2e
def test_no_conftest_hook_adds_none(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(test_app="def test_none(yard):\n"
                                 "    assert yard.session.reset_hooks == []\n")
    pytester.runpytest_subprocess("-p", "no:cacheprovider", timeout=110).assert_outcomes(passed=1)
