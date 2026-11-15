"""Timings of `up`/`wire`/`down` and their CLI output (docs/performance.md)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from fakes import EXAMPLES, FakeRunner

from mockyard.cli import main as cli_main
from mockyard.cluster.environment import Environment, UpResult
from mockyard.cluster.wiring import WiringReport
from mockyard.core import timing
from mockyard.core.errors import MockyardError


@pytest.fixture
def topo(tmp_path: Path) -> Path:
    dest = tmp_path / "three-cluster.yaml"
    shutil.copy(EXAMPLES / "three-cluster.yaml", dest)
    for d in ("setup", "mocks"):
        if (EXAMPLES / d).is_dir():
            shutil.copytree(EXAMPLES / d, tmp_path / d)
    return dest


def fake_up(self: Environment) -> UpResult:
    with timing.span("prefetch"):
        with timing.span("artifact", ref="kind", cache="hit"):
            pass
    self._parallel(lambda h: None, self.clusters.values(), "creating clusters",
                   span="kind create")
    with timing.span("wire"):
        pass
    return UpResult(True, 1.0, WiringReport())


def test_up_records_persists_and_nests_parallel_work(tmp_path: Path, topo: Path,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Environment, "_up", fake_up)
    env = Environment.load(topo, workspace=tmp_path, runner=FakeRunner())
    result = env.up()
    run = result.timings
    assert run is not None and run is env.last_timings and run.command == "up"
    assert run.root.detail == {"env": env.name, "created": True}
    names = [s.name for s in run.recorder.children(run.root)]
    assert names == ["prefetch", "kind create", "wire"]
    [par] = run.recorder.find("kind create", cluster=None)[:1]
    assert par.parallel
    assert sorted(s.cluster for s in run.recorder.children(par)) == ["hub", "target-a",
                                                                       "target-b"]
    assert run.path is not None and run.path.parent == env.timings_dir
    latest = json.loads((env.timings_dir / "up-latest.json").read_text())
    assert latest["command"] == "up" and latest["env"] == env.name
    assert latest["spans"][0]["children"][1]["parallel"] is True


def test_failed_up_still_records(tmp_path: Path, topo: Path,
                                 monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(self: Environment) -> UpResult:
        with timing.span("kind create"):
            raise MockyardError("kind said no")

    monkeypatch.setattr(Environment, "_up", broken)
    env = Environment.load(topo, workspace=tmp_path, runner=FakeRunner())
    with pytest.raises(MockyardError):
        env.up()
    run = env.last_timings
    assert run is not None and run.root.error == "MockyardError: kind said no"
    [s] = run.recorder.find("kind create")
    assert s.error and run.path is not None


def test_cli_up_prints_a_compact_summary_and_full_tree_on_request(
        tmp_path: Path, topo: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(Environment, "_up", fake_up)
    args = ["up", "-f", str(topo), "--workspace", str(tmp_path)]
    assert cli_main(args) == 0
    out = capsys.readouterr().out
    assert "timings: up" in out and "kind create" in out and "parallel x3" in out
    assert "(full tree: --timings, or " in out
    assert "artifact" not in out  # the summary stays at the top level

    assert cli_main([*args, "--timings"]) == 0
    out = capsys.readouterr().out
    assert "    artifact" in out and "kind create [target-b]" in out

    assert cli_main([*args, "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["created"] is True and doc["timings"]["command"] == "up"
    assert doc["timings"]["spans"][0]["name"] == "up"
    assert Path(doc["timings_file"]).is_file()


def test_cli_status_timings_shows_the_last_up(tmp_path: Path, topo: Path,
                                              monkeypatch: pytest.MonkeyPatch,
                                              capsys: pytest.CaptureFixture[str]) -> None:
    base = ["-f", str(topo), "--workspace", str(tmp_path)]
    assert cli_main(["status", "--timings", *base]) == 1
    assert "no recorded `up`" in capsys.readouterr().err
    monkeypatch.setattr(Environment, "_up", fake_up)
    assert cli_main(["up", *base]) == 0
    capsys.readouterr()
    assert cli_main(["status", "--timings", *base]) == 0
    out = capsys.readouterr().out
    assert out.startswith("last `mockyard up` of ") and "  prefetch" in out
    assert "kind create [hub]" in out
    assert cli_main(["status", "--timings", "--json", *base]) == 0
    assert json.loads(capsys.readouterr().out)["command"] == "up"


def test_cli_failed_up_shows_where_the_time_went(tmp_path: Path, topo: Path,
                                                 monkeypatch: pytest.MonkeyPatch,
                                                 capsys: pytest.CaptureFixture[str]) -> None:
    def broken(self: Environment) -> UpResult:
        with timing.span("kind create"):
            raise MockyardError("kind said no")

    monkeypatch.setattr(Environment, "_up", broken)
    assert cli_main(["up", "-f", str(topo), "--workspace", str(tmp_path)]) == 1
    err = capsys.readouterr().err
    assert "timings: up" in err and "timings of the failed run:" in err
    assert "error: kind said no" in err


def test_down_with_purge_writes_no_timings(tmp_path: Path, topo: Path,
                                           fake_runner: FakeRunner) -> None:
    fake_runner.on("ps", stdout="[]")
    env = Environment.load(topo, workspace=tmp_path, runner=fake_runner)
    result = env.down(purge=True)
    assert result.timings is not None and result.timings.path is None
    assert not env.layout.root.exists()
    result = env.down()
    assert result.timings is not None and result.timings.path is not None
    assert [s.name for s in result.timings.recorder.children(result.timings.root)][:1] == [
        "list nodes"]


def test_kind_ready_after() -> None:
    from mockyard.cluster.kind import ready_after

    assert ready_after(" ✓ Installing StorageClass 💾\n • Ready after 9s 💚\n") == 9.0
    assert ready_after(" • Ready after 1m3s 💚") == 63.0
    assert ready_after(" • Ready after 750ms 💚") == 0.75
    assert ready_after("nothing") is None
