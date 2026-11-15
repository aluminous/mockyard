"""API descriptions as a starting point: synthesis, spec-backed suggestions, spec_fallback,
`new --openapi`, `from-spec`, and the spec as provenance."""

from __future__ import annotations

import json

import pytest
import yaml

from mockyard.mocks import MockHost, MocksClient
from mockyard.mocks import openapi as oa
from mockyard.mocks.check import check_mock
from mockyard.mocks.cli import main
from mockyard.mocks.loader import load_mock

from .conftest import write_mock

SPEC = {
    "openapi": "3.1.0",
    "info": {"title": "users", "version": "1"},
    "servers": [{"url": "https://users.internal/api"}],
    "paths": {
        "/v1/users": {
            "get": {"operationId": "listUsers", "responses": {"200": {"content": {
                "application/json": {"examples": {"one": {"$ref": "#/components/examples/L"}}}}}}},
            "post": {"operationId": "createUser", "responses": {
                "422": {"description": "bad"},
                "201": {"content": {"application/json": {
                    "schema": {"$ref": "#/components/schemas/User"}}}}}},
        },
        "/v1/users/{user-id}": {
            "get": {"operationId": "getUser", "responses": {"200": {"content": {
                "application/json": {"schema": {"$ref": "#/components/schemas/User"}}}}}},
            "delete": {"responses": {"204": {"description": "gone"}}},
        },
        "/v1/users/me": {"get": {"responses": {"200": {"content": {
            "text/plain": {"example": "me"}}}}}},
    },
    "components": {
        "examples": {"L": {"value": [{"id": "u1"}]}},
        "schemas": {
            "User": {
                "type": "object",
                "required": ["id", "role", "created", "tags", "age", "node", "kind", "active"],
                "properties": {
                    "id": {"type": "string", "format": "uuid"},
                    "role": {"type": ["string", "null"], "enum": ["admin", "dev"]},
                    "created": {"type": "string", "format": "date-time"},
                    "tags": {"type": "array", "items": {"type": "string"}, "minItems": 2},
                    "age": {"type": "integer", "minimum": 18},
                    "node": {"$ref": "#/components/schemas/Node"},
                    "kind": {"oneOf": [{"type": "null"}, {"const": "person"}]},
                    "active": {"type": "boolean"},
                    "optional": {"type": "string"},
                },
            },
            "Node": {"type": "object", "properties": {
                "name": {"type": "string", "example": "n1"},
                "child": {"$ref": "#/components/schemas/Node"}}},
        },
    },
}


def run(capsys, *argv: str) -> tuple[int, dict]:
    capsys.readouterr()
    code = main([*argv, "--json"])
    return code, json.loads(capsys.readouterr().out)


def test_find_operation_literal_wins_and_base_path_is_stripped():
    assert oa.find_operation(SPEC, "GET", "/v1/users/me").path == "/v1/users/me"
    assert oa.find_operation(SPEC, "GET", "/v1/users/u7").path == "/v1/users/{user-id}"
    assert oa.find_operation(SPEC, "GET", "/api/v1/users/u7").operation_id == "getUser"
    assert oa.find_operation(SPEC, "HEAD", "/v1/users").operation_id == "listUsers"
    assert oa.find_operation(SPEC, "PUT", "/v1/users") is None
    assert oa.find_operation(SPEC, "GET", "/v1/users/{user_id}").operation_id == "getUser"


def test_select_operations_names_the_fix():
    assert [o.label for o in oa.select_operations(SPEC, ["getUser", "POST /v1/users"])] == [
        "GET /v1/users/{user-id}", "POST /v1/users"]
    with pytest.raises(ValueError, match="no operation 'nope'.*listUsers"):
        oa.select_operations(SPEC, ["nope"])


def test_synthesis_rules():
    resp = oa.operation_response(SPEC, oa.find_operation(SPEC, "POST", "/v1/users"))
    assert (resp.status, resp.source, resp.is_json) == (201, "schema", True)
    assert resp.body == {
        "id": "00000000-0000-4000-8000-000000000000",
        "role": "admin",
        "created": "2024-01-01T00:00:00Z",
        "tags": ["string", "string"],
        "age": 18,
        "node": {"name": "n1"},
        "kind": "person",
        "active": False,
    }
    listed = oa.operation_response(SPEC, oa.find_operation(SPEC, "GET", "/v1/users"))
    assert (listed.body, listed.source) == ([{"id": "u1"}], "example")
    text = oa.operation_response(SPEC, oa.find_operation(SPEC, "GET", "/v1/users/me"))
    assert text.stub_response() == {"status": 200, "body": "me",
                                    "headers": {"Content-Type": "text/plain"}}
    gone = oa.operation_response(SPEC, oa.find_operation(SPEC, "DELETE", "/v1/users/x"))
    assert gone.stub_response() == {"status": 204}


