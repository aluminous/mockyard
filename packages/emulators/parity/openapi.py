"""Validate emulator responses against the committed GHES 3.16 OpenAPI subset.

The description is OpenAPI 3.0.3: ``nullable: true`` is not JSON Schema. It is converted by
wrapping the schema: ``{"anyOf": [<schema without nullable>, {"type": "null"}]}``, which also
covers ``nullable`` next to ``oneOf``/``allOf``/``enum``. Schemas are then checked with
``Draft4Validator`` (OAS 3.0's schema object is a draft-4/5 dialect).
"""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path
from typing import Any

import httpx
from jsonschema import Draft4Validator

ROOT = Path(__file__).resolve().parents[3]  # the repository: fixtures/, docs/FIDELITY.md
SUBSET = ROOT / "fixtures" / "ghes" / "3.16" / "openapi-subset.json"

# Known upstream schema errors, waived explicitly. Each entry names the operation and status;
# the waiver is applied narrowly (``oneOf-as-anyOf``: the response's top-level ``oneOf`` is
# checked as ``anyOf``), never by skipping validation.
WAIVERS: dict[tuple[str, str], str] = {
    # oneOf [basic-error, repository-rule-violation-error]: neither schema has required
    # properties, so every error body matches both and ``oneOf`` can never pass.
    ("repos/create-or-update-file-contents", "409"): "oneOf-as-anyOf",
    # oneOf [validation-error, repository-rule-violation-error]: a validation-error body also
    # matches repository-rule-violation-error (no required properties), same problem.
    ("git/create-blob", "422"): "oneOf-as-anyOf",
    # pull-request-simple types a label's description as a plain string, while `label`,
    # `pull-request` and `issue` make it nullable (a label without description has null).
    ("pulls/list", "200"): "label-description-nullable",
    ("repos/list-pull-requests-associated-with-commit", "200"): "label-description-nullable",
}


def _label_description_nullable(comps: dict[str, Any]) -> dict[str, Any]:
    import copy

    comps = copy.deepcopy(comps)
    items = comps["schemas"]["pull-request-simple"]["properties"]["labels"]["items"]
    items["properties"]["description"] = {"anyOf": [{"type": "string"}, {"type": "null"}]}
    return comps


@cache
def subset() -> dict[str, Any]:
    return json.loads(SUBSET.read_text())


def convert(node: Any) -> Any:
    if isinstance(node, dict):
        out = {k: convert(v) for k, v in node.items() if k != "nullable"}
        if node.get("nullable") is True:
            return {"anyOf": [out, {"type": "null"}]}
        return out
    if isinstance(node, list):
        return [convert(v) for v in node]
    return node


@cache
def components() -> dict[str, Any]:
    return convert(subset()["components"])


@cache
def operations() -> dict[str, tuple[str, str, dict[str, Any]]]:
    out = {}
    for path, item in subset()["paths"].items():
        for method, op in item.items():
            out[op["operationId"]] = (method.upper(), path, op)
    return out


def _resolve(node: dict[str, Any]) -> dict[str, Any]:
    while "$ref" in node:
        _, _, kind, name = node["$ref"].split("/", 3)
        node = subset()["components"][kind][name]
    return node


def response_schema(operation_id: str, status: int, media: str) -> dict[str, Any] | None:
    _, _, op = operations()[operation_id]
    responses = op["responses"]
    if str(status) not in responses:
        raise AssertionError(f"{operation_id}: status {status} is not documented")
    resp = _resolve(responses[str(status)])
    content = resp.get("content") or {}
    if not content:
        return None
    if media not in content:
        raise AssertionError(f"{operation_id} {status}: media {media} not in {list(content)}")
    return content[media]["schema"]


SEEN: set[tuple[str, int]] = set()


