"""The ``yard`` fixture end to end: real sample test files run by pytester against the local
backend (``mockyard serve all`` in a subprocess) and against an attached stack."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

PROJECT = Path(__file__).parent / "project"

pytestmark = pytest.mark.timeout(120)


def make_project(pytester: pytest.Pytester, *samples: str) -> Path:
    root = pytester.path
    shutil.copytree(PROJECT / "config", root / "config")
    shutil.copytree(PROJECT / "mocks", root / "mocks")
    for sample in samples:
        shutil.copy(PROJECT / f"sample_{sample}.py", root / f"test_{sample}.py")
    (root / "pytest.ini").write_text("[pytest]\nmockyard_config = config\n")
    return root


def run(pytester: pytest.Pytester, *args: str) -> pytest.RunResult:
    # A subprocess: the inner session's plugin state and stdout stay separate from ours.
    return pytester.runpytest_subprocess("-p", "no:cacheprovider", "-rA", *args, timeout=110)


def test_worked_example_from_docs(pytester: pytest.Pytester) -> None:
    root = make_project(pytester, "worked_example")
    result = run(pytester)
    result.assert_outcomes(passed=1)
    assert not (root / ".mockyard" / "pytest").exists()  # workspace removed (no --keep)


def test_isolation_verification_and_artifacts(pytester: pytest.Pytester) -> None:
    root = make_project(pytester, "lifecycle")
    result = run(pytester, "--mockyard-keep")
    result.assert_outcomes(passed=2, failed=3)
    out = result.stdout.str()

    unmatched = _section(out, "test_unmatched_call_fails_a_passing_test")
    assert "mock verification failed" in unmatched and "unmatched call receiver-" in unmatched
    unmet = _section(out, "test_unmet_expectation_fails_a_passing_test")
    assert "expected 1 call(s), got 0" in unmet

    real = _section(out, "test_real_failure_writes_artifacts")
    assert "deliberate failure" in real
    assert "mock verification failed" not in real  # verification never masks a real failure

    dest = root / "artifacts" / "mockyard" / (
        "test_lifecycle.py__test_real_failure_writes_artifacts")
    assert f"failure artifacts: {dest}" in out
    assert (dest / "state" / "ghes" / "repos" / "acme" / "broken.yaml").is_file()
    assert (dest / "state" / "ghes" / "repos" / "acme" / "seeded.yaml").is_file()
    assert not (dest / "state" / "history").exists()
    events = [json.loads(line) for line in (dest / "events.jsonl").read_text().splitlines()]
    assert events[0]["kind"] == "control.epoch.bumped"
    assert {e["epoch"] for e in events} == {events[0]["epoch"]}
    assert all(e.get("test") == "test_lifecycle.py::test_real_failure_writes_artifacts"
               for e in events)
    notes = json.loads((dest / "mockyard.json").read_text())
    assert notes["mocks_verify"]["ok"] is False  # recorded for diagnosis, not raised

    passing = root / "artifacts" / "mockyard" / "test_lifecycle.py__test_first_creates_a_repo"
    assert not passing.exists()
    # --mockyard-keep: the workspace survives, laid out like the cluster share
    assert (root / ".mockyard" / "pytest" / "share" / "state" / ".watermark").is_file()
    assert (root / ".mockyard" / "pytest" / "share" / "config" / "ghes.yaml").is_file()


def _section(out: str, test: str) -> str:
    marker = f"_ {test} _"
    start = out.index(marker)
    end = out.find("\n____", start + len(marker))
    nxt = out.find("short test summary", start)
    stops = [i for i in (end, nxt) if i != -1]
    return out[start: min(stops) if stops else len(out)]


@pytest.fixture
def serve_all(tmp_path: Path) -> Iterator[dict[str, str]]:
    share = tmp_path / "share"
    shutil.copytree(PROJECT / "config", share / "config")
    endpoints = tmp_path / "endpoints.json"
    proc = subprocess.Popen(
        [sys.executable, "-m", "mockyard.serve", "all", "--config", str(share / "config"),
         "--state", str(share / "state"), "--mocks", str(PROJECT / "mocks"),
         "--data", str(tmp_path / "data"), "--port-base", "0", "--endpoints-file",
         str(endpoints)],
        stdout=subprocess.DEVNULL, stderr=open(tmp_path / "serve.log", "wb"),
    )
    try:
        deadline = time.monotonic() + 60
        while not endpoints.exists():
            assert proc.poll() is None, (tmp_path / "serve.log").read_text()
            assert time.monotonic() < deadline
            time.sleep(0.02)
        yield json.loads(endpoints.read_text())
    finally:
        proc.terminate()
        proc.wait(15)


def test_attach_mode(pytester: pytest.Pytester, serve_all: dict[str, str]) -> None:
    root = make_project(pytester, "worked_example")
    result = run(pytester, "--mockyard-attach", serve_all["control"])
    result.assert_outcomes(passed=1)
    assert not (root / ".mockyard").exists()  # nothing started locally
    info = httpx.get(serve_all["control"] + "/__admin/info").json()
    assert info["epoch"] >= 2 and info["test"] is None  # reset by the test, cleared after


def test_plugin_inert_without_yard(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(test_plain="def test_plain():\n    assert True\n")
    pytester.makeini("[pytest]\nmockyard_config = does-not-exist\n")
    result = run(pytester, "--mockyard-backend", "local")
    result.assert_outcomes(passed=1)
    assert not (pytester.path / ".mockyard").exists()
    assert "mockyard" not in result.stdout.str().split("passed")[-1]


def test_plugin_options_listed(pytester: pytest.Pytester) -> None:
    result = pytester.runpytest_subprocess("--help")
    out = result.stdout.str()
    for option in ("--mockyard-backend", "--mockyard-attach", "--mockyard-keep",
                   "--mockyard-config", "--mockyard-mocks"):
        assert option in out


def test_relative_paths_from_the_command_line_follow_the_invocation_dir(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """prgate: `--mockyard-topology ../mockyard.yaml` resolved against the rootdir."""
    from types import SimpleNamespace

    from mockyard.testing.plugin import _path

    root, here = tmp_path / "root", tmp_path / "root" / "tests"
    opts = {"--mockyard-topology": "../mockyard.yaml", "--mockyard-config": None}
    config = SimpleNamespace(
        getoption=lambda name: opts.get(name), rootpath=root,
        getini=lambda name: "config" if name == "mockyard_config" else None,
        invocation_params=SimpleNamespace(dir=here))
    monkeypatch.delenv("MOCKYARD_TOPOLOGY", raising=False)
    monkeypatch.delenv("MOCKYARD_CONFIG", raising=False)
    assert _path(config, "topology") == here / "../mockyard.yaml"  # type: ignore[arg-type]
    assert _path(config, "config") == root / "config"  # type: ignore[arg-type]  # ini: rootdir
    opts["--mockyard-topology"] = None
    monkeypatch.setenv("MOCKYARD_TOPOLOGY", "t.yaml")
    assert _path(config, "topology") == here / "t.yaml"  # type: ignore[arg-type]


def test_cluster_backend_needs_a_topology(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(test_c="def test_c(yard):\n    pass\n")
    result = run(pytester, "--mockyard-backend", "cluster")
    result.assert_outcomes(errors=1)
    assert "--mockyard-backend cluster needs --mockyard-topology FILE" in result.stdout.str()


def test_cluster_backend_without_emulators_is_a_clear_error(pytester: pytest.Pytester) -> None:
    (pytester.path / "topo.yaml").write_text(
        "schema: 1\nname: m2-noemu\nclusters:\n  hub: {roles: [hub]}\n")
    pytester.makepyfile(test_c="def test_c(yard):\n    pass\n")
    result = run(pytester, "--mockyard-backend", "cluster", "--mockyard-topology", "topo.yaml")
    result.assert_outcomes(errors=1)
    assert "runs no emulators" in result.stdout.str()
