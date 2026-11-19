"""``yard.rollouts`` without a cluster: topology time scale, per-test reset, references."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from mockyard.testing import NotYetAvailable
from mockyard.testing.rollouts import Rollouts, begin, close_session, topology_scale


def fake_yard(info: dict[str, Any], clusters: dict[str, Any] | None = None) -> Any:
    endpoints = SimpleNamespace(info=info, clusters=clusters or {}, admin="http://127.0.0.1:9")
    session = SimpleNamespace(endpoints=endpoints)
    return SimpleNamespace(session=session, cluster=lambda name: None)


def test_time_scale_comes_from_the_topology_and_needs_clusters() -> None:
    yard = fake_yard({"rollouts": {"time_scale": 0.05}})
    assert topology_scale(yard.session) == 0.05
    assert topology_scale(fake_yard({}).session) == 1.0
    r = Rollouts(yard)
    assert r.time_scale == 0.05 and r.actions == []
    with pytest.raises(NotYetAvailable):
        r.time_scale = 0.01
    with pytest.raises(NotYetAvailable):
        r.record("main/demo/demo")
    begin(yard)  # no clusters: nothing started
    close_session(yard.session)


def test_begin_restores_the_topology_scale() -> None:
    acc = SimpleNamespace(scale=0.5, stop=lambda: None, on_action=None)
    yard = fake_yard({"rollouts": {"time_scale": 0.1}})
    yard.session._rollouts_accelerator = acc
    begin(yard)
    assert acc.scale == 0.1
    close_session(yard.session)
    assert yard.session._rollouts_accelerator is None


def test_record_refs_and_verdict_arguments() -> None:
    yard = fake_yard({}, clusters={"main": SimpleNamespace()})
    r = Rollouts(yard)
    with pytest.raises(ValueError, match="cluster>/<namespace>/<name>"):
        r.record("demo/demo")
    with pytest.raises(KeyError, match="no cluster 'other'"):
        r.record("other/demo/demo")
    with pytest.raises(ValueError, match="verdict or a value"):
        r.verdict("k")
    with pytest.raises(ValueError, match="one of"):
        r.verdict("k", "maybe")