def test_synthesis_validates_against_its_schema():
    jsonschema = pytest.importorskip("jsonschema")
    from referencing import Registry, Resource
    from referencing.jsonschema import DRAFT202012

    registry = Registry().with_resource("urn:s", Resource.from_contents(
        SPEC, default_specification=DRAFT202012))
    body = oa.operation_response(SPEC, oa.find_operation(SPEC, "GET", "/v1/users/x")).body
    validator = jsonschema.Draft202012Validator(
        {"$ref": "urn:s#/components/schemas/User"}, registry=registry)
    assert list(validator.iter_errors(body)) == []


def test_swagger_2_examples_definitions_and_schema():
    spec = {
        "swagger": "2.0", "basePath": "/api", "produces": ["application/json"],
        "paths": {"/pets/{id}": {"get": {"responses": {"200": {
            "schema": {"$ref": "#/definitions/Pet"}}}}},
                  "/pets": {"get": {"responses": {"200": {
                      "schema": {"type": "array", "items": {"$ref": "#/definitions/Pet"}},
                      "examples": {"application/json": [{"id": 9}]}}}}}},
        "definitions": {"Pet": {"type": "object", "required": ["id"],
                                "properties": {"id": {"type": "integer"},
                                               "name": {"type": "string"}}}},
    }
    one = oa.operation_response(spec, oa.find_operation(spec, "GET", "/api/pets/3"))
    assert (one.body, one.source) == ({"id": 0}, "schema")
    many = oa.operation_response(spec, oa.find_operation(spec, "GET", "/pets"))
    assert (many.body, many.source) == ([{"id": 9}], "example")


def write_spec_mock(tmp_path, *, fallback: bool, spec=None, **kw):
    folder = write_mock(tmp_path / "mocks", "users",
                        config={"openapi": "openapi.yaml", "spec_fallback": fallback}, **kw)
    (folder / "openapi.yaml").write_text(yaml.safe_dump(spec or SPEC, sort_keys=False))
    return folder


def test_spec_fallback_answers_and_records_synthesis(tmp_path):
    write_spec_mock(tmp_path, fallback=True)
    host = MockHost(tmp_path / "mocks")
    with MocksClient(app=host) as mocks:
        r = mocks.http.get("http://users/v1/users/u1")
        assert r.status_code == 200 and r.json()["role"] == "admin"
        assert r.headers["x-mockyard-synthesised"] == "GET /v1/users/{user-id} (schema)"
        r = mocks.http.head("http://users/v1/users")
        assert r.status_code == 200 and r.content == b""
        assert mocks.http.put("http://users/v1/users").status_code == 501
        [rec, _, unmatched] = mocks.service("users").requests()
        assert rec.matched_by == "spec" and rec.raw["synthesised"]["source"] == "schema"
        assert unmatched.matched_by == "none"
        info = mocks.mocks()[0]
        assert info["spec_fallback"] is True
    host.close()


def test_unmatched_suggestion_comes_from_the_spec(tmp_path):
    write_spec_mock(tmp_path, fallback=False, stubs=[
        {"method": "GET", "path": "/v1/users", "response": {"json": []}}])
    host = MockHost(tmp_path / "mocks")
    with MocksClient(app=host) as mocks:
        assert mocks.http.get("http://users/v1/users/u9").status_code == 501
        [record] = mocks.http.get("/__mocks/calls", params={"unmatched": "true"}).json()["calls"]
    host.close()
    s = record["suggestion"]
    assert s["from_spec"] == {"operation": "GET /v1/users/{user-id}", "operation_id": "getUser",
                              "status": 200, "source": "schema"}
    assert s["stub"]["path"] == "/v1/users/{user_id}"
    assert s["stub"]["response"]["json"]["created"] == "2024-01-01T00:00:00Z"
    assert '@mock.get("/v1/users/{user_id}")' in s["handler"]
    assert "def get_v1_users_user_id(request, user_id: str):" in s["handler"]
    assert "'role': 'admin'" in s["handler"] and s["handler"].rstrip().endswith(", 200")
    compile(s["handler"].replace("@mock.get", "@print"), "h", "exec")
    assert s["stub_yaml"].startswith("# from openapi.yaml: GET /v1/users/{user-id} (getUser)")


