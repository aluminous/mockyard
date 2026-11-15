"""Runs each case's own truth tests (`evals/<suite>/<case>/**/test_truth.py`), one pytest
process per file so a case's fixtures, services and imports stay its own.

Not collected: anything under a case's `reference/` or `wrong/` (they stand for agent
output), `node_modules`, and fixture applications' tests (`evals/fixtures/` is not a case).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from harness.cases import EVALS_DIR, discover

SKIP_PARTS = {"reference", "wrong", "node_modules", ".venv", "__pycache__", "hidden"}


def truth_files(evals_dir: Path = EVALS_DIR) -> list[Path]:
    found = []
    for case in discover(evals_dir):
        for f in sorted(case.path.rglob("test_truth.py")):
            if not set(f.relative_to(case.path).parts[:-1]) & SKIP_PARTS:
                found.append(f)
    return found


def test_truth_files_skip_solutions_and_fixture_apps(tmp_path):
    from fakes import make_case

    case = make_case(tmp_path)
    for rel in ("test_truth.py", "tests/test_truth.py", "reference/test_truth.py",
                "wrong/x/test_truth.py", "node_modules/a/test_truth.py"):  # fmt: skip
        (case / rel).parent.mkdir(parents=True, exist_ok=True)
        (case / rel).write_text("def test_ok():\n    pass\n")
    (tmp_path / "fixtures" / "app").mkdir(parents=True)
    (tmp_path / "fixtures" / "app" / "test_truth.py").write_text("")
    assert [f.relative_to(case) for f in truth_files(tmp_path)] == [
        Path("test_truth.py"),
        Path("tests/test_truth.py"),
    ]


def run_truth(path: Path) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(EVALS_DIR), str(path.parent)])}
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(path)],
        cwd=path.parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
    )


def test_a_failing_truth_file_fails(tmp_path):
    good, bad = tmp_path / "good" / "test_truth.py", tmp_path / "bad" / "test_truth.py"
    for f, body in ((good, "from harness.cases import discover\n\ndef test_ok():\n    pass\n"),
                    (bad, "def test_no():\n    assert 1 == 2\n")):  # fmt: skip
        f.parent.mkdir()
        f.write_text(body)
    assert run_truth(good).returncode == 0  # harness importable
    assert run_truth(bad).returncode == 1


@pytest.mark.parametrize("path", truth_files(), ids=lambda p: str(p.parent.relative_to(EVALS_DIR)))
def test_case_truth(path):
    proc = run_truth(path)
    assert proc.returncode == 0, (proc.stdout + proc.stderr)[-4000:]
