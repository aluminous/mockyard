"""Runtime and state: journal, current-state store, file projector, admin API, transports.

Emulators depend only on :class:`~mockyard_emulators.core.client.EventSink`.
See ``docs/runtime.md``.
"""

from __future__ import annotations

from mockyard_emulators.core.client import (
    AdminClient,
    AsyncAdminClient,
    EventSink,
    HttpEventSink,
    InProcessEventSink,
)
from mockyard_emulators.core.journal import (
    REDACTED,
    Event,
    EventDraft,
    Journal,
    Redactor,
    entity_path,
    quote_segment,
    unquote_segment,
    validate_entity_path,
)
from mockyard_emulators.core.projector import Projector, project
from mockyard_emulators.core.store import EntityRecord, StateStore

__all__ = [
    "REDACTED",
    "AdminClient",
    "AsyncAdminClient",
    "EntityRecord",
    "Event",
    "EventDraft",
    "EventSink",
    "HttpEventSink",
    "InProcessEventSink",
    "Journal",
    "Projector",
    "Redactor",
    "StateStore",
    "entity_path",
    "project",
    "quote_segment",
    "unquote_segment",
    "validate_entity_path",
]
