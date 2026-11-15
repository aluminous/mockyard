"""Case selection by tag, grader signals, and the hidden-request options of gradelib."""

import json
import sys

import pytest
from fakes import FakeDriver, make_case
from harness import results
from harness.budget import Budget
from harness.cases import discover, load_case
from harness.cli import main
from harness.gradelib import Exchange, compare_exchange, replay
from harness.grading import GraderError, validate_signals
from harness.results import load_records, summary_markdown, write_records
from harness.resummarize import resummarize
from harness.runner import Runner, plan_runs

# ---- --tag ----------------------------------------------------------------------------------


def tagged_case(root, suite, name, tags):
    case = make_case(root, name)  # root/demo/<name>
    if suite != "demo":
        (root / suite).mkdir(exist_ok=True)
        case = case.rename(root / suite / name)
    text = (case / "prompt.md").read_text()
    (case / "prompt.md").write_text(text.replace("---\n", f"---\ntags: {tags}\n", 1))
    return case


def test_tags_select_cases_and_combine_with_suite_and_case(tmp_path):
    tagged_case(tmp_path, "demo", "old", "[mock, smoke]")
    tagged_case(tmp_path, "demo", "new", "[mock, hard]")
    tagged_case(tmp_path, "other", "untagged", "[]")
    ids = lambda **kw: [c.id for c in discover(tmp_path, **kw)]  # noqa: E731
    assert ids(tags=["smoke"]) == ["demo/old"]
    assert ids(tags=["smoke", "hard"]) == ["demo/new", "demo/old"]  # any of the tags
    assert ids(tags=["hard"], case="old") == []  # intersection with --case
    assert ids(suite="other") == ["other/untagged"] and ids(suite="other", tags=["mock"]) == []
    assert load_case(tmp_path / "demo" / "new").tags == ["mock", "hard"]


def test_tag_option_on_the_real_cases(capsys):
    assert main(["--list", "--tag", "smoke"]) == 0
    listed = capsys.readouterr().out
    assert "topology/hub-two-targets" in listed and "tags=" in listed
    assert main(["--list", "--tag", "no-such-tag,also-none"]) == 0
    assert capsys.readouterr().out == ""
    assert main(["--dry-run", "--tag", "topology", "--suite", "mock"]) == 2  # no cases match


# ---- signals ----------------------------------------------------------------------------------


def test_signals_must_be_an_object_of_scalars():
    assert validate_signals({"signals": {"up": 2, "ok": True, "x": None, "s": "a"}})["up"] == 2
    assert validate_signals({}) == {}
    for bad in ({"signals": [1]}, {"signals": {"a": [1]}}, {"signals": {"a": {"b": 1}}}):
        with pytest.raises(GraderError):
            validate_signals(bad)


def test_signals_reach_grading_runs_summary_and_survive_summarize(tmp_path, monkeypatch):
    monkeypatch.setattr(results, "SKILL_CREATOR", tmp_path / "no-skill-creator")
    out = {
        "passed": True,
        "assertions": [{"id": "a", "text": "a", "passed": True, "evidence": ""}],
        "signals": {"env_commands": 2, "used_up": True, "flavour": "x"},
    }
    case = load_case(make_case(tmp_path, grader_output=json.dumps(out)))
    skill = tmp_path / "skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: demo\ndescription: d\n---\n")
    iteration = tmp_path / "out" / "iteration-1"
    runner = Runner(
        driver=FakeDriver(),
        iteration_dir=iteration,
        skill_dir=skill,
        budget=Budget(None),
        path_value="/usr/bin:/bin",
        grader_python=sys.executable,
        log=lambda s: None,
    )
    records = runner.execute(plan_runs([case], ["haiku"], ["without_skill"], 2))
    assert records[0].signals == out["signals"]
    rdir = iteration / "demo-answer--haiku" / "without_skill" / "run-1"
    assert json.loads((rdir / "grading.json").read_text())["signals"] == out["signals"]
    assert json.loads((rdir / "run.json").read_text())["signals"] == out["signals"]
    records[1].signals = {"env_commands": 4, "used_up": False, "flavour": "y"}
    write_records(iteration, records)
    assert load_records(iteration)[1].signals["env_commands"] == 4
    md = summary_markdown(records, {"title": "t"})
    assert "## Grader signals" in md
    assert "demo/answer haiku without_skill: env_commands=3.00, flavour=x/y, used_up=0.50" in md
    resummarize(iteration, lambda s: None)
    assert "env_commands=3.00" in (iteration / "summary.md").read_text()
    assert load_records(iteration)[0].signals == out["signals"]


