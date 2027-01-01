"""A reset while a git push is in flight: it waits (bounded), kills what is left, and the push
reports nothing into the new epoch."""

from __future__ import annotations

import shutil
import subprocess
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from mockyard_emulators.core.app import ControlRuntime
from mockyard_emulators.ghes import GhesEmulator
from mockyard_emulators.ghes.cli import BackgroundGhes, build_local_app
from mockyard_emulators.ghes.client import GhesAdmin

from .conftest import ADMIN_TOKEN, CONFIG, Server, git


@pytest.fixture
def own(tmp_path: Path) -> Iterator[Server]:
    """A private emulator (the test changes its hooks and drain timeout)."""
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    data = tmp_path / "data"
    runtime = ControlRuntime.create()
    emulator = GhesEmulator(data_dir=data, sink=runtime.sink("ghes"), config_dir=CONFIG)
    srv = BackgroundGhes(build_local_app(runtime, emulator))
    with srv:
        yield Server(srv.url, srv.port, runtime, emulator, data)


def blocking_hook(own: Server, tmp_path: Path) -> tuple[Path, Path]:
    """A pre-receive hook (next to the emulator's post-receive) that signals ``started`` and
    then waits for ``gate``."""
    started, gate = tmp_path / "started", tmp_path / "gate"
    hook = own.data_dir / "hooks" / "pre-receive"
    hook.write_text(f"#!/bin/sh\ncat > /dev/null\ntouch {started}\n"
                    f"while [ ! -f {gate} ]; do sleep 0.05; done\nexit 0\n")
    hook.chmod(0o755)
    return started, gate


def start_push(own: Server, tmp_path: Path) -> tuple[threading.Thread, dict, str]:
    work = tmp_path / "w"
    git("clone", "-q", own.remote(), str(work))
    (work / "inflight.txt").write_text("x\n")
    git("add", "inflight.txt", cwd=work)
    git("commit", "-q", "-m", "in flight", cwd=work)
    sha = git("rev-parse", "HEAD", cwd=work).stdout.strip()
    result: dict = {}

    def push() -> None:
        result["proc"] = subprocess.run(
            ["git", "-c", "credential.helper=", "push", "-q", "origin", "HEAD:main"],
            cwd=work, capture_output=True, text=True, timeout=60)

    thread = threading.Thread(target=push, daemon=True)
    thread.start()
    return thread, result, sha


def wait_for(cond, timeout: float = 20.0) -> None:  # noqa: ANN001
    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.02)


def reset_in_thread(own: Server) -> tuple[threading.Thread, dict]:
    out: dict = {}

    def run() -> None:
        with GhesAdmin(own.url, token=ADMIN_TOKEN) as admin:
            started = time.monotonic()
            admin.reset()
            out["seconds"] = time.monotonic() - started

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, out


def assert_clean_new_epoch(own: Server, after: int) -> None:
    pushes = own.events("ghes.push", after=after)
    assert pushes == [], [e.data for e in pushes]
    assert not [e for e in own.events("ghes.git.request", after=after)
                if e.data["service"] == "receive-pack" and e.data["status"] == 200]
    seeded = own.emulator.service.seeded_shas["acme/app"]
    state = own.entity("ghes/repos/acme/app")
    assert state is not None and state["refs"] == seeded
    remote = git("ls-remote", own.remote()).stdout
    assert f"{seeded['refs/heads/main']}\trefs/heads/main" in remote


def normal_push(own: Server, tmp_path: Path) -> None:
    after = own.last_seq()
    work = tmp_path / "after"
    git("clone", "-q", own.remote(), str(work))
    (work / "after.txt").write_text("after\n")
    git("add", "after.txt", cwd=work)
    git("commit", "-q", "-m", "after", cwd=work)
    git("push", "-q", "origin", "HEAD:main", cwd=work)
    pushes = own.events("ghes.push", after=after)
    assert len(pushes) == 1 and pushes[0].data["updates"][0]["ref"] == "refs/heads/main"


def test_push_finishing_during_reset_reports_nothing(own: Server, tmp_path: Path) -> None:
    started, gate = blocking_hook(own, tmp_path)
    push, result, _ = start_push(own, tmp_path)
    wait_for(started.exists)
    own.runtime.journal.bump_epoch()
    after = own.last_seq()
    generation = own.emulator.service.generation
    reset, out = reset_in_thread(own)
    wait_for(lambda: own.emulator.service.generation > generation)  # the reset is draining
    time.sleep(0.2)
    assert reset.is_alive()  # it waits for the push
    gate.write_text("")
    push.join(30)
    reset.join(30)
    assert "seconds" in out, "reset failed"
    assert result["proc"].returncode == 0, result["proc"].stderr  # the push itself completed
    assert_clean_new_epoch(own, after)
    (own.data_dir / "hooks" / "pre-receive").unlink()
    normal_push(own, tmp_path)


def test_hanging_push_is_killed_by_reset(own: Server, tmp_path: Path) -> None:
    started, gate = blocking_hook(own, tmp_path)
    own.emulator.service.reset_drain_timeout = 0.5
    push, result, _ = start_push(own, tmp_path)
    try:
        wait_for(started.exists)
        own.runtime.journal.bump_epoch()
        after = own.last_seq()
        reset, out = reset_in_thread(own)
        reset.join(30)
        assert "seconds" in out, "reset failed"
        assert out["seconds"] < 10
        push.join(30)
        assert result["proc"].returncode != 0  # cut off
        assert not own.emulator.service.backends
        assert_clean_new_epoch(own, after)
        (own.data_dir / "hooks" / "pre-receive").unlink()
        normal_push(own, tmp_path)
    finally:
        gate.write_text("")  # let a surviving hook (if any) exit
