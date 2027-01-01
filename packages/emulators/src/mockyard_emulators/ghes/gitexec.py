"""Async ``git`` subprocesses with an isolated configuration.

Every git process the emulator starts (plumbing for REST, ``git http-backend`` for the smart
HTTP transport) runs with the user's global and system configuration disabled, so a developer's
``commit.gpgsign``, ``init.defaultBranch`` or hooks never change emulator behaviour or SHAs.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import signal
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from mockyard_emulators.core.errors import MockyardError

ZERO_SHA = "0" * 40
GIT_TIMEOUT = 120.0
"""Seconds a git child may run (plumbing, ``git init``, a seed import) before it is killed and
:class:`GitError` raised; generous because seeded repositories can be large. ``git
http-backend`` (``githttp.py``) streams and is not bound by it."""


class GitError(RuntimeError):
    """A git subprocess failed. ``stderr`` holds its (decoded) error output."""

    def __init__(self, args: Sequence[str], returncode: int, stderr: str) -> None:
        self.args_ = list(args)
        self.returncode = returncode
        self.stderr = stderr
        first = stderr.strip().splitlines()[-1] if stderr.strip() else f"exit {returncode}"
        super().__init__(f"git {' '.join(args[:3])}: {first}")


class GitNotFound(MockyardError):
    pass


def isolated_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """Environment for git children: no global/system config, no prompts, C locale."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("GIT_") and k not in {"PAGER", "EDITOR", "VISUAL"}
    }
    env.update(
        {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ADVICE": "0",
            "LC_ALL": "C",
            "LANG": "C",
        }
    )
    if extra:
        env.update(extra)
    return env


@dataclass(frozen=True)
class GitBinary:
    """The ``git`` executable and its ``http-backend``, located once at start-up."""

    git: str
    http_backend: str
    version: str

    @classmethod
    def locate(cls, git: str | None = None) -> GitBinary:
        """Find git on PATH (or use ``git``); fail clearly if git or http-backend is missing.

        Called once at construction time (blocking is fine: not on a running event loop).
        """
        exe = git or shutil.which("git")
        if not exe:
            raise GitNotFound("git is not on PATH; the GHES emulator needs git >= 2.18")
        try:
            exec_path = subprocess.run(
                [exe, "--exec-path"], capture_output=True, text=True, check=True, timeout=10
            ).stdout.strip()
            version = subprocess.run(
                [exe, "--version"], capture_output=True, text=True, check=True, timeout=10
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError) as exc:
            raise GitNotFound(f"cannot run {exe}: {exc}") from exc
        backend = Path(exec_path) / "git-http-backend"
        if not os.access(backend, os.X_OK):
            raise GitNotFound(
                f"git-http-backend not found at {backend} (from `git --exec-path`); install a "
                "full git (on Debian/Ubuntu it ships in the `git` package, not `git-core-minimal`)"
            )
        return cls(exe, str(backend), version)


class Git:
    """Run git against one repository directory (``--git-dir``)."""

    def __init__(self, binary: GitBinary, git_dir: Path) -> None:
        self.binary = binary
        self.git_dir = git_dir

    async def run(
        self,
        *args: str,
        input: bytes | None = None,
        env: Mapping[str, str] | None = None,
        check: bool = True,
        ok_codes: Sequence[int] = (0,),
        timeout: float | None = None,
    ) -> bytes:
        """Run ``git --git-dir=<dir> <args>`` and return stdout. Raises :class:`GitError`."""
        code, out, err = await self.run_full(*args, input=input, env=env, timeout=timeout)
        if check and code not in ok_codes:
            raise GitError(args, code, err.decode("utf-8", "replace"))
        return out

    async def run_full(
        self,
        *args: str,
        input: bytes | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> tuple[int, bytes, bytes]:
        """Run git; ``timeout`` defaults to :data:`GIT_TIMEOUT`. Raises :class:`GitError` when
        it runs out (the child is killed, also when the caller is cancelled)."""
        proc = await asyncio.create_subprocess_exec(
            self.binary.git,
            f"--git-dir={self.git_dir}",
            *args,
            stdin=asyncio.subprocess.PIPE if input is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=isolated_env(env),
        )
        out, err = await _communicate(proc, input, args, timeout)
        assert proc.returncode is not None
        return proc.returncode, out, err

    async def text(self, *args: str, **kw: object) -> str:
        out = await self.run(*args, **kw)  # type: ignore[arg-type]
        return out.decode("utf-8", "replace")


def kill_group(proc: asyncio.subprocess.Process) -> None:
    """SIGKILL a child started with ``start_new_session=True`` and its process group: for
    ``git http-backend``, also the ``receive-pack``/``upload-pack`` and hooks it runs."""
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(ProcessLookupError):
        proc.kill()


async def _communicate(
    proc: asyncio.subprocess.Process, input: bytes | None, args: Sequence[str],
    timeout: float | None,
) -> tuple[bytes, bytes]:
    """``proc.communicate`` bounded by ``timeout`` (default :data:`GIT_TIMEOUT`); the child is
    killed and reaped when the time runs out or the caller is cancelled (a reset)."""
    limit = GIT_TIMEOUT if timeout is None else timeout
    try:
        return await asyncio.wait_for(proc.communicate(input), timeout=limit)
    except TimeoutError:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        raise GitError(args, -9, f"timed out after {limit:g}s (killed)") from None
    except asyncio.CancelledError:
        if proc.returncode is None:
            proc.kill()
            await asyncio.shield(proc.wait())
        raise


async def run_git_plain(
    binary: GitBinary, *args: str, cwd: Path | None = None, timeout: float | None = None
) -> bytes:
    """Run git without ``--git-dir`` (e.g. ``git init``); ``timeout`` as for
    :meth:`Git.run_full`."""
    proc = await asyncio.create_subprocess_exec(
        binary.git,
        *args,
        cwd=cwd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=isolated_env(),
    )
    out, err = await _communicate(proc, None, args, timeout)
    if proc.returncode != 0:
        raise GitError(args, proc.returncode or -1, err.decode("utf-8", "replace"))
    return out
