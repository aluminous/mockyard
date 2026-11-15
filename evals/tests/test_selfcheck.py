"""The grader self-check of every real case, as a test (no agent; uses this repo's mockyard)."""

import json
import sys

import pytest
from harness.cases import discover
from harness.gradelib import compare_shape, load_requests
from harness.selfcheck import check_case
from harness.services import make_golden

CASES = [c for c in discover() if not c.is_live]  # live: `run.py --self-check --live`


@pytest.mark.parametrize("case", CASES, ids=[c.id for c in CASES])
def test_grader_passes_the_reference_and_fails_each_wrong_variant(case):
    results = check_case(case, sys.executable)
    assert [r for r in results if not r.ok] == []
    assert sum(r.label.startswith("wrong/") for r in results) >= 2


@pytest.mark.parametrize(
    "case", [c for c in CASES if (c.path / "hidden" / "requests.yaml").exists()], ids=lambda c: c.id
)
def test_golden_responses_still_match_the_fixture_service(case, tmp_path):
    """Re-run the real fixture service: statuses, shapes and checked values must be unchanged."""
    fresh = json.loads(make_golden(case, out=tmp_path / "golden.json").read_text())["exchanges"]
    committed = json.loads((case.path / "hidden" / "golden.json").read_text())["exchanges"]
    spec = {r["id"]: r for r in load_requests(case.path / "hidden" / "requests.yaml")["requests"]}
    assert [e["id"] for e in fresh] == [e["id"] for e in committed]
    for new, old in zip(fresh, committed, strict=True):
        assert new["status"] == old["status"], new["id"]
        ignore = list(spec[new["id"]].get("ignore") or [])
        assert compare_shape(old["body"], new["body"], ignore=ignore).errors == [], new["id"]
        assert compare_shape(new["body"], old["body"], ignore=ignore).errors == [], new["id"]
        for jp in spec[new["id"]].get("values", []):
            from harness.gradelib import json_path

            assert json_path(new["body"], jp) == json_path(old["body"], jp), (new["id"], jp)
