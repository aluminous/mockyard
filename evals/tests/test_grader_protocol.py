import json

import pytest
from fakes import make_case
from harness.cases import load_case
from harness.grading import GraderError, run_grader, validate
from harness.workspace import create_workspace, remove_workspace, run_scaffold


def test_validate_accepts_the_protocol():
    data = {
        "passed": False,
        "assertions": [
            {"text": "a", "passed": True, "evidence": "e"},
            {"id": "b", "text": "b", "passed": False, "evidence": ""},
        ],
    }
    assert len(validate(data)) == 2


@pytest.mark.parametrize(
    "data",
    [
        {"assertions": [{"text": "a", "passed": True}]},  # no passed
        {"passed": True, "assertions": []},  # empty
        {"passed": True, "assertions": [{"text": "a", "passed": "yes"}]},  # not a bool
        {"passed": True, "assertions": [{"text": "a", "passed": False}]},  # inconsistent
    ],
)
def test_validate_rejects_bad_output(data):
    with pytest.raises(GraderError):
        validate(data)


def test_grader_reads_only_the_workspace(tmp_path, python=None):
    import sys

    case = load_case(make_case(tmp_path))
    ws = create_workspace("g")
    try:
        run_scaffold(case, ws)
        v = run_grader(case, ws.work, None, sys.executable)
        assert not v.passed and v.failed_ids == ["answer"] and v.error is None
        (ws.work / "app" / "answer.txt").write_text("42\n")
        v = run_grader(case, ws.work, None, sys.executable)
        assert v.passed and [a["id"] for a in v.assertions] == ["answer", "readme"]
    finally:
        remove_workspace(ws)


def test_a_grader_that_breaks_the_protocol_is_an_error(tmp_path):
    import sys

    case = load_case(
        make_case(tmp_path, grader_output=json.dumps({"passed": True, "assertions": []}))
    )
    ws = create_workspace("bad")
    try:
        v = run_grader(case, ws.work, None, sys.executable)
        assert not v.passed and "protocol" in v.error
    finally:
        remove_workspace(ws)
