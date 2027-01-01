"""The black-box parity suite (``docs/parity.md``): every recording replayed over HTTP.

All cases run once, a few emulators at a time, before the first test; each test then reports
one case."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from parity.compare import compare
from parity.ledger import coverage
from parity.replay import Replay, load_cases, ulid_time
from parity.run import Result, config, run, unused_waivers
from parity.targets import Emulator

CASES = load_cases()


@pytest.fixture(scope="session")
def results(request: pytest.FixtureRequest) -> dict[str, Result]:
    wanted = {i.callspec.params["case"] for i in request.session.items
              if "case" in getattr(getattr(i, "callspec", None), "params", {})
              and i.path == Path(__file__)}
    if any(i.name == "test_no_waiver_is_unused" for i in request.session.items):
        wanted = set(CASES)
    targets = [Emulator(config()) for _ in range(min(len(wanted), os.cpu_count() or 1, 4))]
    return {r.case: r for r in run([CASES[c] for c in CASES if c in wanted], targets)}


@pytest.mark.timeout(900)  # the first test waits for all cases
@pytest.mark.parametrize("case", CASES)
def test_case(results: dict[str, Result], case: str) -> None:
    result = results[case]
    if result.skipped:
        pytest.skip(result.skipped)
    assert result.checks, "nothing was compared"
    assert not result.diffs, "\n".join(result.diffs[:40])


@pytest.mark.timeout(900)
def test_no_waiver_is_unused(results: dict[str, Result]) -> None:
    ran = [r for r in results.values() if not r.skipped]
    if any("kustomize" in r.skipped for r in results.values()):
        pytest.skip("the bake cases did not run")
    assert not unused_waivers(CASES.values(), ran)


def test_every_recorded_behaviour_has_a_case() -> None:
    assert not coverage(CASES).problems


def test_a_row_without_a_case_and_a_case_without_a_row_are_reported() -> None:
    row = "| Something | golden: {} | |\n"
    found = coverage(CASES, "## Spinnaker\n" + row.format("reference/run1-final.json")
                     + row.format("nowhere/run-final.json")).problems
    assert any("FIDELITY.md:3: no case" in p for p in found)
    assert any(p.startswith("stages/wait/short: no row") for p in found)
    assert not any(p.startswith("reference:") for p in found)


def test_compare_reports_extra_items_and_order() -> None:
    rec = {"stages": [{"refId": "a"}, {"refId": "b"}]}
    assert not compare(rec, rec).diffs
    extra = {"stages": [*rec["stages"], {"refId": "c"}]}
    assert [d.path for d in compare(rec, extra).diffs] == ["$.stages[c]"]
    assert [d.path for d in compare(rec, {"stages": rec["stages"][::-1]}).diffs] == [
        "$.stages.order"]
    assert not compare(rec, extra, waivers=[(r"stages\[c\]", "why")]).diffs


def test_executions_of_earlier_cases_are_not_taken_for_this_ones() -> None:
    """The real containers keep them; an execution no answer names is a new one."""
    case = CASES["stages/pipeline/child-success-wait"]
    old, run, child = (f"01MB6H0C5{n}12Q585HQYZ95FX4K" for n in "ABC")
    listing = [{"id": i, "type": "PIPELINE"} for i in (old, run, child)]
    target = SimpleNamespace(began=ulid_time(run), gate=httpx.Client(
        base_url="http://gate", transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=listing))))
    replay = Replay(case, target)
    replay.ids[case.finals["run"]["id"]] = run
    assert replay.executions() == {"run": run, "child": child}


def test_a_run_nothing_followed_is_finished_once() -> None:
    """Later, a canceled webhook's read timeout would show in ``failures/cancel-mid-run``."""
    case, finished = CASES["failures/cancel-mid-run"], []
    replay = Replay(case, SimpleNamespace(finish=finished.append))
    replay.ids[case.finals["run"]["id"]] = "mine"
    replay.finish()
    assert finished == [["mine"]]


def test_waivers_for_the_containers_do_not_excuse_the_emulator() -> None:
    name = "features/triggers/manual-no-triggers"
    assert not CASES[name].extra["waivers"]
    assert load_cases("real")[name].extra["waivers"]


def test_a_case_that_builds_on_another_waits_for_echo_to_read_its_pipelines() -> None:
    calls: list[object] = []
    replay = Replay(CASES["features/triggers/webhook-no-constraints-embedded-artifact"],
                    SimpleNamespace(begin=lambda deployer: None, finish=lambda eids: None,
                                    advance=lambda gap, duration: calls.append(gap)))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(Replay, "play", lambda self: calls.append(self.case.name))
        for check in ("finals", "objects", "webhooks", "expressions"):
            mp.setattr(Replay, f"check_{check}", lambda self: None)
        mp.setattr(Replay, "executions", lambda self: {})
        replay.run()
    setup, gap, case = calls
    assert (setup, case) == ("features/triggers/_webhook-setup", replay.case.name)
    assert gap > 30
