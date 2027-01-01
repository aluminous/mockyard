"""Git subprocesses: a hanging child is killed on timeout and on cancellation."""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

import pytest

from mockyard_emulators.ghes import gitexec
from mockyard_emulators.ghes.gitexec import Git, GitBinary, GitError, run_git_plain


def hanging_git(tmp_path: Path) -> tuple[GitBinary, Path]:
    """A fake git that records its pid and then sleeps."""
    pid_file = tmp_path / "pid"
    script = tmp_path / "git"
    script.write_text(f"#!/bin/sh\necho $$ > {pid_file}\nexec sleep 30\n")
    script.chmod(0o755)
    return GitBinary(str(script), str(script), "git version 0-fake"), pid_file


def assert_gone(pid_file: Path) -> None:
    text = pid_file.read_text().strip() if pid_file.exists() else ""
    if not text:
        return  # killed before the script got to record its pid (a loaded machine)
    pid = int(text)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)  # killed and reaped (a zombie would still answer)


def test_run_times_out_and_kills(tmp_path: Path) -> None:
    binary, pid_file = hanging_git(tmp_path)

    async def run() -> None:
        started = time.monotonic()
        with pytest.raises(GitError, match="timed out after 1.5s"):
            await Git(binary, tmp_path).run("status", timeout=1.5)
        assert time.monotonic() - started < 10
        assert_gone(pid_file)

    asyncio.run(run())


def test_default_timeout_applies_to_plain_git(tmp_path: Path,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    binary, pid_file = hanging_git(tmp_path)
    monkeypatch.setattr(gitexec, "GIT_TIMEOUT", 1.5)

    async def run() -> None:
        with pytest.raises(GitError, match="timed out"):
            await run_git_plain(binary, "init", "--bare", str(tmp_path / "r"))
        assert_gone(pid_file)
        pid_file.unlink(missing_ok=True)
        with pytest.raises(GitError, match="timed out"):
            await Git(binary, tmp_path).run_full("status")
        assert_gone(pid_file)

    asyncio.run(run())


def test_cancellation_kills_the_child(tmp_path: Path) -> None:
    binary, pid_file = hanging_git(tmp_path)

    async def run() -> None:
        task = asyncio.create_task(Git(binary, tmp_path).run("status"))
        deadline = time.monotonic() + 10
        while not (pid_file.exists() and pid_file.read_text().strip()):
            assert time.monotonic() < deadline
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert_gone(pid_file)

    asyncio.run(run())
