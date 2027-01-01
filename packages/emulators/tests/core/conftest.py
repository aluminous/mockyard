from __future__ import annotations

import itertools
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mockyard_emulators.core.journal import Journal


def fake_clock() -> Callable[[], datetime]:
    """Deterministic clock: 2026-01-01T00:00:00.000Z plus 1 ms per call."""
    start = datetime(2026, 1, 1, tzinfo=UTC)
    counter = itertools.count()
    return lambda: start + timedelta(milliseconds=next(counter))


def tree(root: Path) -> dict[str, bytes]:
    """Every file under root (relative POSIX path -> bytes)."""
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def populate(journal: Journal) -> None:
    """A representative event sequence: updates, deletes, bodies, epochs, tests."""
    journal.set_test("tests/test_a.py::test_one")
    for i in range(1, 4):
        journal.append(
            "ghes",
            "ghes.pull_request.opened",
            {"number": i, "headers": {"Authorization": "token abc"}},
            entity=f"ghes/repos/acme/app/pulls/{i}",
            state={"number": i, "title": f"PR {i}", "state": "open", "body": "line1\nline2\n"},
        )
    journal.append(
        "ghes",
        "ghes.pull_request.closed",
        {"number": 2},
        entity="ghes/repos/acme/app/pulls/2",
        state={"number": 2, "title": "PR 2", "state": "closed"},
    )
    journal.append(
        "spinnaker",
        "spinnaker.execution.started",
        {"id": "01HX"},
        entity="spinnaker/executions/01HX",
        state={"id": "01HX", "status": "RUNNING", "log": "x" * 70_000},
    )
    journal.append("mocks", "mocks.request.unmatched", {"path": "/v1/thing"})
    journal.append(
        "ghes", "ghes.repo.deleted", {}, entity="ghes/repos/acme/app/pulls/3", deleted=True
    )
    journal.bump_epoch()
    journal.set_test("tests/test_a.py::test_two")
    journal.append(
        "cluster:target-a",
        "clusters.rollout.healthy",
        {"name": "app"},
        entity="clusters/target-a/rollouts/default/app",
        state={"phase": "Healthy", "replicas": 2},
    )
    journal.append(
        "spinnaker",
        "spinnaker.execution.started",
        {},
        entity="spinnaker/executions/02HX",
        state={"id": "02HX", "log": "x" * 70_000},
    )
    journal.set_test(None)


@pytest.fixture
def journal() -> Journal:
    j = Journal(clock=fake_clock())
    yield j
    j.close()
