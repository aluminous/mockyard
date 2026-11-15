import json
import os
import subprocess
import time

import pytest
from harness.workspace import (
    UnsafeWorkspace,
    Workspace,
    assert_safe_workspace,
    create_workspace,
    kill_processes_in,
    processes_in,
    remove_workspace,
)


def test_created_workspace_is_safe_and_removable():
    ws = create_workspace("t-1")
    try:
        assert_safe_workspace(ws, fresh=True)
        assert ws.work.is_dir() and ws.tmp.is_dir()
        assert json.loads(ws.marker.read_text())["run_id"] == "t-1"
    finally:
        remove_workspace(ws)
    assert not ws.root.exists()


def test_refuses_a_directory_the_runner_did_not_create(tmp_path):
    fake = tmp_path / "mockyard-eval-xyz"
    (fake / "work").mkdir(parents=True)
    with pytest.raises(UnsafeWorkspace, match="not directly under the temp directory"):
        assert_safe_workspace(Workspace(root=fake, run_id="r"))


def test_refuses_the_repository_and_home():
    from harness.cases import REPO_ROOT

    with pytest.raises(UnsafeWorkspace):
        assert_safe_workspace(Workspace(root=REPO_ROOT, run_id="r"))
    from pathlib import Path

    with pytest.raises(UnsafeWorkspace):
        assert_safe_workspace(Workspace(root=Path.home(), run_id="r"))


def test_refuses_a_foreign_marker_and_a_used_workspace():
    ws = create_workspace("mine")
    try:
        with pytest.raises(UnsafeWorkspace, match="marker belongs"):
            assert_safe_workspace(Workspace(root=ws.root, run_id="someone-else"))
        (ws.work / "leftover.txt").write_text("x")
        assert_safe_workspace(ws)  # fine once the scaffold ran
        with pytest.raises(UnsafeWorkspace, match="not empty"):
            assert_safe_workspace(ws, fresh=True)
    finally:
        remove_workspace(ws)


def test_refuses_a_missing_marker():
    ws = create_workspace("m")
    try:
        ws.marker.unlink()
        with pytest.raises(UnsafeWorkspace, match="marker"):
            assert_safe_workspace(ws)
    finally:
        import shutil

        shutil.rmtree(ws.root)


def test_kills_processes_left_in_the_workspace():
    ws = create_workspace("procs")
    try:
        proc = subprocess.Popen(["sleep", "300"], cwd=ws.work, start_new_session=True)
        time.sleep(0.3)
        assert proc.pid in processes_in(ws.root)
        assert proc.pid in kill_processes_in(ws.root)
        proc.wait(timeout=5)
        assert proc.returncode is not None
        assert os.getpid() not in processes_in(ws.root)
    finally:
        remove_workspace(ws)
