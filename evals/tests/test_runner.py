import json
import sys

from fakes import FakeDriver, make_case
from harness.budget import Budget
from harness.cases import discover, load_case
from harness.results import (
    load_records,
    next_iteration,
    summary_markdown,
    write_benchmark,
    write_records,
)
from harness.runner import Runner, plan_runs, write_eval_metadata
from harness.transcript import metrics


def runner(tmp_path, driver, budget=None, skill=None):
    skill = skill or tmp_path / "skill"
    skill.mkdir(exist_ok=True)
    (skill / "SKILL.md").write_text("---\nname: demo\ndescription: d\n---\nbody\n")
    out = tmp_path / "out"
    return Runner(
        driver=driver,
        iteration_dir=out / f"iteration-{next_iteration(out)}",
        skill_dir=skill,
        budget=budget or Budget(None),
        path_value="/usr/bin:/bin",
        grader_python=sys.executable,
        log=lambda s: None,
    )


def test_plan_is_cheapest_first(tmp_path):
    case = load_case(make_case(tmp_path))
    plans = plan_runs([case], ["sonnet", "haiku"], ["with_skill", "without_skill"], 2)
    assert [(p.model, p.arm, p.run_number) for p in plans][:3] == [
        ("haiku", "without_skill", 1),
        ("haiku", "without_skill", 2),
        ("haiku", "with_skill", 1),
    ]
    assert len(plans) == 8


def test_runs_write_the_skill_creator_layout(tmp_path):
    case = load_case(make_case(tmp_path))
    driver = FakeDriver()
    r = runner(tmp_path, driver)
    plans = plan_runs([case], ["haiku"], ["with_skill", "without_skill"], 1)
    records = r.execute(plans)
    assert [rec.passed for rec in records] == [True, True]
    without, with_ = records
    assert with_.skill and with_.skill["stand_in"] is True
    run_dir = r.iteration_dir / "demo-answer--haiku" / "with_skill" / "run-1"
    grading = json.loads((run_dir / "grading.json").read_text())
    assert set(grading["expectations"][0]) >= {"text", "passed", "evidence"}
    assert grading["summary"] == {"passed": 2, "failed": 0, "total": 2, "pass_rate": 1.0}
    assert "failure" not in grading
    timing = json.loads((run_dir / "timing.json").read_text())
    assert timing["total_tokens"] == 30 and timing["total_duration_seconds"] == 1.5
    assert (run_dir / "outputs" / "app" / "answer.txt").read_text() == "42"
    assert (run_dir / "transcript.jsonl").exists()
    # the skill went into the workspace of the with_skill run only, and workspaces are gone
    req_with = driver.requests[1]
    assert not req_with.workdir.exists()
    write_records(r.iteration_dir, records)
    write_eval_metadata(r.iteration_dir, plans, records)
    meta = json.loads((r.iteration_dir / "demo-answer--haiku" / "eval_metadata.json").read_text())
    assert meta["prompt"] == "Write 42 into app/answer.txt." and len(meta["assertions"]) == 2
    assert load_records(r.iteration_dir)[0].case == "demo/answer"
    md = summary_markdown(records, {"title": "t"})
    assert "| demo/answer | haiku | with_skill | 1 | 1/1 |" in md and "0.800 USD" in md
    write_benchmark(r.iteration_dir, records, "demo")
    bench = json.loads((r.iteration_dir / "benchmark.json").read_text())
    assert {run["configuration"] for run in bench["runs"]} == {"with_skill", "without_skill"}


def test_a_failed_run_gets_a_failure_category_slot(tmp_path):
    case = load_case(make_case(tmp_path))
    r = runner(tmp_path, FakeDriver(answer="41"))
    [rec] = r.execute(plan_runs([case], ["haiku"], ["without_skill"], 1))
    assert not rec.passed and rec.failed_assertions == ["answer"]
    grading = json.loads(
        (r.iteration_dir / "demo-answer--haiku/without_skill/run-1/grading.json").read_text()
    )
    assert grading["failure"]["category"] is None
    assert "skill gap" in grading["failure"]["allowed_categories"]


def test_turn_limit_is_a_failure_even_if_the_files_are_right(tmp_path):
    case = load_case(make_case(tmp_path))
    r = runner(tmp_path, FakeDriver(subtype="error_max_turns"))
    [rec] = r.execute(plan_runs([case], ["haiku"], ["without_skill"], 1))
    assert rec.limit_hit == "max_turns" and not rec.passed and rec.assertions_passed == 2


def test_budget_guard_stops_launching_runs(tmp_path):
    case = load_case(make_case(tmp_path))
    r = runner(tmp_path, FakeDriver(cost=0.6), budget=Budget(1.0))
    records = r.execute(plan_runs([case], ["haiku"], ["without_skill"], 3))
    assert [rec.skipped is None for rec in records] == [True, True, False]
    assert "budget" in records[2].skipped and r.budget.spent == 1.2


def test_cost_is_estimated_when_none_is_reported(tmp_path):
    case = load_case(make_case(tmp_path))
    r = runner(tmp_path, FakeDriver(cost=None))
    [rec] = r.execute(plan_runs([case], ["haiku"], ["without_skill"], 1))
    assert rec.cost_source == "estimated" and rec.cost_usd > 0


def test_leftover_processes_are_killed(tmp_path):
    case = load_case(make_case(tmp_path))
    r = runner(tmp_path, FakeDriver(leave_process=True))
    [rec] = r.execute(plan_runs([case], ["haiku"], ["without_skill"], 1))
    assert len(rec.leftover_processes) == 1


def test_transcript_metrics(tmp_path):
    t = tmp_path / "t.jsonl"
    t.write_text(
        "\n".join(
            json.dumps(x)
            for x in [
                {"type": "system", "subtype": "init", "model": "claude-haiku-5-5"},
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {"type": "tool_use", "name": "Skill", "input": {"skill": "mockyard"}},
                            {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}},
                        ]
                    },
                },
                {
                    "type": "user",
                    "message": {
                        "content": [{"type": "tool_result", "is_error": True, "content": "x"}]
                    },
                },
                {
                    "type": "result",
                    "subtype": "success",
                    "num_turns": 4,
                    "total_cost_usd": 0.01,
                    "usage": {"input_tokens": 1, "output_tokens": 2},
                },
            ]
        )
    )
    m = metrics(t)
    assert (m.model, m.turns, m.cost_usd, m.tool_errors) == ("claude-haiku-5-5", 4, 0.01, 1)
    assert m.skills_invoked == ["mockyard"] and m.tools["Bash"] == 1 and m.total_tokens == 3


def test_the_real_cases_load():
    ids = {c.id for c in discover()}
    assert {"mock/capture-catalog", "mock/from-source-spring", "topology/hub-two-targets"} <= ids
