"""Current-state view derived from the journal: latest snapshot per entity, current epoch only."""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from mockyard_emulators.core.journal import Event


@dataclass(frozen=True, slots=True)
class EntityRecord:
    path: str
    state: dict[str, Any]
    seq: int
    epoch: int
    updated: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "state": self.state,
            "seq": self.seq,
            "epoch": self.epoch,
            "updated": self.updated,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> EntityRecord:
        return cls(raw["path"], raw["state"], raw["seq"], raw["epoch"], raw["updated"])


def under_prefix(path: str, prefix: str) -> bool:
    """Segment-wise prefix match: ``a/b`` is under ``a`` and ``a/b``, not under ``a/bc``."""
    prefix = prefix.strip("/")
    return not prefix or path == prefix or path.startswith(prefix + "/")


class StateStore:
    """Thread-safe map of entity path -> latest :class:`EntityRecord` for the current epoch.

    Feed it every event in seq order (``journal.add_listener(store.apply)``). An event with a newer
    epoch clears the view: each epoch starts empty.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entities: dict[str, EntityRecord] = {}
        self._epoch = 0
        self._seq = 0

    @property
    def epoch(self) -> int:
        return self._epoch

    @property
    def seq(self) -> int:
        """Seq of the last event applied."""
        return self._seq

    def apply(self, event: Event) -> None:
        with self._lock:
            if event.seq <= self._seq:
                return
            if event.epoch > self._epoch:
                self._entities.clear()
                self._epoch = event.epoch
            self._seq = event.seq
            if event.entity is None:
                return
            if event.deleted:
                self._entities.pop(event.entity, None)
            else:
                self._entities[event.entity] = EntityRecord(
                    event.entity, event.state or {}, event.seq, event.epoch, event.ts
                )

    def get(self, path: str) -> EntityRecord | None:
        with self._lock:
            return self._entities.get(path)

    def list(self, prefix: str = "") -> list[EntityRecord]:
        """Records under ``prefix`` (segment-wise), sorted by path."""
        return self.snapshot(prefix)[2]

    def snapshot(self, prefix: str = "") -> tuple[int, int, list[EntityRecord]]:
        """``(seq, epoch, records)`` read atomically: the records are the state as of ``seq``."""
        with self._lock:
            items = [r for p, r in self._entities.items() if under_prefix(p, prefix)]
            seq, epoch = self._seq, self._epoch
        return seq, epoch, sorted(items, key=lambda r: r.path)

    @classmethod
    def from_events(cls, events: Iterable[Event]) -> StateStore:
        store = cls()
        for event in events:
            store.apply(event)
        return store

    @classmethod
    def from_journal_file(cls, path: str | os.PathLike[str]) -> StateStore:
        """Rebuild from a journal JSON-lines file (read-only; a truncated tail is ignored)."""
        store = cls()
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                if not line.endswith("\n"):
                    break
                if line.strip():
                    store.apply(Event.from_dict(json.loads(line)))
        return store


__all__ = ["EntityRecord", "StateStore", "under_prefix"]
