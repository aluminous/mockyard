from __future__ import annotations

import pytest
import yaml

from mockyard.mocks.check import check_mock, openapi30_to_jsonschema

from .conftest import write_mock

pytest.importorskip("jsonschema")

MOCK = """
from mockyard.mocks import Mock
mock = Mock("users")

@mock.get("/v1/users/{user_id}")
def get_user(request, user_id: str):
    return {"id": user_id, "email": None, "role": None, "manager": None, "age": 0}
"""

TEST = """
def test_get(client):
    assert client.get("/v1/users/u1").status_code == 200
"""


def spec(version: str) -> dict:
    age = {"type": "integer", "minimum": 0}
    if version.startswith("3.0"):
        age["exclusiveMinimum"] = False  # 3.0 boolean form
    return {
        "openapi": version,
        "info": {"title": "users", "version": "1"},
        "paths": {"/v1/users/{id}": {"get": {"responses": {"200": {"content": {
            "application/json": {
                "schema": {"$ref": "#/components/schemas/User"},
                "example": {"id": "u1", "nullable": True},
            }}}}}}},
        "components": {"schemas": {
            "Ref": {"type": "object"},
            "User": {
                "type": "object",
                "required": ["id", "email", "role", "manager", "age"],
                "properties": {
                    "id": {"type": "string", "example": "u1"},
                    "email": {"type": "string", "nullable": True},
                    "role": {"type": "string", "enum": ["admin", "dev"], "nullable": True},
                    "manager": {"allOf": [{"$ref": "#/components/schemas/Ref"}],
                                "nullable": True},
                    "age": age,
                    "nullable": {"type": "string"},  # a property called "nullable"
                },
            },
        }},
    }


def run(tmp_path, version: str) -> list[dict]:
    folder = write_mock(tmp_path / "mocks", "users", MOCK,
                        config={"openapi": "openapi.yaml"}, files={"test_mock.py": TEST})
    (folder / "openapi.yaml").write_text(yaml.safe_dump(spec(version)))
    report = check_mock(folder, upstream_root=tmp_path, project_root=tmp_path)
    assert report.tests["passed"] == 1
    return [i for i in report.issues if i["code"].startswith("openapi")]


def test_openapi_30_nullable_accepts_null(tmp_path):
    assert run(tmp_path, "3.0.3") == []


def test_openapi_31_keeps_json_schema_semantics(tmp_path):
    issues = run(tmp_path, "3.1.0")
    assert [i["code"] for i in issues] == ["openapi_schema"]
    assert "None is not of type 'string'" in issues[0]["message"]


def test_conversion_details():
    out = openapi30_to_jsonschema({
        "type": "object",
        "properties": {
            "a": {"type": "string", "nullable": True},
            "b": {"type": "string", "enum": ["x"], "nullable": True},
            "c": {"$ref": "#/x", "nullable": True},
            "d": {"type": "number", "minimum": 1, "exclusiveMinimum": True},
            "e": {"type": "number", "maximum": 9, "exclusiveMaximum": False},
            "nullable": {"type": "string"},
        },
        "example": {"a": None, "nullable": True},
        "x-vendor": {"nullable": True},
    })
    props = out["properties"]
    assert props["a"] == {"type": ["string", "null"]}
    assert props["b"] == {"type": ["string", "null"], "enum": ["x", None]}
    assert props["c"] == {"anyOf": [{"$ref": "#/x"}, {"type": "null"}]}
    assert props["d"] == {"type": "number", "exclusiveMinimum": 1}
    assert props["e"] == {"type": "number", "maximum": 9}
    assert props["nullable"] == {"type": "string"}
    assert out["example"] == {"a": None, "nullable": True}
    assert out["x-vendor"] == {"nullable": True}


def swagger2(email_nullable: bool) -> dict:
    return {
        "swagger": "2.0",
        "basePath": "/",
        "paths": {"/v1/users/{id}": {"get": {"responses": {"200": {
            "schema": {"$ref": "#/definitions/User"}}}}}},
        "definitions": {"User": {
            "type": "object",
            "required": ["id", "email", "age"],
            "properties": {
                "id": {"type": "string"},
                "email": {"type": "string", "x-nullable": email_nullable},
                "age": {"type": "integer", "minimum": 0, "exclusiveMinimum": False},
            },
        }},
    }


def test_swagger_2_schemas_are_validated(tmp_path):
    folder = write_mock(tmp_path / "mocks", "users", MOCK,
                        config={"openapi": "openapi.yaml"}, files={"test_mock.py": TEST})
    (folder / "openapi.yaml").write_text(yaml.safe_dump(swagger2(email_nullable=True)))
    report = check_mock(folder, upstream_root=tmp_path, project_root=tmp_path)
    assert [i for i in report.issues if i["code"].startswith("openapi")] == []
    (folder / "openapi.yaml").write_text(yaml.safe_dump(swagger2(email_nullable=False)))
    report = check_mock(folder, upstream_root=tmp_path, project_root=tmp_path)
    [issue] = [i for i in report.issues if i["code"].startswith("openapi")]
    assert issue["code"] == "openapi_schema" and "at email: None is not of type 'string'" in (
        issue["message"])


def test_other_spec_versions_are_reported_not_validated(tmp_path):
    folder = write_mock(tmp_path / "mocks", "users", MOCK,
                        config={"openapi": "openapi.yaml"}, files={"test_mock.py": TEST})
    doc = spec("3.0.0")
    doc["openapi"] = "4.0"
    (folder / "openapi.yaml").write_text(yaml.safe_dump(doc))
    report = check_mock(folder, upstream_root=tmp_path, project_root=tmp_path)
    [issue] = [i for i in report.issues if i["code"].startswith("openapi")]
    assert issue["level"] == "info" and "neither OpenAPI 3.x nor Swagger 2.0" in issue["message"]
