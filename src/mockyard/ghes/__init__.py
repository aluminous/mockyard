"""GitHub Enterprise Server 3.16 emulator: REST under ``/api/v3``, git smart HTTP, raw files.

See ``docs/ghes.md``.
"""

from __future__ import annotations

from mockyard.ghes.app import GhesEmulator, build_ghes_app
from mockyard.ghes.config import GhesConfig, load_config
from mockyard.ghes.domain import (
    DomainEvent,
    DomainEventBus,
    Push,
    RefCreated,
    RefDeleted,
    RepositoryCreated,
    RepositoryDeleted,
    RepositoryUpdated,
)
from mockyard.ghes.identity import Identity

__all__ = [
    "DomainEvent",
    "DomainEventBus",
    "GhesConfig",
    "GhesEmulator",
    "Identity",
    "Push",
    "RefCreated",
    "RefDeleted",
    "RepositoryCreated",
    "RepositoryDeleted",
    "RepositoryUpdated",
    "build_ghes_app",
    "load_config",
]
