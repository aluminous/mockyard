import json
from pathlib import Path

from harness import results
from harness.cases import REPO_ROOT
from harness.paths import portable, portable_here
from harness.results import RunRecord, load_records, write_benchmark, write_records, write_summary

REPO = Path("/home/dana/src/mockyard")
HOME = Path("/home/dana")
TMP = [Path("/private/var/folders/ab/xyz/T")]


def p(text: str) -> str:
    return portable(text, repo=REPO, home=HOME, tmp=TMP)


def test_repo_temp_and_home_prefixes():
    assert p("/home/dana/src/mockyard/skills/mockyard") == "skills/mockyard"
    assert p("/home/dana/src/mockyard") == "."
    assert p("/home/dana/.cache/venv-1") == "~/.cache/venv-1"
    assert p("/home/dana") == "~"
    assert p("/private/var/folders/ab/xyz/T/mockyard-eval-1/work") == "$TMPDIR/mockyard-eval-1/work"
    assert p("/var/folders/ab/xyz/T/mockyard-eval-1/work") == "$TMPDIR/mockyard-eval-1/work"


def test_only_whole_path_prefixes():
    assert p("/home/danaX/x") == "/home/danaX/x"
    assert p("/home/dana/src/mockyard-other/x") == "~/src/mockyard-other/x"
    assert p("/x/home/dana/y") == "/x/home/dana/y"
    assert p("see '/home/dana/a' and (/home/dana/b)") == "see '~/a' and (~/b)"
    assert p("/etc/hosts") == "/etc/hosts"


def test_longest_prefix_wins_when_temp_is_under_home():
    out = portable("/home/dana/tmp/x /home/dana/y", repo=REPO, home=HOME, tmp=[HOME / "tmp"])
    assert out == "$TMPDIR/x ~/y"


def test_json_text_stays_valid_and_rewrite_is_idempotent():
    data = {
        "run_dir": "/home/dana/src/mockyard/evals/results/p/iteration-1/c--haiku/with_skill/run-1",
        "evidence": "wrote\n/private/var/folders/ab/xyz/T/mockyard-eval-9/work/a.yaml\t'ok'",
        "skill": {"dir": "/home/dana/src/mockyard/skills/mockyard"},
    }
    once = p(json.dumps(data))
    assert json.loads(once) == {
        "run_dir": "evals/results/p/iteration-1/c--haiku/with_skill/run-1",
        "evidence": "wrote\n$TMPDIR/mockyard-eval-9/work/a.yaml\t'ok'",
        "skill": {"dir": "skills/mockyard"},
    }
    assert p(once) == once


def test_written_result_files_hold_no_machine_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(results, "SKILL_CREATOR", tmp_path / "no-skill-creator")
    iteration = tmp_path / "pass" / "iteration-1"
    rdir = iteration / "c--haiku" / "with_skill" / "run-1"
    rdir.mkdir(parents=True)
    evidence = f"read {Path.home() / '.cache' / 'x'} and {tmp_path / 'work' / 'a.yaml'}"
    (rdir / "grading.json").write_text(json.dumps({
        "summary": {"pass_rate": 1.0, "passed": 1, "failed": 0, "total": 1},
        "expectations": [{"text": "t", "passed": True, "evidence": evidence, "id": "t"}],
    }))
    skill = REPO_ROOT / "skills" / "mockyard"
    record = RunRecord(case="s/c", case_slug="c", model="haiku", model_id="m", arm="with_skill",
                       run_number=1, run_dir=str(rdir), passed=True, assertions_passed=1,
                       assertions_total=1,
                       skill={"dir": str(skill), "sha256": "0", "stand_in": False})
    write_records(iteration, [record])
    write_summary(iteration, [record], {"title": "t", "skill": str(skill),
                                        "venv": str(Path.home() / ".cache" / "venv")})
    write_benchmark(iteration, [record], "mockyard")
    assert record.run_dir == str(rdir)  # the in-memory value stays absolute

    home, tmp = str(Path.home()), str(tmp_path)
    for name in ("runs.jsonl", "summary.md", "benchmark.json"):
        text = (iteration / name).read_text()
        assert home not in text and tmp not in text and "/private/" not in text, name
    (stored,) = load_records(iteration)
    assert stored.run_dir == portable_here(str(rdir))
    assert stored.run_dir.startswith("$TMPDIR/")
    assert stored.skill["dir"] == "skills/mockyard"
    assert "- skill: skills/mockyard" in (iteration / "summary.md").read_text()
    bench = json.loads((iteration / "benchmark.json").read_text())
    # built from the run folder, which is found from the stored (portable) record
    stored_evidence = bench["runs"][0]["expectations"][0]["evidence"]
    assert stored_evidence == portable_here(evidence)
    assert stored_evidence.startswith("read ~/.cache/x and $TMPDIR/")