def validate(resp: httpx.Response, operation_id: str, *, media: str | None = None) -> Any:
    """Assert ``resp`` matches the description for ``operation_id``; return its JSON."""
    SEEN.add((operation_id, resp.status_code))
    if resp.status_code in (204, 304):
        response_schema(operation_id, resp.status_code, "application/json")
        return None
    ctype = resp.headers.get("content-type", "").split(";")[0]
    assert ctype == "application/json", f"{operation_id}: content-type {ctype}"
    body = resp.json()
    schema = response_schema(operation_id, resp.status_code, media or "application/json")
    if schema is None:
        return body
    converted = convert(schema)
    if WAIVERS.get((operation_id, str(resp.status_code))) == "oneOf-as-anyOf":
        converted = {("anyOf" if k == "oneOf" else k): v for k, v in converted.items()}
    comps = components()
    if WAIVERS.get((operation_id, str(resp.status_code))) == "label-description-nullable":
        comps = _label_description_nullable(comps)
    root = {"allOf": [converted], "components": comps}
    validator = Draft4Validator(root, format_checker=Draft4Validator.FORMAT_CHECKER)
    errors = sorted(validator.iter_errors(body), key=lambda e: list(e.path))
    if errors:
        lines = [f"{'/'.join(map(str, e.absolute_path))}: {e.message[:300]}" for e in errors[:10]]
        raise AssertionError(f"{operation_id} {resp.status_code}:\n" + "\n".join(lines))
    return body


def validate_error(resp: httpx.Response, operation_id: str) -> Any:
    """For an error status the description does not list for ``operation_id`` (GitHub sends
    e.g. 401 on every write without credentials): the body must still be a ``basic-error``."""
    _, _, op = operations()[operation_id]
    assert str(resp.status_code) not in op["responses"], "documented: use validate()"
    assert resp.status_code >= 400
    body = resp.json()
    root = {"$ref": "#/components/schemas/basic-error", "components": components()}
    errors = list(Draft4Validator(root).iter_errors(body))
    assert not errors, errors
    assert set(body) <= {"message", "documentation_url", "status", "errors"}
    return body


# Known upstream inconsistencies in webhook schemas, waived for one JSON path each.
WEBHOOK_WAIVERS: dict[tuple[str, str], str] = {
    # The check_suite webhook schemas inline `app.owner` as a User (login and id required),
    # while the REST `integration` schema allows an enterprise owner (oneOf simple-user,
    # enterprise). Payloads for enterprise-owned apps carry the enterprise object there.
    ("check-suite-*", "check_suite/app/owner"): "enterprise-owned app",
    ("check-run-*", "check_run/check_suite/app/owner"): "enterprise-owned app",
}


def _waived(key: str, path: str) -> bool:
    from fnmatch import fnmatch

    return any(fnmatch(key, k) and path.startswith(p) for k, p in WEBHOOK_WAIVERS)


def validate_webhook(key: str, payload: Any, headers: dict[str, str]) -> None:
    """Validate a delivered payload against ``x-webhooks[key]`` (e.g. ``pull-request-opened``)
    and check that every header parameter the description lists was sent."""
    hook = subset()["x-webhooks"][key]
    lowered = {k.lower() for k in headers}
    missing = [p["name"] for p in hook["parameters"] if p["name"].lower() not in lowered]
    assert not missing, f"{key}: headers missing {missing}"
    schema = hook["requestBody"]["content"]["application/json"]["schema"]
    root = {"allOf": [convert(schema)], "components": components()}
    validator = Draft4Validator(root, format_checker=Draft4Validator.FORMAT_CHECKER)
    errors = sorted(validator.iter_errors(payload), key=lambda e: list(e.path))
    errors = [e for e in errors if not _waived(key, "/".join(map(str, e.absolute_path)))]
    if errors:
        lines = [f"{'/'.join(map(str, e.absolute_path))}: {e.message[:300]}" for e in errors[:12]]
        raise AssertionError(f"webhook {key}:\n" + "\n".join(lines))
