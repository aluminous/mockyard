from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from mockyard.mocks import MocksClient
from mockyard.mocks.cli import main, register
from mockyard_emulators.core.app import free_port

from .conftest import EXAMPLE_MOCKS, free_base

FIXTURES = Path(__file__).parent / "fixtures"


def run_cli(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict]:
    capsys.readouterr()
    code = main([*argv, "--json"])
    out = capsys.readouterr().out
    return code, json.loads(out)


def codes(result: dict) -> dict[str, str]:
    return {i["code"]: i["level"] for m in result["mocks"] for i in m["issues"]}


def test_new_output_passes_check(tmp_path, capsys):
    d = tmp_path / "mocks"
    code, out = run_cli(capsys, "new", "billing", "--dir", str(d), "--hostname", "billing.internal")
    assert code == 0 and out["files"] == ["mock.py", "mock.yaml", "stubs.yaml", "test_mock.py"]
    code, result = run_cli(capsys, "check", "--dir", str(d))
    assert code == 0 and result["ok"], result
    [m] = result["mocks"]
    assert m["tests"] == {"passed": 2, "failed": []}
    assert m["routes"] == [{"method": "GET", "path": "/v1/items/{item_id}", "kind": "handler"}]
    assert all(i["level"] != "error" for i in m["issues"])
    assert "billing.internal" in (d / "billing" / "mock.yaml").read_text()
    code, out = run_cli(capsys, "new", "billing", "--dir", str(d))
    assert code == 2 and "already exists" in out["error"]


def test_check_reports_each_problem(tmp_path, capsys):
    project = shutil.copytree(FIXTURES / "check_project", tmp_path / "p")
    code, result = run_cli(capsys, "check", "--dir", str(project / "mocks"))
    assert code == 1 and not result["ok"]
    found = codes(result)
    assert found["uncovered_call"] == "error"
    assert found["unused_route"] == "warning"
    assert found["upstream_stale"] == "warning"
    assert found["upstream_missing"] == "warning"
    assert found["openapi_mismatch"] == "error"
    issues = {i["code"]: i for i in result["mocks"][0]["issues"]}
    assert "DELETE /v1/orders/{id} (app/orders_client.py:15)" in issues["uncovered_call"]["message"]
    assert '@mock.delete("/v1/orders/{id}")' in issues["uncovered_call"]["hint"]
    assert "PUT /v1/orders/{order_id}/notes" in issues["unused_route"]["message"]
    assert "orders/handlers.py changed" in issues["upstream_stale"]["message"]
    assert "mockyard mock stamp orders" in issues["upstream_stale"]["hint"]
    pytest.importorskip("jsonschema")
    assert "7 is not of type 'string'" in issues["openapi_schema"]["message"]


def test_a_test_lever_route_is_not_unused(tmp_path, capsys):
    """pipelib: a route only the tests call (`PUT /__scenario`) failed `check --strict` as
    `unused_route`; `source: test` marks it."""
    project = shutil.copytree(FIXTURES / "check_project", tmp_path / "p")
    yaml_path = project / "mocks" / "orders" / "mock.yaml"
    yaml_path.write_text(yaml_path.read_text().replace(
        "upstream:", '  - {method: PUT, path: "/v1/orders/{order_id}/notes", source: test}\n'
        "upstream:"))
    _, result = run_cli(capsys, "check", "--dir", str(project / "mocks"))
    found = codes(result)
    assert "unused_route" not in found and "call_site_missing" not in found, found


def test_stamp_keeps_comments_and_clears_stale(tmp_path, capsys):
    project = shutil.copytree(FIXTURES / "check_project", tmp_path / "p")
    (project / "orders-service" / "orders" / "models.py").write_text("class Order: ...\n")
    yaml_path = project / "mocks" / "orders" / "mock.yaml"
    yaml_path.write_text("# keep me\n" + yaml_path.read_text())
    code, out = run_cli(capsys, "stamp", "orders", "--dir", str(project / "mocks"))
    assert code == 0 and out["changed"] and set(out["paths"]) == {
        "orders/handlers.py", "orders/models.py"}
    assert yaml_path.read_text().startswith("# keep me\n")
    _, result = run_cli(capsys, "check", "--dir", str(project / "mocks"))
    assert not {"upstream_stale", "upstream_missing"} & set(codes(result))
    code, out = run_cli(capsys, "stamp", "orders", "--dir", str(project / "mocks"))
    assert code == 0 and not out["changed"]


def test_check_input_errors(tmp_path, capsys):
    code, out = run_cli(capsys, "check", "--dir", str(tmp_path / "nope"))
    assert code == 2 and "does not exist" in out["error"]
    code, out = run_cli(capsys, "check", "zzz", "--dir", str(EXAMPLE_MOCKS))
    assert code == 2 and "no mock folder zzz" in out["error"]