# ---- hidden requests: headers and per-request options ------------------------------------------


def ex(status, body, rid="r", headers=None):
    return Exchange(id=rid, status=status, body=body, headers=headers or {})


def test_replay_keeps_configured_headers_and_accepts_two_tuple_senders():
    spec = {"requests": [{"id": "a", "path": "/a"}]}

    def send3(method, path, headers, body):
        return 429, {"e": 1}, {"Retry-After": "5", "Content-Type": "application/json", "X-A": "1"}

    [e] = replay(send3, spec)
    assert e.headers == {"retry-after": "5", "content-type": "application/json"}
    [e] = replay(send3, {**spec, "keep_headers": ["x-a"]})
    assert e.headers == {"x-a": "1"}
    [e] = replay(lambda *a: (200, {}), spec)
    assert e.headers == {} and e.status == 200


def test_ignore_leaves_paths_out_of_the_shape_comparison():
    golden = {"status": 200, "body": {"items": [{"id": 1, "updatedAt": "t"}], "etag": "x"}}
    actual = ex(200, {"items": [{"id": 2}]})
    assert not compare_exchange({}, golden, actual)[0]
    ok, evidence = compare_exchange({"ignore": ["$.items[*].updatedAt", "$.etag"]}, golden, actual)
    assert ok, evidence


def test_same_as_compares_with_an_earlier_response_of_the_replay():
    created = ex(201, {"id": "o-7"}, "create-order")
    golden = {"status": 200, "body": {"id": "o-1"}}
    spec = {"same_as": {"$.id": "create-order:$.id"}}
    assert compare_exchange(spec, golden, ex(200, {"id": "o-7"}), {"create-order": created})[0]
    ok, evidence = compare_exchange(spec, golden, ex(200, {"id": "o-8"}), {"create-order": created})
    assert not ok and "create-order:$.id is 'o-7'" in evidence
    ok, evidence = compare_exchange(spec, golden, ex(200, {"id": "o-7"}), {})
    assert not ok and "no earlier response" in evidence


def test_accept_status_passes_an_alternative_without_shape_comparison():
    golden = {"status": 404, "body": {"code": "NOT_FOUND", "message": "m"}}
    spec = {"accept_status": [501]}
    ok, evidence = compare_exchange(spec, golden, ex(501, "not recorded"))
    assert ok and evidence.startswith("accepted 501")
    assert compare_exchange(spec, golden, ex(404, {"code": "NOT_FOUND", "message": "m"}))[0]
    assert not compare_exchange(spec, golden, ex(404, {"other": 1}))[0]  # golden status: full
    assert not compare_exchange(spec, golden, ex(200, {}))[0]


def test_not_2xx_passes_any_non_2xx_answer():
    golden = {"status": 404, "body": {"code": "X"}}
    assert compare_exchange({"not_2xx": True}, golden, ex(422, "nope"))[0]
    assert compare_exchange({"not_2xx": True}, golden, ex(501, {}))[0]
    ok, evidence = compare_exchange({"not_2xx": True}, golden, ex(200, {"code": "X"}))
    assert not ok and "2xx where" in evidence


def test_headers_compare_and_old_goldens_without_headers():
    golden = {"status": 429, "headers": {"retry-after": "5"}, "body": {}}
    spec = {"headers_compare": ["Retry-After"]}
    assert compare_exchange(spec, golden, ex(429, {}, headers={"retry-after": "5"}))[0]
    ok, evidence = compare_exchange(spec, golden, ex(429, {}, headers={}))
    assert not ok and "header retry-after: None, service '5'" in evidence
    old = {"status": 429, "body": {}}  # recorded before headers were kept
    ok, evidence = compare_exchange(spec, old, ex(429, {}))
    assert ok and "golden has no headers" in evidence
