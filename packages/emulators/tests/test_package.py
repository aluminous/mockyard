"""The package stands alone: no import of ``mockyard``, and one emulator served by itself."""

from __future__ import annotations

import ast
import re
import signal
import socket
import subprocess
import sys
import tomllib
from pathlib import Path

import httpx
import pytest

import mockyard_emulators
from mockyard_emulators.__main__ import main

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("folder", ["src", "parity", "tests"])
def test_nothing_imports_mockyard(folder: str) -> None:
    found = []
    for path in sorted((ROOT / folder).rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            names = ([a.name for a in node.names] if isinstance(node, ast.Import) else
                     [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
            found += [f"{path.relative_to(ROOT)}:{node.lineno}" for name in names
                      if name.split(".")[0] == "mockyard"]
    assert found == []


def test_serves_until_sigterm_then_stops_the_component(tmp_path: Path) -> None:
    """``--config`` is optional for Spinnaker; the journal file is complete afterwards."""
    proc = subprocess.Popen(
        [sys.executable, "-m", "mockyard_emulators", "spinnaker", "serve", "--port", "0",
         "--data", str(tmp_path / "data"), "--journal", str(tmp_path / "journal.jsonl")],
        cwd=tmp_path, stderr=subprocess.PIPE, text=True)
    try:
        assert proc.stderr is not None
        line = proc.stderr.readline()
        found = re.search(r"emulator on (http://127\.0\.0\.1:\d+): Gate /", line)
        assert found, line
        assert httpx.get(f"{found[1]}/applications").json() == []
        health = httpx.get(f"{found[1]}/__admin/healthz").json()
        assert health["ok"] and health["spinnaker"]["healthy"]
        httpx.post(f"{found[1]}/__admin/epoch").raise_for_status()
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(15) == 0 and "Traceback" not in proc.stderr.read()
    finally:
        proc.kill()
        proc.wait()
    assert "control.epoch.bumped" in (tmp_path / "journal.jsonl").read_text()


def test_the_parity_suite_ends_when_an_emulator_does_not_start(tmp_path: Path) -> None:
    done = subprocess.run([sys.executable, "-m", "parity", "run", "--src", str(tmp_path)],
                          cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert done.returncode != 0 and "did not start" in done.stderr


def test_a_failed_start_is_one_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    data = ["--data", str(tmp_path / "data")]
    with socket.create_server(("127.0.0.1", 0)) as taken:
        port = str(taken.getsockname()[1])
        assert main(["ghes", "serve", "--config", str(tmp_path), "--port", port, *data]) == 2
    err = capsys.readouterr().err
    assert f"error: cannot listen on 127.0.0.1:{port}" in err and "Traceback" not in err


def test_version_matches_mockyard() -> None:
    """Shipped inside the Mockyard wheel, so both carry one version."""
    def version(path: Path) -> str:
        return str(tomllib.loads(path.read_text())["project"]["version"])

    assert version(ROOT / "pyproject.toml") == version(ROOT.parents[1] / "pyproject.toml")
    assert mockyard_emulators.__doc__
