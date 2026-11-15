"""The span recorder (`mockyard.core.timing`): nesting, threads, summaries, JSON, persistence."""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from mockyard.core import timing


class Clock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t

    def tick(self, dt: float) -> None:
        self.t += dt


def test_span_is_a_no_op_without_a_recorder() -> None:
    assert timing.active() is None
    with timing.span("anything", cluster="hub", image="x") as s:
        s.detail["more"] = 1  # accepted, discarded
    assert timing.active() is None


def test_nesting_detail_and_errors() -> None:
    clock = Clock()
    rec = timing.Recorder(clock=clock)
    with rec.activate():
        with timing.span("up") as up:
            clock.tick(1)
            with timing.span("prefetch", ref="r") as p:
                clock.tick(2)
                p.detail["bytes"] = 5
            with pytest.raises(ValueError), timing.span("boom"):
                clock.tick(0.5)
                raise ValueError("bad thing\nsecond line")
            clock.tick(0.5)
    assert timing.active() is None
    names = {s.name: s for s in rec.spans}
    assert names["prefetch"].parent == up.id and names["boom"].parent == up.id
    assert names["prefetch"].seconds == 2 and up.seconds == 4
    assert names["prefetch"].detail == {"ref": "r", "bytes": 5}
    assert names["boom"].error == "ValueError: bad thing"
    assert [s.name for s in rec.children(up)] == ["prefetch", "boom"]


def test_parallel_spans_from_threads_nest_under_the_submitting_span() -> None:
    rec = timing.Recorder()
    barrier = threading.Barrier(3)

    def work(key: str) -> str:
        with timing.span("kind create", cluster=key):
            barrier.wait(5)
            time.sleep(0.05)
            with timing.span("inner", cluster=key):
                pass
        return key

    with rec.activate(), timing.span("up"), timing.span("create", parallel=True) as par, \
            ThreadPoolExecutor(3) as ex:
        done = list(ex.map(timing.wrap(work), ["hub", "a", "b"]))
    assert sorted(done) == ["a", "b", "hub"]
    kids = rec.children(par)
    assert sorted(k.cluster or "" for k in kids) == ["a", "b", "hub"]
    for k in kids:
        [inner] = rec.children(k)
        assert inner.cluster == k.cluster
    summed = sum(k.seconds for k in kids)
    assert summed > par.seconds * 2  # ran concurrently: summed time well above wall time
    data = rec.to_dict()
    [up] = data["spans"]
    [create] = up["children"]
    assert create["parallel"] is True
    assert create["summed_seconds"] == pytest.approx(summed, abs=0.01)


def test_without_wrap_threads_record_nothing() -> None:
    rec = timing.Recorder()
    with rec.activate(), timing.span("up"):
        t = threading.Thread(target=lambda: timing.span("lost").__enter__())
        t.start()
        t.join()
    assert [s.name for s in rec.spans] == ["up"]


def test_recording_starts_a_recorder_or_nests_into_the_active_one() -> None:
    with timing.recording("up", env="e") as (rec, root):
        assert timing.active() is rec and root.parent is None
        with timing.recording("wire") as (rec2, wire):
            assert rec2 is rec and wire.parent == root.id
    assert timing.active() is None
    outer = timing.Recorder()
    with outer.activate(), timing.span("session") as session, \
            timing.recording("up") as (rec3, up):
        assert rec3 is outer and up.parent == session.id


def _sample() -> tuple[timing.Recorder, timing.Span]:
    clock = Clock()
    rec = timing.Recorder(clock=clock)
    with rec.activate(), timing.span("up") as root:
        with timing.span("prefetch"):
            clock.tick(10)
        with timing.span("kind create", parallel=True):
            with timing.span("kind create", cluster="hub"):
                pass
            with timing.span("kind create", cluster="a"):
                pass
            clock.tick(30)
        with timing.span("components"):
            clock.tick(50)
        clock.tick(10)  # outside any phase
    # Fix the per-cluster durations for the maths (they were opened/closed instantly).
    hub, a = rec.find("kind create", cluster="hub")[0], rec.find("kind create", cluster="a")[0]
    hub.end, a.end = hub.start + 30, a.start + 25
    return rec, root


