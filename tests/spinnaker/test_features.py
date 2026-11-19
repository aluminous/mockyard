"""Conformance with golden capture 3 (``fixtures/spinnaker/1.25.4/features/``,
``docs/poc-findings/golden-capture-3.md``): limitConcurrent queueing, declared and webhook
triggers, pipeline expected artifacts, runJobManifest, stage timeouts."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from .features import FEATURES, check_finals, echo_types, load, recorded_echo_types, replay
from .harness import Harness, running


@pytest.fixture
def h() -> Iterator[Harness]:
    with running(scale=0.01) as harness:
        yield harness


def setup_case(h: Harness, case: Path) -> None:
    pipeline = load(case / "pipeline.json") if (case / "pipeline.json").exists() else None
    if pipeline is not None:
        h.ensure_app(str(pipeline["application"]))
    if (case / "template.json").exists():
        h.save_template(load(case / "template.json"))


# ------------------------------------------------------------------ limitConcurrent

LIMIT_CASES = sorted(p.name for p in (FEATURES / "limit-concurrent").iterdir() if p.is_dir())


@pytest.mark.parametrize("case", LIMIT_CASES)
def test_limit_concurrent(h: Harness, case: str) -> None:
    folder = FEATURES / "limit-concurrent" / case
    setup_case(h, folder)
    r = replay(h, folder)
    problems = check_finals(r)
    for label, eid in r.labels.items():
        if (folder / f"{label}-echo-events.json").exists():
            got, want = echo_types(h, eid), recorded_echo_types(folder, label)
            if sorted(got) != sorted(want):  # arrival order is not emission order
                problems.append(f"echo {label}: {got}, recorded {want}")
    assert not problems, "\n".join(problems)


def test_absent_limit_concurrent_differs_by_pipeline_kind(h: Harness) -> None:
    """Plain config without the fields: false; v2 templated (template and instance without
    them): limitConcurrent true, keepWaitingPipelines false (both recorded)."""
    plain = load(FEATURES / "limit-concurrent/absent-plain/a-final.json")
    tpl = load(FEATURES / "limit-concurrent/absent-templated/a-final.json")
    assert (plain["limitConcurrent"], tpl["limitConcurrent"]) == (False, True)
    assert tpl["keepWaitingPipelines"] is False


def test_waiting_execution_in_the_state_entity(h: Harness) -> None:
    folder = FEATURES / "limit-concurrent" / "second-trigger-waits"
    setup_case(h, folder)
    pipeline = load(folder / "pipeline.json")
    h.save_pipeline(pipeline)
    app, name = pipeline["application"], pipeline["name"]
    a = h.trigger(app, name, {"type": "manual", "user": "u"})
    from .features import quiet

    quiet(h)
    b = h.trigger(app, name, {"type": "manual", "user": "u"})
    quiet(h)
    summary = h.emu.store.executions[b].summary()
    assert summary["status"] == "NOT_STARTED"
    assert summary["waiting"]["behind"] == [a]
    assert echo_types(h, b) == []
    h.gate.put(f"/pipelines/{a}/cancel")
    h.finish(a)
    quiet(h)
    assert "waiting" not in h.emu.store.executions[b].summary()
    assert h.emu.store.executions[b].status == "RUNNING"


def test_reset_clears_the_queue(h: Harness) -> None:
    folder = FEATURES / "limit-concurrent" / "second-trigger-waits"
    setup_case(h, folder)
    pipeline = load(folder / "pipeline.json")
    h.save_pipeline(pipeline)
    app, name = pipeline["application"], pipeline["name"]
    h.trigger(app, name, {"type": "manual", "user": "u"})
    from .features import quiet

    quiet(h)
    h.trigger(app, name, {"type": "manual", "user": "u"})
    quiet(h)
    assert h.emu.executor.pending
    h.reset()
    assert not h.emu.executor.pending and not h.emu.store.executions
    # the queue starts empty again: a new trigger runs at once
    h.ensure_app(app)
    h.save_pipeline(pipeline)
    c = h.trigger(app, name, {"type": "manual", "user": "u"})
    quiet(h)
    assert h.emu.store.executions[c].status == "RUNNING"


def _unused(*_: Any) -> None:
    return None