def test_check_reports_broken_mock_and_failing_self_test(tmp_path, capsys):
    d = tmp_path / "mocks"
    run_cli(capsys, "new", "a", "--dir", str(d))
    run_cli(capsys, "new", "b", "--dir", str(d))
    (d / "a" / "mock.py").write_text("from mockyard.mocks import Mock\nmock = Mock('a')\n1/0\n")
    (d / "b" / "test_mock.py").write_text(
        "def test_wrong(client):\n    assert client.get('/v1/items/x').status_code == 200\n"
    )
    code, result = run_cli(capsys, "check", "--dir", str(d))
    assert code == 1
    a, b = result["mocks"]
    assert a["issues"][0]["code"] == "import_error" and "mock.py:3" in a["issues"][0]["message"]
    assert "ZeroDivisionError" in a["issues"][0]["message"]
    assert b["tests"]["failed"][0]["name"] == "test_wrong"
    assert "test_mock.py:2" in b["tests"]["failed"][0]["error"]


def test_check_example_mock_is_fast(capsys, monkeypatch):
    """`check` runs the self-tests in-process (no pytest subprocess, no network): that is what
    keeps it at well under a second; the time bound only catches a hang, not machine load."""

    def no_subprocess(*args, **kwargs):
        raise AssertionError(f"mock check started a process: {args[:1]}")

    monkeypatch.setattr(subprocess, "Popen", no_subprocess)
    started = time.perf_counter()
    code, result = run_cli(capsys, "check", "--dir", str(EXAMPLE_MOCKS))
    elapsed = time.perf_counter() - started
    assert code == 0 and result["ok"], result
    assert result["mocks"][0]["tests"]["passed"] == 4
    assert elapsed < 30.0
    print(f"\nmock check on examples/mocks/mocks/scanner: {elapsed * 1000:.0f} ms wall")


def test_register_wires_into_a_parent_parser(capsys):
    parser = argparse.ArgumentParser(prog="mockyard")
    register(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["mock", "check", "--dir", str(EXAMPLE_MOCKS), "--json"])
    assert args.func(args) == 0
    assert json.loads(capsys.readouterr().out)["ok"]
    args = parser.parse_args(["mock", "check", "nope", "--dir", str(EXAMPLE_MOCKS)])
    assert args.func(args) == 2


def test_top_level_help_names_the_mock_commands_as_the_mock_parser_does():
    from mockyard.cli.app import EXTENSIONS

    parser = argparse.ArgumentParser(prog="mockyard")
    sub = parser.add_subparsers(dest="command")
    register(sub)
    [action] = sub._choices_actions
    assert EXTENSIONS["mock"][1] == action.help


