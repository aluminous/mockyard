"""The error both emulators raise for an expected failure."""

from __future__ import annotations


class MockyardError(Exception):
    """An expected failure: printed as one line plus a hint, without a traceback."""

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint

    def __str__(self) -> str:
        return self.message
