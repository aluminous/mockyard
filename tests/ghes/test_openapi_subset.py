"""The committed OpenAPI subset is in sync with the route registry; the validator is sound."""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import httpx
import pytest

from mockyard.ghes.rest import build_registry, implemented_operations

from .openapi import ROOT, SUBSET, convert, subset, validate

SCRIPT = ROOT / "scripts" / "ghes_openapi_subset.py"


def load_script():  # noqa: ANN201
    spec = importlib.util.spec_from_file_location("ghes_openapi_subset", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_subset_matches_registry() -> None:
    implemented = [list(t) for t in implemented_operations()]
    assert subset()["x-mockyard"]["implemented"] == implemented, (
        "fixtures/ghes/3.16/openapi-subset.json is stale: run "
        "`uv run python scripts/ghes_openapi_subset.py`"
    )
    for method, path, oid in implemented:
        assert subset()["paths"][path][method.lower()]["operationId"] == oid


def test_subset_regenerates_identically_when_spec_present() -> None:
    script = load_script()
    if not Path(script.SPEC_PATH).exists():
        pytest.skip("pinned description not downloaded (scripts/ghes_openapi_subset.py --download)")
    assert script.main(["--check"]) == 0


def test_operation_index_source_matches_subset() -> None:
    script = load_script()
    index = json.loads(Path(script.INDEX_PATH).read_text())
    assert index["source"] == subset()["x-mockyard"]["source"]
    assert index["source"]["commit"] == script.COMMIT and index["source"]["sha256"] == script.SHA256
    assert len(index["operations"]) > 900


def test_every_operation_is_exercised_by_rest_tests() -> None:
    text = "".join(p.read_text() for p in sorted(Path(__file__).parent.glob("test_*.py")))
    used = set(re.findall(r'"([a-z-]+/[a-z-]+)"', text))
    missing = {oid for _, _, oid in implemented_operations()} - used
    assert not missing, f"operations without a validated test: {sorted(missing)}"


def test_registry_rejects_unknown_operation() -> None:
    from mockyard.ghes.rest.registry import Registry, Route

    async def handler(ctx):  # noqa: ANN001, ANN202
        raise AssertionError

    with pytest.raises(ValueError, match="not repos/nope"):
        Registry([Route("GET", "/repos/{owner}/{repo}", "repos/nope", handler)])
    reg = build_registry()
    assert reg.match("GET", "/repos/o/r/git/ref/heads/a/b").params["ref"] == "heads/a/b"
    rename = reg.match("POST", "/repos/o/r/branches/x/y/rename")
    assert rename.route is None and rename.params["branch"] == "x/y"
    assert reg.match("GET", "/repos/o/r/branches/x/y/protection").params["branch"] == "x/y"


def _check(schema: dict, value: object) -> bool:
    from jsonschema import Draft4Validator

    return Draft4Validator(convert(schema)).is_valid(value)


def test_nullable_conversion() -> None:
    assert _check({"type": "string", "nullable": True}, None)
    assert not _check({"type": "string"}, None)
    assert _check({"type": "string", "enum": ["a"], "nullable": True}, None)
    assert not _check({"type": "string", "enum": ["a"], "nullable": True}, "b")
    one = {"nullable": True, "oneOf": [{"type": "integer"}, {"type": "string"}]}
    assert _check(one, None) and _check(one, 1) and not _check(one, 1.5)


def test_validator_catches_a_bad_response() -> None:
    req = httpx.Request("GET", "http://x/api/v3/meta")
    good = httpx.Response(200, json={"verifiable_password_authentication": True}, request=req)
    validate(good, "meta/get")
    bad = httpx.Response(200, json={"installed_version": 3}, request=req)
    with pytest.raises(AssertionError, match="verifiable_password_authentication"):
        validate(bad, "meta/get")
    assert SUBSET.stat().st_size < 700_000


def test_webhook_validator_catches_a_bad_payload() -> None:
    from .openapi import validate_webhook

    headers = {p["name"]: "x" for p in subset()["x-webhooks"]["ping"]["parameters"]}
    validate_webhook("ping", {"zen": "z", "hook_id": 1}, headers)
    with pytest.raises(AssertionError, match="hook_id"):
        validate_webhook("ping", {"hook_id": "one"}, headers)
    with pytest.raises(AssertionError, match="headers missing"):
        validate_webhook("ping", {}, {})
    with pytest.raises(AssertionError, match="ref"):
        validate_webhook("delete", {"ref_type": "branch"}, headers)
