"""The test-facing API: ``Yard`` (the ``yard`` pytest fixture), backends and facades.

Importing this package does not import pytest; the plugin lives in
``mockyard.testing.plugin`` (pytest loads it through the ``pytest11`` entry point).
See ``docs/testing.md``.
"""

from __future__ import annotations

from mockyard.testing.backend import (
    AttachBackend,
    Backend,
    BackendError,
    ClusterBackend,
    Endpoints,
    LocalBackend,
)
from mockyard.testing.facades import (
    Events,
    GitHub,
    Mocks,
    NotYetAvailable,
    State,
    WaitTimeout,
    wait_until,
)
from mockyard.testing.yard import ResetFailed, Yard, YardSession, safe_test_id

__all__ = [
    "AttachBackend",
    "Backend",
    "BackendError",
    "ClusterBackend",
    "Endpoints",
    "Events",
    "GitHub",
    "LocalBackend",
    "Mocks",
    "NotYetAvailable",
    "ResetFailed",
    "State",
    "WaitTimeout",
    "Yard",
    "YardSession",
    "safe_test_id",
    "wait_until",
]