def test_summary_maths() -> None:
    rec, root = _sample()
    assert root.seconds == 100
    rows = timing.summary_rows(rec, root, top=2)
    assert [r[0] for r in rows] == ["components", "kind create", "other"]
    assert rows[0][1:3] == (50, 0.5)
    assert rows[1][3] == "parallel x2, 55.0s summed, slowest hub"
    label, secs, share, note = rows[2]
    assert (secs, share) == (pytest.approx(20), pytest.approx(0.2))
    assert note == "1 more phases"
    text = timing.summary(rec, root)
    assert text.splitlines()[0] == "timings: up 100.0s"
    assert "other" in text and "outside any phase" in text  # 10s outside every phase


def test_json_shape_and_tree() -> None:
    rec, root = _sample()
    doc = rec.to_dict(root, command="up", env="e")
    assert doc["schema"] == 1 and doc["command"] == "up" and doc["env"] == "e"
    assert doc["total_seconds"] == 100
    [up] = doc["spans"]
    assert [c["name"] for c in up["children"]] == ["prefetch", "kind create", "components"]
    create = up["children"][1]
    assert create["start"] == 10 and create["summed_seconds"] == 55
    assert {c["cluster"] for c in create["children"]} == {"hub", "a"}
    json.dumps(doc)
    text = timing.tree(rec, root)
    assert "  kind create [hub]  30.0s  30%" in text
    assert timing.tree_from_dict(doc).splitlines()[0].startswith("up  100.0s  100%")


def test_detail_values_are_made_jsonable() -> None:
    rec = timing.Recorder()
    with rec.activate(), timing.span("x", path=Path("/tmp/a"), items={1, 2}):
        pass
    doc = rec.to_dict()
    assert doc["spans"][0]["detail"] == {"path": "/tmp/a", "items": [1, 2]}


def test_persist_and_load_latest(tmp_path: Path) -> None:
    rec, root = _sample()
    run = timing.Run("up", rec, root)
    p1 = timing.persist(run.to_dict(env="e"), tmp_path / "timings", "up")
    assert p1 is not None and p1.name.startswith("up-") and p1.suffix == ".json"
    assert json.loads(p1.read_text())["total_seconds"] == 100
    p2 = timing.persist({"total_seconds": 1}, tmp_path / "timings", "down")
    assert p2 is not None
    assert timing.load_latest(tmp_path / "timings", "up")["total_seconds"] == 100
    assert json.loads((tmp_path / "timings" / "latest.json").read_text())["total_seconds"] == 1
    assert timing.load_latest(tmp_path / "nowhere", "up") is None
    blocked = tmp_path / "file"
    blocked.write_text("")
    assert timing.persist({}, blocked / "x", "up") is None  # never raises


def test_wait_clock_counts_outermost_calls_only_while_armed() -> None:
    clock = timing.WaitClock()

    def inner() -> None:
        with clock.measure("inner"):
            time.sleep(0.01)

    def outer() -> None:
        with clock.measure("outer"):
            inner()
            time.sleep(0.01)

    outer()
    assert clock.snapshot()[:2] == (0.0, 0)  # not armed
    clock.armed = True
    outer()
    total, calls, by = clock.snapshot()
    assert calls == 1 and set(by) == {"outer"} and total >= 0.02


def test_timed_wait_decorator_uses_the_global_clock() -> None:
    @timing.timed_wait
    def wait_for_thing(x: int) -> int:
        return x * 2

    before = timing.WAITS.snapshot()
    timing.WAITS.armed = True
    try:
        assert wait_for_thing(2) == 4
    finally:
        timing.WAITS.armed = False
    after = timing.WAITS.snapshot()
    assert after[1] == before[1] + 1
    assert any("wait_for_thing" in k for k in after[2])


def test_annotate_adds_detail_to_the_current_span() -> None:
    timing.annotate(ignored=True)  # no recorder: no-op
    rec = timing.Recorder()
    with rec.activate(), timing.span("kind create") as s:
        timing.annotate(kind_ready_wait_s=9.0)
    assert s.detail == {"kind_ready_wait_s": 9.0}
