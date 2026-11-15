from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
import yaml

from mockyard.mocks.cli import main
from mockyard.mocks.scan import first_argument, to_path

SCAN = Path(__file__).parent / "fixtures" / "scan"


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict]:
    capsys.readouterr()
    code = main([*argv, "--json"])
    return code, json.loads(capsys.readouterr().out)


def found(result: dict) -> dict[tuple[str, str], dict]:
    return {(p["method"], p["path"]): p for p in result["proposals"]}


@pytest.mark.parametrize(
    ("expr", "language", "path"),
    [
        ('f"{BASE}/v1/users/{user[\'id\']}")', "python", "/v1/users/{id}"),
        ('BASE + "/v1/orders/" + order_id)', "python", "/v1/orders/{order_id}"),
        ('"/v1/a" "/b")', "python", "/v1/a/b"),
        ('"/v1/x/{}".format(x))', "python", "/v1/x/{param}"),
        ("`${BASE}/api/items/${item.id}?full=1`)", "js", "/api/items/{id}"),
        ('fmt.Sprintf("%s/v1/jobs/%s", base, jobID), nil)', "go", "/v1/jobs/{jobID}"),
        ('"http://svc.internal:8080/v2/ping")', "go", "/v2/ping"),
        ('"$base/v1/accounts/${account.id}")', "java", "/v1/accounts/{id}"),
        ('"api/items")', "js", "/api/items"),
    ],
)
def test_url_expressions_become_templates(expr, language, path):
    template, _ = first_argument(expr, 0, language)
    assert to_path(template)[0] == path


def test_variable_url_is_unresolved():
    template, _ = first_argument("url)", 0, "python")
    path, notes = to_path(template)
    assert path is None and "built elsewhere" in notes[-1]


def test_python_tree(capsys):
    code, result = run(capsys, "scan", str(SCAN / "python"), "--name", "orders",
                       "--base-url-hint", "orders.internal", "--dir", str(SCAN / "mocks"))
    assert code == 0
    props = found(result)
    assert {k for k, p in props.items() if p["confidence"] == "high"} == {
        ("GET", "/v1/users/{id}"), ("POST", "/v1/orders"), ("DELETE", "/v1/orders/{order_id}"),
        ("PUT", "/v1/orders/{oid}/status"), ("POST", "/v1/ping"),
    }
    assert props[("POST", "/v1/orders")]["source"] == "python/app/orders.py:17"
    assert "query string dropped" in props[("PUT", "/v1/orders/{oid}/status")]["notes"]
    test_call = props[("GET", "/healthz")]
    assert test_call["confidence"] == "low"
    assert any("test file" in n for n in test_call["notes"])
    unresolved = {p["source"]: p for p in result["unresolved"]}
    assert "built elsewhere" in " ".join(unresolved["python/app/orders.py:37"]["notes"])
    assert not any(p["code"].startswith("return config.get") for p in result["proposals"])
    mentions = {m["file"] for m in result["mentions"]}
    assert mentions == {"python/app/orders.py", "python/config/settings.yaml"}
    # every file that names the service holds a call the scan read: no SDK caveat
    assert not any("SDK or generated clients" in c for c in result["cannot_see"])


def test_typescript_tree(capsys):
    _, result = run(capsys, "scan", str(SCAN / "node"))
    props = found(result)
    assert set(props) == {("GET", "/api/items/{id}"), ("POST", "/api/items"),
                          ("DELETE", "/api/items/{id}"), ("PATCH", "/api/items/{id}")}
    assert props[("POST", "/api/items")]["confidence"] == "high"  # method found on a later line
    assert any("relative path" in n for n in props[("PATCH", "/api/items/{id}")]["notes"])


def test_go_and_java_trees(capsys):
    _, go = run(capsys, "scan", str(SCAN / "go"))
    assert set(found(go)) == {("GET", "/v1/health"), ("POST", "/v1/jobs/{id}")}
    _, java = run(capsys, "scan", str(SCAN / "java"))
    assert set(found(java)) == {("GET", "/v1/accounts/{id}"), ("POST", "/v1/accounts")}


def test_text_output_is_honest(capsys):
    assert main(["scan", str(SCAN / "python"), "--name", "orders"]) == 0
    out = capsys.readouterr().out
    assert "unresolved (read the code" in out and "cannot see:" in out
    assert "files mentioning orders" in out and "--write" in out


