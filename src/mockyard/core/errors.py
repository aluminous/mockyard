"""Error types. Expected failures carry a one-line message and an optional hint for the user."""

from __future__ import annotations

from collections.abc import Sequence


class MockyardError(Exception):
    """An expected failure: printed as one line plus a hint, without a traceback."""

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint

    def __str__(self) -> str:
        return self.message


class CommandError(MockyardError):
    """A subprocess failed, timed out, or could not be started. Output is already redacted."""

    def __init__(
        self,
        args: Sequence[str],
        *,
        returncode: int | None,
        stderr_tail: str,
        timed_out: bool = False,
        hint: str | None = None,
    ) -> None:
        self.command = tuple(args)
        self.returncode = returncode
        self.stderr_tail = stderr_tail
        self.timed_out = timed_out
        shown = " ".join(self.command)
        if len(shown) > 200:
            shown = shown[:197] + "..."
        if timed_out:
            what = "timed out"
        elif returncode is None:
            what = "could not be started"
        else:
            what = f"failed with exit code {returncode}"
        message = f"command {what}: {shown}"
        if stderr_tail:
            message += f"\n{stderr_tail}"
        super().__init__(message, hint)


class TopologyError(MockyardError):
    """The topology or a profile file is invalid. `problems` lists one entry per bad key."""

    def __init__(self, source: str, problems: Sequence[str], hint: str | None = None) -> None:
        self.source = source
        self.problems = list(problems)
        lines = [f"invalid {source}:"] + [f"  - {p}" for p in self.problems]
        super().__init__("\n".join(lines), hint)


class WaitTimeout(MockyardError):
    """A readiness wait ran out of time."""