def test_spec_fallback_needs_a_readable_spec(tmp_path):
    folder = write_mock(tmp_path / "mocks", "users", config={"spec_fallback": True})
    with pytest.raises(ValueError, match="spec_fallback: true needs 'openapi'"):
        load_mock(folder)
    folder = write_spec_mock(tmp_path, fallback=True)
    (folder / "openapi.yaml").write_text("just: text\n")
    with pytest.raises(ValueError, match="not an OpenAPI 3.x or Swagger 2.0 document"):
        load_mock(folder)
    (folder / "mock.yaml").write_text("name: users\nopenapi: {path: openapi.yaml, sha: x}\n")
    with pytest.raises(ValueError, match="unknown key.*'sha'"):
        load_mock(folder)


def test_check_flags_client_calls_answered_by_synthesis(tmp_path):
    folder = write_spec_mock(tmp_path, fallback=True)
    (folder / "mock.yaml").write_text(yaml.safe_dump({
        "name": "users", "openapi": "openapi.yaml", "spec_fallback": True,
        "client_calls": [{"method": "GET", "path": "/v1/users/{id}", "source": "recorded"},
                         {"method": "PUT", "path": "/v1/users", "source": "recorded"}]}))
    report = check_mock(folder, upstream_root=tmp_path, project_root=tmp_path)
    issues = {i["code"]: i for i in report.issues}
    assert issues["spec_synthesised"]["level"] == "warning"
    assert "--operation 'getUser'" in issues["spec_synthesised"]["hint"]
    assert "PUT /v1/users" in issues["uncovered_call"]["message"]
    assert issues["spec_unstamped"]["level"] == "info"
    assert "no_provenance" not in issues


def test_new_openapi_rejects_urls_and_invalid_files(tmp_path, capsys):
    d = tmp_path / "mocks"
    code, out = run(capsys, "new", "u", "--dir", str(d), "--openapi", "https://x/openapi.json")
    assert code == 2 and "curl -fsSL -o openapi.yaml" in out["error"]
    bad = tmp_path / "bad.yaml"
    bad.write_text("paths: {}\n")
    code, out = run(capsys, "new", "u", "--dir", str(d), "--openapi", str(bad))
    assert code == 2 and "not an OpenAPI" in out["error"] and not (d / "u").exists()
    code, out = run(capsys, "new", "u", "--dir", str(d), "--openapi", str(tmp_path / "no.yaml"))
    assert code == 2 and "not found" in out["error"]
    good = tmp_path / "users.json"
    good.write_text(json.dumps(SPEC))
    code, out = run(capsys, "new", "u", "--dir", str(d), "--openapi", str(good), "--proxy",
                    "https://users.internal")
    assert code == 0 and out["files"] == ["mock.yaml", "openapi.json", "stubs.yaml"]
    config = yaml.safe_load((d / "u" / "mock.yaml").read_text())
    assert config["proxy"] == "https://users.internal" and config["description"] == (
        "users (from its API description)")
    code, result = run(capsys, "check", "u", "--dir", str(d))
    assert code == 0 and result["ok"], result


def test_from_spec_selection_skips_served_operations(tmp_path, capsys):
    write_spec_mock(tmp_path, fallback=False, stubs=[
        {"method": "GET", "path": "/v1/users", "response": {"json": [{"id": "u1"}]}}])
    d = str(tmp_path / "mocks")
    code, out = run(capsys, "from-spec", "users", "--dir", d)
    assert code == 0
    assert out["skipped"] == [{"operation": "GET /v1/users", "served_by": "GET /v1/users"}]
    assert [p["operation"] for p in out["proposals"]] == [
        "POST /v1/users", "GET /v1/users/{user-id}", "DELETE /v1/users/{user-id}",
        "GET /v1/users/me"]
    code, out = run(capsys, "from-spec", "users", "--dir", d, "--operation", "getUser",
                    "--operation", "GET /v1/users/me", "--write")
    assert code == 0 and out["write"]["added"] == 2
    text = (tmp_path / "mocks" / "users" / "stubs.yaml").read_text()
    assert "# REVIEW: placeholder values" in text
    stubs = yaml.safe_load(text)["stubs"]
    assert [s["path"] for s in stubs] == ["/v1/users", "/v1/users/{user_id}", "/v1/users/me"]
    code, out = run(capsys, "from-spec", "users", "--dir", d, "--operation", "zzz")
    assert code == 2 and "no operation 'zzz'" in out["error"]
    code, result = run(capsys, "check", "users", "--dir", d)
    assert code == 0 and result["ok"], result  # stubs validate against the spec


