"""``yard.timings``: session setup, resets (control's phases), fixture overhead, waits."""

from __future__ import annotations

import shutil
import time
from pathlib import Path

import pytest

from mockyard.core import timing
from mockyard.testing.facades import wait_until
from mockyard.testing.timings import SessionTimings

PROJECT = Path(__file__).parent / "project"


def test_session_start_and_backend_spans() -> None:
    st = SessionTimings("cluster")
    with st.session_start():
        with timing.span("port-forward emulators"):
            time.sleep(0.01)
        with timing.recording("up") as (rec, up):  # the environment's `up` nests here
            assert rec is st.recorder
    assert timing.active() is None
    assert st.session_setup >= 0.01
    names = [s.name for s in st.recorder.children(st.start_span)]
    assert names == ["port-forward emulators", "up"]
    assert st.summary_lines()[0].startswith("session setup ")


def test_reset_phases_from_control_and_app() -> None:
    st = SessionTimings("local")
    result = {"timings_ms": {"reset": 100.0, "quiesce": 300.0, "epoch": 301.0,
                             "baseline": 400.0, "settle": 650.0, "projected": 700.0}}
    with st.test_phase("t::a", "setup"), st.phase("reset") as span:
        with timing.span("control reset") as control:
            pass
        with timing.span("app quiet"):
            pass
    st.record_reset(span, control, result, test="t::a")
    [entry] = st.resets
    assert entry["control_phases"] == {"reset": 0.1, "quiesce": 0.2, "epoch": 0.001,
                                       "baseline": 0.099, "settle": 0.25, "projected": 0.05}
    assert set(entry) >= {"test", "seconds", "control_reset", "app_quiet"}
    kids = [s.name for s in st.recorder.children(control)]
    assert kids == ["reset", "quiesce", "epoch", "baseline", "settle", "projected"]
    stats = st.reset_stats()
    assert stats["count"] == 1 and stats["max"] == entry["seconds"]


def test_body_waits_are_attributed_and_reset_waits_are_not() -> None:
    st = SessionTimings("local")
    with st.test_phase("t::w", "setup"):
        wait_until(lambda: True)  # harness waits (e.g. the app's reset) are not counted
    with st.test_phase("t::w", "body"):
        calls = iter([None, None, 1])
        wait_until(lambda: next(calls), interval=0.01)
    with st.test_phase("t::w", "teardown"):
        pass
    tt = st.tests["t::w"]
    assert tt.wait_calls == 1 and tt.waits >= 0.02 and tt.waits <= tt.body
    assert any("wait_until" in k for k in tt.waits_by_helper)
    assert not timing.WAITS.armed
    doc = st.to_dict()
    assert doc["tests"][0]["test"] == "t::w" and doc["waits"] == round(st.waits, 3)
    [test_span] = [s for s in st.recorder.children(st.root) if s.name == "test"]
    assert test_span.end is not None
    assert [s.name for s in st.recorder.children(test_span)] == ["setup", "body", "teardown"]


SAMPLE = '''
def test_one(yard):
    assert yard.timings.session_setup > 0
    yard.reset()

def test_two(yard):
    assert len(yard.timings.resets) >= 3
'''


@pytest.mark.timeout(120)
def test_plugin_summary_with_option(pytester: pytest.Pytester) -> None:
    root = pytester.path
    shutil.copytree(PROJECT / "config", root / "config")
    (root / "pytest.ini").write_text("[pytest]\nmockyard_config = config\n")
    (root / "test_sample.py").write_text(SAMPLE)
    quiet = pytester.runpytest_subprocess("-p", "no:cacheprovider", timeout=110)
    quiet.assert_outcomes(passed=2)
    assert "session setup" not in quiet.stdout.str()
    shown = pytester.runpytest_subprocess("-p", "no:cacheprovider", "--mockyard-timings",
                                          timeout=110)
    shown.assert_outcomes(passed=2)
    out = shown.stdout.str()
    assert "session setup" in out and "(local backend), first test body after" in out
    assert "resets: 3, mean" in out and "fixture overhead" in out
