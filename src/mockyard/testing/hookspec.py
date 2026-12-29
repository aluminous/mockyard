"""Hooks the ``yard`` plugin calls in a project's ``conftest.py`` (docs/testing.md)."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mockyard.testing.yard import Yard


def pytest_mockyard_reset(yard: Yard) -> None:
    """Reset the application under test: called by every ``yard.reset()`` (before each test
    and mid-test), after the emulators are back at baseline and after the topology's
    ``reset_hook``. An exception fails the reset."""