def test_from_spec_needs_openapi(tmp_path, capsys):
    write_mock(tmp_path / "mocks", "plain", stubs=[{"path": "/x", "response": {}}])
    code, out = run(capsys, "from-spec", "plain", "--dir", str(tmp_path / "mocks"))
    assert code == 2 and "--openapi <file>" in out["error"]


def test_stamp_covers_the_spec_copy(tmp_path, capsys):
    folder = write_spec_mock(tmp_path, fallback=True)
    d = str(tmp_path / "mocks")
    code, out = run(capsys, "stamp", "users", "--dir", d)
    assert code == 0 and out["changed"] and out["openapi"]["path"] == "openapi.yaml"
    config = yaml.safe_load((folder / "mock.yaml").read_text())
    assert config["openapi"] == {"path": "openapi.yaml", "sha256": out["openapi"]["sha256"]}
    report = check_mock(folder, upstream_root=tmp_path, project_root=tmp_path)
    assert not {"spec_stale", "spec_unstamped"} & {i["code"] for i in report.issues}
    (folder / "openapi.yaml").write_text((folder / "openapi.yaml").read_text() + "\n# edit\n")
    report = check_mock(folder, upstream_root=tmp_path, project_root=tmp_path)
    stale = next(i for i in report.issues if i["code"] == "spec_stale")
    assert stale["level"] == "warning" and "mockyard mock stamp users" in stale["hint"]
    code, out = run(capsys, "stamp", "users", "--dir", d)
    assert code == 0 and out["changed"]


MONEY = {"$ref": "#/components/schemas/Money"}


def repeated_spec(*, nullable_parent: bool = False) -> dict:
    parent = {"$ref": "#/components/schemas/Order"}  # a true cycle
    if nullable_parent:
        parent = {"allOf": [parent], "nullable": True}
    return {
        "openapi": "3.0.3",
        "info": {"title": "orders", "version": "1"},
        "paths": {"/v1/orders": {"get": {"operationId": "listOrders", "responses": {"200": {
            "content": {"application/json": {
                "schema": {"$ref": "#/components/schemas/Page"}}}}}}}},
        "components": {"schemas": {
            "Money": {"type": "object", "required": ["amount", "currency"], "properties": {
                "amount": {"type": "integer"}, "currency": {"type": "string"}}},
            "Line": {"type": "object", "required": ["price", "tax", "sub"], "properties": {
                "price": MONEY, "tax": MONEY,
                "sub": {"type": "object", "required": ["total"],
                        "properties": {"total": MONEY}}}},
            "Order": {"type": "object", "required": ["lines", "total"], "properties": {
                "lines": {"type": "array", "items": {"$ref": "#/components/schemas/Line"}},
                "total": MONEY, "parent": parent}},
            "Page": {"type": "object", "required": ["items"], "properties": {
                "items": {"type": "array", "items": {"$ref": "#/components/schemas/Order"}}}},
        }},
    }


def test_a_component_used_twice_is_synthesised_each_time_and_only_a_cycle_is_cut(tmp_path,
                                                                                  capsys):
    money = {"amount": 0, "currency": "string"}
    body = oa.synthesize(repeated_spec(), {"$ref": "#/components/schemas/Page"})
    line = {"price": money, "tax": money, "sub": {"total": money}}
    # the optional, recursive Order.parent is cut at the cycle; the repeated Money is not
    assert body == {"items": [{"lines": [line], "total": money}]}
    # from-spec writes the body as a stub, and check accepts what it generated itself
    spec_file = tmp_path / "orders.yaml"
    spec_file.write_text(yaml.safe_dump(repeated_spec(nullable_parent=True)))
    mocks = tmp_path / "mocks"
    assert main(["new", "orders", "--dir", str(mocks), "--openapi", str(spec_file)]) == 0
    assert main(["from-spec", "orders", "--dir", str(mocks), "--write"]) == 0
    stub = yaml.safe_load((mocks / "orders" / "stubs.yaml").read_text())["stubs"][0]
    assert stub["response"]["json"]["items"][0]["lines"] == [line]
    capsys.readouterr()
    report = check_mock(mocks / "orders", upstream_root=tmp_path, project_root=tmp_path)
    assert "openapi_schema" not in {i["code"] for i in report.issues}, report.issues
