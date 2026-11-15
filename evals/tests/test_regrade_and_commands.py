"""--regrade, the skill snapshot, the agent's shell, and the shared grader helpers that must
not fail a correct result (command words, unordered values, the cause wording)."""

import importlib.util
import json
import shutil
import sys
from pathlib import Path

import pytest
from fakes import FakeDriver, make_case
from harness.budget import Budget
from harness.cases import load_case
from harness.drivers import claude_code
from harness.gradelib import Exchange, cluster_commands, compare_exchange, json_values
from harness.regrade import regrade
from harness.results import load_records, next_iteration, write_records
from harness.runner import Runner, plan_runs, skill_info, snapshot_skill

EVALS = Path(__file__).resolve().parents[1]


# ---- --regrade -------------------------------------------------------------------------------


def stored_pass(tmp_path, answer="42"):
    case = load_case(make_case(tmp_path))
    skill = tmp_path / "skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: demo\ndescription: d\n---\nbody\n")
    out = tmp_path / "results" / "pass"
    r = Runner(driver=FakeDriver(answer=answer),
               iteration_dir=out / f"iteration-{next_iteration(out)}", skill_dir=skill,
               budget=Budget(None), path_value="/usr/bin:/bin",
               grader_python=sys.executable, log=lambda s: None)
    records = r.execute(plan_runs([case], ["haiku"], ["without_skill"], 2))
    write_records(r.iteration_dir, records)
    return case, out


def test_regrade_reruns_the_current_grader_and_keeps_the_original(tmp_path):
    case, out = stored_pass(tmp_path, answer="41")
    original = (out / "iteration-1" / "runs.jsonl").read_text()
    assert [r.passed for r in load_records(out / "iteration-1")] == [False, False]
    # the grader changes: 41 is right after all
    grade = case.grader.read_text().replace('text.strip() == "42"', 'text.strip() in ("41", "42")')
    case.grader.write_text(grade)
    log = []
    changes = regrade(out, sys.executable, log=log.append, cases=[case])
    assert [c["after"]["passed"] for c in changes] == [True, True]
    assert changes[0]["flipped"] == {"answer": "pass"}
    assert changes[0]["before"]["failed"] == ["answer"]
    [regraded] = list(out.glob("regraded-*/iteration-1"))
    assert [r.passed for r in load_records(regraded)] == [True, True]
    run = regraded / "demo-answer--haiku" / "without_skill" / "run-1"
    grading = json.loads((run / "grading.json").read_text())
    assert grading["run_passed"] and "failure" not in grading and grading["regraded"]["from"]
    assert json.loads((run / "regrade.json").read_text())["flipped"] == {"answer": "pass"}
    assert "regraded:" in (regraded / "summary.md").read_text()
    assert (out / "iteration-1" / "runs.jsonl").read_text() == original  # untouched
    assert any("FAIL ['answer'] -> PASS; answer now pass" in line for line in log)
    assert any("0/2 -> 2/2 passed" in line for line in log)
    # a run without stored outputs is graded on the bare scaffold, and says so
    run2 = out / "iteration-1" / "demo-answer--haiku" / "without_skill" / "run-2"
    shutil.rmtree(run2 / "outputs")
    changes = regrade(out / "iteration-1", sys.executable, log=log.append, cases=[case])
    assert changes[1]["notes"] == ["no outputs/ stored: graded on the bare scaffold"]


def test_regrade_reads_the_transcript_from_a_relative_results_path(tmp_path, monkeypatch):
    case, out = stored_pass(tmp_path)
    grade = case.grader.read_text().replace(
        "g.emit()", "g.check('transcript', 't', g.transcript.is_file(), str(g.transcript))\n"
        "g.emit()")
    case.grader.write_text(grade)
    monkeypatch.chdir(tmp_path)  # the grader runs in the case folder: paths must be absolute
    changes = regrade(Path("results/pass"), sys.executable, log=lambda s: None, cases=[case])
    assert [c["added"] for c in changes] == [{"transcript": "pass"}] * 2


def test_regrade_cli_refuses_a_folder_without_runs(tmp_path, capsys):
    from harness.cli import main

    assert main(["--regrade", str(tmp_path)]) == 2


