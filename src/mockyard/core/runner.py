"""The single place where Mockyard starts subprocesses."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mockyard.core.errors import CommandError, MockyardError
from mockyard.core.redact import Redactor

log = logging.getLogger("mockyard.cmd")

STDERR_TAIL_LINES = 15


@dataclass(frozen=True)
class CommandResult:
    args: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str
    duration: float

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    def json(self) -> Any:
        try:
            return json.loads(self.stdout)
        except json.JSONDecodeError as e:
            raise MockyardError(
                f"expected JSON from `{self.args[0]}` but got: {self.stdout[:200]!r}"
            ) from e


def tail(text: str, lines: int = STDERR_TAIL_LINES) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


class CommandRunner:
    """Runs commands with timeouts, captured output, redaction and structured errors.

    Tests replace `_spawn` (see tests/fakes.py) to script command results.
    """

    def __init__(
        self,
        *,
        redactor: Redactor | None = None,
        default_timeout: float = 120.0,
        base_env: Mapping[str, str] | None = None,
    ) -> None:
        self.redactor = redactor or Redactor()
        self.default_timeout = default_timeout
        self.base_env = dict(base_env) if base_env is not None else None

    # -- public API -------------------------------------------------------------------------
    def run(
        self,
        args: Sequence[str | Path],
        *,
        input: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        check: bool = True,
        cwd: Path | None = None,
    ) -> CommandResult:
        argv = tuple(str(a) for a in args)
        shown = self.redactor.redact(" ".join(argv))
        limit = timeout if timeout is not None else self.default_timeout
        log.debug("run: %s", shown)
        start = time.monotonic()
        try:
            rc, out, err = self._spawn(argv, input, self._env(env), limit, cwd)
        except subprocess.TimeoutExpired as e:
            partial = e.stderr.decode() if isinstance(e.stderr, bytes) else (e.stderr or "")
            raise CommandError(
                argv_redacted(self.redactor, argv),
                returncode=None,
                stderr_tail=self.redactor.redact(tail(partial)),
                timed_out=True,
                hint=f"the command did not finish within {limit:.0f}s",
            ) from None
        except FileNotFoundError:
            raise CommandError(
                argv_redacted(self.redactor, argv),
                returncode=None,
                stderr_tail="",
                hint=f"`{argv[0]}` is not installed or not on PATH",
            ) from None
        duration = time.monotonic() - start
        log.debug("rc=%s in %.1fs: %s", rc, duration, shown)
        result = CommandResult(argv, rc, out, err, duration)
        if check and rc != 0:
            detail = tail(err) or tail(out)
            raise CommandError(
                argv_redacted(self.redactor, argv),
                returncode=rc,
                stderr_tail=self.redactor.redact(detail),
            )
        return result

    def passthrough(
        self, args: Sequence[str | Path], *, env: Mapping[str, str] | None = None
    ) -> int:
        """Run with inherited stdio (for `mockyard kubectl ...`). Returns the exit code."""
        argv = [str(a) for a in args]
        log.debug("passthrough: %s", self.redactor.redact(" ".join(argv)))
        try:
            return subprocess.call(argv, env=self._env(env))
        except FileNotFoundError:
            raise MockyardError(f"`{argv[0]}` is not installed or not on PATH") from None

    def which(self, name: str) -> str | None:
        return shutil.which(name)

    # -- seams ------------------------------------------------------------------------------
    def _spawn(
        self,
        argv: tuple[str, ...],
        input: str | None,
        env: dict[str, str] | None,
        timeout: float,
        cwd: Path | None,
    ) -> tuple[int, str, str]:
        p = subprocess.run(
            argv,
            input=input,
            env=env,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=None if input is not None else subprocess.DEVNULL,
        )
        return p.returncode, p.stdout, p.stderr

    def _env(self, extra: Mapping[str, str] | None) -> dict[str, str] | None:
        if extra is None and self.base_env is None:
            return None
        env = dict(self.base_env if self.base_env is not None else os.environ)
        env.update(extra or {})
        return env


def argv_redacted(redactor: Redactor, argv: Sequence[str]) -> list[str]:
    return [redactor.redact(a) for a in argv]