def test_write_merges_and_keeps_comments_and_hand_entries(tmp_path, capsys):
    shutil.copytree(SCAN / "python" / "app", tmp_path / "app")
    mocks = tmp_path / "mocks"
    assert main(["new", "orders", "--dir", str(mocks)]) == 0
    yaml_path = mocks / "orders" / "mock.yaml"
    # without --write nothing is written
    before = yaml_path.read_text()
    run(capsys, "scan", str(tmp_path / "app"), "--name", "orders", "--dir", str(mocks))
    assert yaml_path.read_text() == before
    code, out = run(capsys, "scan", str(tmp_path / "app"), "--name", "orders", "--dir",
                    str(mocks), "--write")
    assert code == 0 and out["write"]["comments_kept"] and len(out["write"]["added"]) == 5
    text = yaml_path.read_text()
    assert text.startswith("# Mock definition.") and "#  - method: POST" in text
    calls = yaml.safe_load(text)["client_calls"]
    assert calls[0]["source"] == "app/orders.py:13" and "scan (high)" in calls[0]["note"]
    # a second --write is idempotent
    code, out = run(capsys, "scan", str(tmp_path / "app"), "--name", "orders", "--dir",
                    str(mocks), "--write")
    assert out["write"]["added"] == [] and not out["write"]["changed"]
    # the merged file still passes check's parsing (sources relative to the app root)
    _, result = run(capsys, "check", "orders", "--dir", str(mocks))
    codes = {i["code"] for i in result["mocks"][0]["issues"]}
    assert "call_site_missing" not in codes and "uncovered_call" in codes


def test_write_into_block_list_keeps_existing(tmp_path, capsys):
    shutil.copytree(SCAN / "python" / "app", tmp_path / "app")
    folder = tmp_path / "mocks" / "orders"
    folder.mkdir(parents=True)
    (folder / "mock.yaml").write_text(
        "name: orders  # the orders service\n"
        "client_calls:\n"
        "  # written by hand\n"
        "  - method: POST\n"
        "    path: /v1/orders\n"
        "    source: app/orders.py:17\n"
        "upstream: {repo: ../orders}\n"
    )
    (folder / "stubs.yaml").write_text("stubs:\n  - {path: /x, response: {}}\n")
    code, out = run(capsys, "scan", str(tmp_path / "app"), "--name", "orders", "--dir",
                    str(tmp_path / "mocks"), "--write")
    assert code == 0 and out["write"]["comments_kept"]
    assert len(out["write"]["added"]) == 4  # POST /v1/orders already there
    text = (folder / "mock.yaml").read_text()
    assert "# the orders service" in text and "# written by hand" in text
    raw = yaml.safe_load(text)
    assert raw["client_calls"][0] == {"method": "POST", "path": "/v1/orders",
                                      "source": "app/orders.py:17"}
    assert raw["upstream"] == {"repo": "../orders"}


def test_write_needs_name(capsys):
    code, out = run(capsys, "scan", str(SCAN / "python"), "--write")
    assert code == 2 and "--name" in out["error"]


def test_kotlin_generated_client_with_constants_and_mockwebserver_test(capsys):
    """The OpenAPI-generated Kotlin client of the smoke pass (evals/fixtures/shipping-app):
    `"$BASE/shipments/${encode(id)}"` with `const val BASE` in the companion object, wrapped in
    `url(...)`; its MockWebServer test (`server.url("/")`) is not a call."""
    code, result = run(capsys, "scan", str(SCAN / "kotlin-generated"), "--dir",
                       str(SCAN / "kotlin-generated" / "mocks"))
    assert code == 0
    calls = {(p["method"], p["path"]) for p in result["proposals"]}
    assert calls == {
        ("POST", "/api/v1/shipments"),
        ("GET", "/api/v1/shipments/{id}"),
        ("GET", "/api/v1/shipments"),
        ("POST", "/api/v1/shipments/{id}/cancel"),
        ("GET", "/api/v0/labels/{id}"),
    }
    assert all(p["confidence"] == "high" for p in result["proposals"])
    assert not result["unresolved"]
    assert not any("Test.kt" in p["source"] for p in result["proposals"])


@pytest.mark.parametrize(("expr", "consts", "path"), [
    ('"$BASE/shipments/${encode(id)}")', {"BASE": "/api/v1"}, "/api/v1/shipments/{id}"),
    ('url("${BASE}/x", query))', {"BASE": "/api"}, "/api/x"),
    ('BASE + "/labels/" + id)', {"BASE": "/api/v0"}, "/api/v0/labels/{id}"),
    ('"$OTHER/y")', {"BASE": "/api"}, "/y"),  # unknown: a base-URL variable, dropped
])
def test_same_file_constants(expr, consts, path):
    template, _ = first_argument(expr, 0, "java", consts)
    assert to_path(template)[0] == path
