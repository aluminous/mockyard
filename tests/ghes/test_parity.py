"""The GHES part of the black-box parity suite (``docs/parity.md``).

All cases run once, a few emulators at a time, before the first test; each test then reports
one case."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from parity.ghes import GhesEmulator, Names, fold, load_ghes_cases, operation, unfold
from parity.ledger import ghes_coverage
from parity.run import Result, run

CASES = load_ghes_cases()


@pytest.fixture(scope="session")
def results(request: pytest.FixtureRequest) -> dict[str, Result]:
    wanted = {i.callspec.params["case"] for i in request.session.items
              if "case" in getattr(getattr(i, "callspec", None), "params", {})
              and i.path == Path(__file__)}
    targets = [GhesEmulator() for _ in range(min(len(wanted), os.cpu_count() or 1, 4))]
    return {r.case: r for r in run([CASES[c] for c in CASES if c in wanted], targets)}


@pytest.mark.timeout(300)  # the first test waits for all cases
@pytest.mark.parametrize("case", CASES)
def test_case(results: dict[str, Result], case: str) -> None:
    result = results[case]
    assert result.checks or result.error, "nothing was compared"
    assert not result.diffs, "\n".join(result.diffs[:40])


def test_every_case_is_cited_and_every_operation_and_webhook_is_used() -> None:
    assert not ghes_coverage(CASES).problems


def test_what_no_case_or_no_row_covers_is_reported() -> None:
    row = "## GHES\n| Something | assumed; baseline: meta, nope | |\n"
    some = {n: CASES[n] for n in ("ghes/meta", "ghes/users", "ghes/emulator")}
    problems = ghes_coverage(some, row).problems
    assert "docs/FIDELITY.md:2: there is no case ghes/nope" in problems
    assert "ghes/users: no row of docs/FIDELITY.md cites this case" in problems
    assert not any(p.startswith("ghes/meta:") for p in problems)
    assert "pulls/update-branch: no case uses this operation" in problems
    assert "release-published: no case receives this webhook" in problems


def test_baselines_write_a_repeated_object_once() -> None:
    user = {k: k for k in "abcdef"}
    steps = [{"body": {"owner": user}}, {"body": [user, {**user, "a": "other"}, None]}]
    folded = fold(steps)
    assert folded[1]["body"][0] == "same as 1.body.owner" and unfold(folded) == steps


def test_operations_are_found_by_path() -> None:
    repo = "/repos/acme/app"
    assert operation("GET", f"{repo}/commits/heads/main/status?page=2") == (
        "repos/get-combined-status-for-ref")
    assert operation("HEAD", repo) == "repos/get"
    assert operation("GET", f"{repo}/no/such") is None


def test_values_of_one_run_get_names() -> None:
    names = Names("http://127.0.0.1:1234", "http://127.0.0.1:99")
    sha, other = "0123456789" * 4, "9876543210" * 4
    assert names.of({"a": sha, "b": f"{other}...", "c": [sha]}) == {
        "a": "<sha 1>", "b": "<sha 2>...", "c": ["<sha 1>"]}
    assert names.of(f"{sha[:12]}...{other[:7]} 7654321") == "<sha 1 short>...<sha 2 short> 7654321"
    assert names.of("http://127.0.0.1:1234/x") == "http://<host>/x"
    assert names.of({"at": "2026-01-01T00:00:00Z", "reset": int(names.started) + 3600}) == {
        "at": "2026-01-01T00:00:00Z", "reset": "<now+60m>"}
