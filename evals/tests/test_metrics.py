import json

from fakes import FakeDriver, make_case
from harness import results
from harness.budget import Budget
from harness.cases import load_case
from harness.cli import main
from harness.paths import portable_here
from harness.results import load_records, summary_markdown, write_benchmark, write_records
from harness.resummarize import resummarize
from harness.runner import Runner, plan_runs
from harness.transcript import metrics


def two_result_transcript() -> list[dict]:
    """A run whose backgrounded `mock run` ended after the main result: Claude Code then
    handles the task-notification as another query and emits a second result event."""
    return [
        {"type": "system", "subtype": "init", "model": "claude-haiku-5-5"},
        {
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {}}]},
        },
        {
            "type": "result",
            "subtype": "success",
            "num_turns": 31,
            "result": "All done: the mock is in mocks/fulfillment.",
            "total_cost_usd": 0.05,
            "duration_ms": 170000,
            "usage": {"input_tokens": 100, "output_tokens": 900, "cache_read_input_tokens": 9000},
            "permission_denials": [{"tool_use_id": "a"}],
        },
        {
            "type": "result",
            "subtype": "success",
            "num_turns": 1,
            "result": "",
            "total_cost_usd": 0.06,
            "duration_ms": 175000,
            "usage": {"input_tokens": 10, "output_tokens": 20, "cache_read_input_tokens": 500},
            "permission_denials": [{"tool_use_id": "a"}],
        },
    ]


def write_jsonl(path, events):
    path.write_text("\n".join(json.dumps(e) for e in events) + "\n")


def test_two_result_events_are_combined(tmp_path):
    t = tmp_path / "t.jsonl"
    write_jsonl(t, two_result_transcript())
    m = metrics(t)
    assert m.result_events == 2
    assert m.turns == 32  # summed, not the last result's 1
    assert m.usage == {
        "input_tokens": 110,
        "output_tokens": 920,
        "cache_read_input_tokens": 9500,
    }
    assert m.total_tokens == 10530
    assert m.cost_usd == 0.06 and m.duration_ms == 175000  # cumulative: the last result
    assert m.final_text == "All done: the mock is in mocks/fulfillment."  # last non-empty
    assert m.result_subtype == "success" and m.permission_denials == 1


def test_a_turn_limit_before_a_late_notification_still_counts(tmp_path):
    events = two_result_transcript()
    events[2]["subtype"] = "error_max_turns"
    t = tmp_path / "t.jsonl"
    write_jsonl(t, events)
    assert metrics(t).result_subtype == "error_max_turns"


def test_summary_notes_runs_with_several_results():
    rec = results.RunRecord(
        case="c", case_slug="c", model="haiku", model_id="m", arm="with_skill",
        run_number=3, run_dir="x", turns=32, result_events=2,
    )  # fmt: skip
    md = summary_markdown([rec], {"title": "t"})
    assert "more than one `result` event" in md and "c haiku with_skill #3: 2 result events" in md


def stored_pass(tmp_path):
    """A results folder written by the runner (fake driver), then one transcript replaced by
    a two-result one while its stored metrics keep what the old parser recorded (1 turn)."""
    skill = tmp_path / "skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: demo\ndescription: d\n---\nbody\n")
    out = tmp_path / "results" / "2026-11-14-pass"
    iteration = out / "iteration-1"
    runner = Runner(
        driver=FakeDriver(),
        iteration_dir=iteration,
        skill_dir=skill,
        budget=Budget(None),
        path_value="/usr/bin:/bin",
        grader_python=__import__("sys").executable,
        log=lambda s: None,
    )
    case = load_case(make_case(tmp_path))
    records = runner.execute(plan_runs([case], ["haiku"], ["with_skill", "without_skill"], 1))
    first = records[0]
    write_jsonl(__import__("pathlib").Path(first.run_dir) / "transcript.jsonl",
                two_result_transcript())  # fmt: skip
    first.turns, first.tokens = 1, 530
    write_records(iteration, records)
    header = {"title": "pass iteration 1", "driver": "claude-code (2.1.325)", "budget": "1 of 2"}
    (iteration / "summary.md").write_text(summary_markdown(records, header))
    write_benchmark(iteration, records, "mockyard")
    return out, iteration, first


def test_summarize_recomputes_metrics_from_stored_transcripts(tmp_path, monkeypatch):
    monkeypatch.setattr(results, "SKILL_CREATOR", tmp_path / "no-skill-creator")
    out, iteration, first = stored_pass(tmp_path)
    log: list[str] = []
    assert resummarize(out, log.append) == 1
    assert any("turns 1 -> 32" in line and "tokens 530 -> 10530" in line for line in log)

    rec = next(r for r in load_records(iteration) if r.arm == first.arm)
    assert (rec.turns, rec.tokens, rec.result_events) == (32, 10530, 2)
    assert rec.passed  # not re-graded
    rdir = iteration / "demo-answer--haiku" / first.arm / "run-1"
    run = json.loads((rdir / "run.json").read_text())
    assert (run["turns"], run["result_events"], run["cost_usd"]) == (32, 2, 0.06)
    grading = json.loads((rdir / "grading.json").read_text())
    assert grading["execution_metrics"]["total_steps"] == 32
    assert grading["execution_metrics"]["result_events"] == 2
    assert grading["summary"]["passed"] == 2
    assert json.loads((rdir / "timing.json").read_text())["total_tokens"] == 10530
    md = (iteration / "summary.md").read_text()
    assert "- driver: claude-code (2.1.325)" in md and "- budget: 1 of 2" in md  # header kept
    assert "2 result events, 32 turns" in md and "--summarize" in md
    bench = json.loads((iteration / "benchmark.json").read_text())
    assert 10530 in [r["result"]["tokens"] for r in bench["runs"]]

    # idempotent: a second pass changes nothing, byte for byte
    snapshot = {p: p.read_bytes() for p in iteration.rglob("*") if p.is_file()}
    log.clear()
    assert resummarize(iteration, log.append) == 0  # an iteration folder works too
    assert {p: p.read_bytes() for p in iteration.rglob("*") if p.is_file()} == snapshot


def test_summarize_cli_refuses_a_folder_without_runs(tmp_path, capsys):
    assert main(["--summarize", str(tmp_path)]) == 2
    assert "no runs.jsonl" in capsys.readouterr().err


def test_summarize_a_moved_pass_never_reads_the_old_location(tmp_path, monkeypatch):
    monkeypatch.setattr(results, "SKILL_CREATOR", tmp_path / "no-skill-creator")
    out, _, _ = stored_pass(tmp_path)
    moved = tmp_path / "elsewhere" / out.name
    moved.parent.mkdir()
    out.rename(moved)
    resummarize(moved, lambda s: None)
    records = load_records(moved / "iteration-1")
    assert all(r.run_dir.startswith(portable_here(str(moved)) + "/") for r in records)
    assert (records[0].turns, records[0].result_events) == (32, 2)