def test_calls_unreachable_host(capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # no ./.mockyard/mocks-local journal to fall back on
    url = f"http://127.0.0.1:{free_port()}"
    code, out = run_cli(capsys, "calls", "scanner", "--url", url)
    assert code == 3 and "mockyard mock run" in out["error"]


class Server:
    def __init__(self, proc: subprocess.Popen[str], url: str) -> None:
        self.proc, self.url = proc, url


def start_run(mocks_dir: Path, state_dir: Path, *extra: str) -> Server:
    port = free_base()
    proc = subprocess.Popen(
        [sys.executable, "-m", "mockyard.mocks", "run", "--dir", str(mocks_dir), "--port",
         str(port), "--state-dir", str(state_dir), *extra],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"mock run exited: {proc.stdout.read() if proc.stdout else ''}")
        try:
            if httpx.get(url + "/__mocks/healthz", timeout=0.5).status_code == 200:
                return Server(proc, url)
        except httpx.HTTPError:
            time.sleep(0.05)
    proc.kill()
    raise TimeoutError("mock run did not start")


def stop(server: Server) -> None:
    server.proc.terminate()
    try:
        server.proc.wait(10)
    except subprocess.TimeoutExpired:
        server.proc.kill()


@pytest.fixture
def example_server(tmp_path) -> Iterator[tuple[Server, Path]]:
    project = shutil.copytree(EXAMPLE_MOCKS.parent, tmp_path / "example")
    server = start_run(project / "mocks", tmp_path / "state")
    yield server, tmp_path / "state"
    stop(server)


def test_run_serves_journals_and_cli_reads_calls(example_server, capsys, tmp_path, monkeypatch):
    server, state = example_server
    monkeypatch.chdir(tmp_path)  # `calls` merges ./.mockyard/mocks-local when it exists
    r = httpx.post(server.url + "/v1/scans", json={"repository": "acme/app"},
                   headers={"Host": "Scanner.Corp.Test:8443"})
    assert r.status_code == 202, r.text
    scan_id = r.json()["scanId"]
    assert httpx.get(f"{server.url}/_/scanner/v1/scans/{scan_id}").json()["status"] == "queued"
    assert httpx.get(f"{server.url}/_/scanner/healthz").json() == {"status": "ok"}
    r = httpx.get(f"{server.url}/_/scanner/v1/scans/{scan_id}/report")
    assert r.status_code == 501 and r.json()["mock"] == "scanner"

    code, out = run_cli(capsys, "calls", "scanner", "--url", server.url)
    assert code == 0 and [c["matched_by"] for c in out["calls"]] == [
        "handler", "handler", "stub", "none"]
    code, out = run_cli(capsys, "calls", "scanner", "--unmatched", "--url", server.url)
    assert code == 1
    assert '@mock.get("/v1/scans/{scan_id}/report")' in out["calls"][0]["suggestion"]["handler"]

    code, cov = run_cli(capsys, "coverage", "--dir", str(state.parent / "example" / "mocks"),
                        "--url", server.url)
    [m] = cov["mocks"]
    never = {(r["method"], r["path"]) for r in m["never_exercised_call_sites"]}
    assert never == {("GET", "/v1/scans/{scan_id}/findings")}
    assert m["calls_not_in_client_calls"] == [f"GET /v1/scans/{scan_id}/report"]

    # the typed client works against the real server too
    with MocksClient(server.url) as mocks:
        exp = mocks.service("scanner").expect(method="GET", path="/v1/scans/x",
                                              response={"json": {"id": "x"}})
        assert httpx.get(server.url + "/_/scanner/v1/scans/x").json() == {"id": "x"}
        exp.wait(calls=1, timeout=5, interval=0.05)
        exp.verify()
        with pytest.raises(AssertionError, match="unmatched call"):
            mocks.verify()
        mocks.reset()
        mocks.verify()

    # the same files as in a cluster: one YAML per entity under state/
    calls_dir = state / "state" / "mocks" / "scanner" / "calls"
    unmatched = state / "state" / "mocks" / "scanner" / "unmatched" / "4.yaml"
    events = state / "state" / "events.jsonl"

    def projected() -> bool:  # the projector writes on its own thread, a moment later
        return ((calls_dir / "1.yaml").is_file() and unmatched.is_file() and events.is_file()
                and "mocks.call" in events.read_text())

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not projected():
        time.sleep(0.05)
    assert (calls_dir / "1.yaml").is_file()
    assert unmatched.is_file()
    assert "mocks.call" in events.read_text()


def test_pytest_plugin_runs_self_tests_of_several_mocks(tmp_path, capsys):
    for name in ("alpha", "beta"):
        assert main(["new", name, "--dir", str(tmp_path / "mocks")]) == 0
    (tmp_path / "conftest.py").write_text('pytest_plugins = ["mockyard.mocks.pytest_plugin"]\n')
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "mocks"],
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "4 passed" in proc.stdout


def test_pytest_plugin_fixtures_win_over_a_project_client_fixture(tmp_path, capsys):
    """A web project's root conftest usually defines `client`: the mock's self-tests must still
    get the mock's client, as under `mockyard mock check`."""
    assert main(["new", "alpha", "--dir", str(tmp_path / "mocks")]) == 0
    (tmp_path / "conftest.py").write_text(
        'import pytest\n\npytest_plugins = ["mockyard.mocks.pytest_plugin"]\n\n\n'
        '@pytest.fixture\ndef client():\n    return "the project\'s own client"\n\n\n'
        '@pytest.fixture\ndef mock():\n    return "the project\'s own mock"\n')
    (tmp_path / "test_app.py").write_text(
        'def test_app_client(client, mock):\n'
        '    assert (client, mock) == ("the project\'s own client", "the project\'s own mock")\n')
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "mocks", "test_app.py"],
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "3 passed" in proc.stdout


def test_strict_turns_warnings_into_failure(tmp_path, capsys):
    d = tmp_path / "mocks"
    run_cli(capsys, "new", "demo", "--dir", str(d))
    code, result = run_cli(capsys, "check", "--dir", str(d))
    assert code == 0 and result["ok"]
    code, result = run_cli(capsys, "check", "--dir", str(d), "--strict")
    assert code == 1 and not result["ok"] and result["strict"]
    assert not result["mocks"][0]["ok"]
    code, result = run_cli(capsys, "check", "--dir", str(EXAMPLE_MOCKS), "--strict")
    assert code == 0 and result["ok"], result
