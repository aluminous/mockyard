"""What the backends may delete, cleanup after a failed start, and boolean settings. Every
folder here is under pytest's ``tmp_path``; no stack is started."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mockyard.core.errors import MockyardError
from mockyard.testing.backend import BackendError, ClusterBackend, LocalBackend
from mockyard.testing.plugin import _flag


# -- the local backend's workspace -------------------------------------------------------------
def _project(root: Path) -> Path:
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\n")
    (root / "data").mkdir()  # a project's own folder with a name the backend also uses
    (root / "data" / "keep.csv").write_text("1,2\n")
    return root


def test_an_existing_folder_it_did_not_make_is_refused_and_left_alone(tmp_path: Path) -> None:
    project = _project(tmp_path / "project")
    backend = LocalBackend(project)
    with pytest.raises(BackendError, match="existing folder Mockyard did not create"):
        backend.start()
    backend.stop()  # the plugin calls it after a failed start: nothing may go
    assert (project / "pyproject.toml").is_file() and (project / "data" / "keep.csv").is_file()
    assert not (project / LocalBackend.MARKER).exists()


def test_stop_removes_only_what_it_wrote(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    backend = LocalBackend(ws)
    backend._claim()
    backend._prepare()
    (ws / "serve.log").write_text("log")
    (ws / "endpoints.json").write_text("{}")
    backend.stop()
    assert not ws.exists()  # empty afterwards: removed
    backend = LocalBackend(ws)
    backend._claim()
    backend._prepare()
    (ws / "notes.txt").write_text("someone else's")
    backend.stop()
    assert sorted(p.name for p in ws.iterdir()) == ["notes.txt"]


def test_a_kept_workspace_is_reused(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    kept = LocalBackend(ws, keep=True)
    kept._claim()
    kept._prepare()
    (ws / "share" / "state").mkdir(parents=True, exist_ok=True)
    kept.stop()
    assert (ws / LocalBackend.MARKER).is_file() and (ws / "share").is_dir()
    again = LocalBackend(ws)
    again._claim()  # marked: no refusal
    again._prepare()
    again.stop()
    assert not ws.exists()


def test_old_layout_is_reused_at_the_default_path_and_refused_elsewhere(tmp_path: Path) -> None:
    def old_layout(ws: Path) -> Path:  # kept by a Mockyard from before the marker
        (ws / "share" / "state").mkdir(parents=True)
        (ws / "data").mkdir()
        (ws / "serve.log").write_text("log")
        return ws

    default = old_layout(tmp_path / ".mockyard" / "pytest")
    backend = LocalBackend(default, default=True)
    backend._claim()
    backend._prepare()
    backend.stop()
    assert not default.exists() and (tmp_path / ".mockyard").is_dir()
    other = old_layout(tmp_path / "elsewhere")
    with pytest.raises(BackendError, match="kept by an earlier run: remove"):
        LocalBackend(other)._claim()
    assert (other / "serve.log").is_file()


# -- cleanup after a failed start --------------------------------------------------------------
CONFTEST = """
import mockyard.testing.plugin as plugin
from mockyard.testing.backend import BackendError

class Backend:
    name = "fake"
    def start(self):
        raise BackendError("up failed half-way")
    def stop(self):
        open("stopped", "w").write("yes")
        if STOP_FAILS:
            raise RuntimeError("stop broke too")

plugin.make_backend = lambda config: Backend()
"""


@pytest.mark.parametrize("stop_fails", [False, True])
def test_a_failed_start_is_cleaned_up(pytester: pytest.Pytester, stop_fails: bool) -> None:
    pytester.makeconftest(f"STOP_FAILS = {stop_fails}\n" + CONFTEST)
    pytester.makepyfile(test_c="def test_c(yard):\n    pass\n")
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")
    result.assert_outcomes(errors=1)
    out = result.stdout.str()
    assert "mockyard: up failed half-way" in out
    assert (pytester.path / "stopped").is_file()
    assert ("cleaning up failed: RuntimeError: stop broke too" in out) is stop_fails


def _env() -> Any:
    downs: list[bool] = []

    def up() -> None:
        raise MockyardError("canary failed")

    return SimpleNamespace(
        name="e", emulators_enabled=True, topology=SimpleNamespace(source="t.yaml"),
        status=lambda probes: SimpleNamespace(exists=False), up=up,
        down=lambda purge: downs.append(purge), downs=downs)


@pytest.mark.parametrize("keep", [False, True])
def test_cluster_backend_stop_removes_what_a_failed_start_created(keep: bool) -> None:
    env = _env()
    backend = ClusterBackend(environment=env, keep=keep)
    with pytest.raises(BackendError, match="canary failed"):
        backend.start()
    backend.stop()
    assert env.downs == ([] if keep else [True])


def test_cluster_backend_finishes_an_incomplete_environment() -> None:
    ups: list[str] = []
    st = SimpleNamespace(exists=True, clusters=[], complete=False,
                         problems=lambda: ["the last `mockyard up` did not finish"])
    env = SimpleNamespace(name="e", emulators_enabled=True,
                          topology=SimpleNamespace(source="t.yaml"),
                          status=lambda probes: st, up=lambda: ups.append("up"),
                          unpushed_config=lambda: [],
                          dev_takeovers=lambda: (_ for _ in ()).throw(MockyardError("stop")))
    with pytest.raises(BackendError, match="did not finish.*run `mockyard up -f t.yaml` again"):
        ClusterBackend(environment=env, up=False).start()
    with pytest.raises(BackendError, match="stop"):
        ClusterBackend(environment=env).start()
    assert ups == ["up"]


def test_cluster_backend_refuses_config_that_was_not_pushed() -> None:
    st = SimpleNamespace(exists=True, clusters=[], complete=True)
    env = SimpleNamespace(name="e", emulators_enabled=True,
                          topology=SimpleNamespace(source="t.yaml"), status=lambda probes: st,
                          unpushed_config=lambda: ["ghes.yaml", "a", "b", "c", "d"])
    with pytest.raises(BackendError, match=r"ghes.yaml, a, b and 2 more changed since .*; run "
                       "`mockyard config push -f t.yaml`"):
        ClusterBackend(environment=env).start()


# -- boolean settings --------------------------------------------------------------------------
class Config:
    def __init__(self, flag: bool | None = None) -> None:
        self.flag = flag

    def getoption(self, _name: str) -> bool | None:
        return self.flag


@pytest.mark.parametrize("value, expected", [
    ("1", True), ("true", True), ("YES", True), ("On", True),
    ("", False), ("0", False), ("false", False), ("No", False), ("off", False),
])
def test_boolean_settings(monkeypatch: pytest.MonkeyPatch, value: str, expected: bool) -> None:
    for name in ("keep", "no_up", "offline", "timings"):
        monkeypatch.setenv(f"MOCKYARD_{name.upper()}", value)
        assert _flag(Config(), name) is expected  # type: ignore[arg-type]
        assert _flag(Config(True), name) is True  # type: ignore[arg-type]


def test_a_boolean_setting_that_is_not_one_is_a_usage_error(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOCKYARD_KEEP", "maybe")
    with pytest.raises(pytest.UsageError, match="MOCKYARD_KEEP='maybe' is not a boolean"):
        _flag(Config(), "keep")  # type: ignore[arg-type]
    monkeypatch.delenv("MOCKYARD_KEEP")
    assert _flag(Config(), "keep") is False  # type: ignore[arg-type]
