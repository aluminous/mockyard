"""Truth checks golden.json cannot hold: run the real FastAPI service and check the response
headers and the `same_id_as` / `new_id_from` expectations of hidden/requests.yaml against it,
with the grader's own helpers. `uv run pytest evals/mock/from-source-error-paths -q` (needs uv
and its cache or network for fastapi; about 5 s)."""

import importlib.util
from pathlib import Path

import httpx
from harness.cases import load_case
from harness.gradelib import Exchange, json_path, load_requests, substitute
from harness.services import golden_service, running

HERE = Path(__file__).resolve().parent


def _grader():
    spec = importlib.util.spec_from_file_location("error_paths_grade", HERE / "grade.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_real_service_meets_the_header_and_same_id_as_expectations():
    grade = _grader()
    case = load_case(HERE)
    spec = load_requests(HERE / "hidden" / "requests.yaml")
    saved: dict[str, str] = {}
    answered: dict[str, Exchange] = {}
    checked = 0
    with running(golden_service(case), port=18494) as url, httpx.Client(base_url=url) as client:
        for req in spec["requests"]:
            headers = {**spec.get("headers", {}), **req.get("headers", {})}
            resp = client.request(
                req.get("method", "GET"),
                substitute(req["path"], saved),
                headers=headers,
                json=substitute(req.get("json"), saved),
            )
            ex = Exchange(req["id"], resp.status_code, resp.json())
            answered[ex.id] = ex
            for key, jp in (req.get("save") or {}).items():
                saved[key] = str(json_path(ex.body, jp))
            assert grade.header_problems(req, dict(resp.headers)) == [], req["id"]
            if req.get("headers_expected"):
                checked += 1
            same = req.get("same_id_as")
            if same:
                first = json_path(answered[same["request"]].body, same["path"])
                assert json_path(ex.body, same["path"]) == first, req["id"]
                checked += 1
            other = req.get("new_id_from")
            if other:
                first = json_path(answered[other["request"]].body, other["path"])
                assert json_path(ex.body, other["path"]) != first, req["id"]
                checked += 1
    assert checked >= 3


def test_header_problems_rejects_a_missing_or_non_numeric_retry_after():
    grade = _grader()
    req = {"headers_expected": {"Retry-After": "seconds"}}
    assert grade.header_problems(req, {"retry-after": "42"}) == []
    assert grade.header_problems(req, {}) == ["no Retry-After header"]
    assert grade.header_problems(req, {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}) != []