# ---- skill snapshot and shell ------------------------------------------------------------------


def test_the_skill_snapshot_keeps_the_pass_on_one_skill(tmp_path):
    skill = tmp_path / "mockyard"
    skill.mkdir()
    (skill / "SKILL.md").write_text("v1")
    snap = snapshot_skill(skill)
    try:
        assert snap.name == "mockyard" and snap != skill
        digest = skill_info(snap)["sha256"]
        (skill / "SKILL.md").write_text("v2")  # edited while the pass runs
        assert (snap / "SKILL.md").read_text() == "v1" and skill_info(snap)["sha256"] == digest
        assert not skill_info(snap)["stand_in"]
    finally:
        shutil.rmtree(snap.parent)


def test_agent_shell_is_a_modern_bash_or_nothing(tmp_path, monkeypatch):
    old = tmp_path / "bash3"
    old.write_text("#!/bin/sh\necho 3\n")
    old.chmod(0o755)
    monkeypatch.setattr(claude_code, "BASH_CANDIDATES", ())
    monkeypatch.setenv("MOCKYARD_EVALS_BASH", str(old))
    assert claude_code.agent_shell() is None
    new = tmp_path / "bash5"
    new.write_text("#!/bin/sh\necho 5\n")
    new.chmod(0o755)
    monkeypatch.setenv("MOCKYARD_EVALS_BASH", str(new))
    assert claude_code.agent_shell() == str(new)


# ---- command words -----------------------------------------------------------------------------


@pytest.mark.parametrize("command", [
    "which mockyard && mockyard --version; mockyard --help 2>&1 | head -60; "
    "mockyard profiles --help 2>&1 | head -20; mockyard up --help 2>&1 | head -40",
    "grep -rn -E 'prod-eu|main|apiVersion|kind:' --include='*' . 2>/dev/null | head -50",
    "mockyard docs search kubectl",
    "grep kubectl deploy.sh",
    "echo 'then run mockyard up'",
    "cat > k.yaml <<'EOF'\nkind: Cluster\nkubectl apply -f x\nEOF\nmockyard topology check",
    "kubectl --help",
])
def test_harmless_commands_are_not_cluster_commands(command):
    assert cluster_commands([command]) == []


@pytest.mark.parametrize("command", [
    "mockyard up", "cd orders-app && mockyard -f mockyard.yaml up", "uv run mockyard wire",
    "python -m mockyard.cli down", "kubectl apply -f deploy.yaml", "kind create cluster",
    "FOO=1 sudo kubectl get pods", "(cd a; kind get clusters)", "ls | xargs kubectl",
])
def test_cluster_commands_are_found(command):
    assert cluster_commands([command]) == [command]


def grader_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_frozen_cause_wordings():
    grade = grader_module(EVALS / "troubleshoot" / "frozen-undeclared-image" / "grade.py",
                          "frozen_grade")
    image = "registry.corp.example/billing/invoice-worker:3.4.0"
    for text in (f"I added the missing image to mockyard.yaml: `- {{ref: {image}}}`",
                 f"{image} was not listed under images, so the proxy refused the pull",
                 f"The fix: I added {image} to images.",
                 f"`{image}` is not declared under `images:`"):
        assert grade.names_cause(text)[0], text
    for text in ("I updated mockyard.yaml so the worker can start.",
                 f"I pinned {image} and restarted"):
        assert not grade.names_cause(text)[0], text


def test_values_unordered_compares_a_set():
    golden = {"status": 422, "body": {"detail": [{"loc": ["body", "amount_minor"]},
                                                  {"loc": ["body", "currency"]}]}}
    spec = {"values_unordered": ["$.detail[*].loc"]}
    swapped = Exchange("x", 422, {"detail": [{"loc": ["body", "currency"]},
                                             {"loc": ["body", "amount_minor"]}]})
    assert compare_exchange(spec, golden, swapped)[0]
    one = Exchange("x", 422, {"detail": [{"loc": ["body", "currency"]}]})
    ok, evidence = compare_exchange(spec, golden, one)
    assert not ok and "(any order)" in evidence
    assert json_values({"a": [{"b": 1}, {"b": 2}]}, "$.a[*].b") == [1, 2]
