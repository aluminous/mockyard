"""``mockyard serve all`` (one process, in-process sinks) against the multi-process layout."""

from __future__ import annotations

import signal
from pathlib import Path

import httpx
import pytest

from mockyard.cli.app import main as cli_main
from mockyard_emulators.ghes.client import GhesAdmin

from .conftest import Proc, free_base, free_port, make_workspace, spawn, tree, wait_healthy

pytestmark = pytest.mark.timeout(90)


def scenario(control: str, ghes: str, mocks: str) -> None:
    """The same steps against either layout; flush between components keeps one order."""
    def flush() -> None:
        assert httpx.post(f"{control}/__admin/flush").status_code == 200

    assert httpx.post(f"{control}/__admin/reset").status_code == 200
    assert httpx.put(f"{control}/__admin/test", json={"test": "scenario"}).status_code == 200
    gh = GhesAdmin(ghes)
    gh.create_branch("acme", "app", "feature")
    flush()
    gh.commit_files("acme", "app", {"docs/new.md": "new\n"}, branch="feature", message="Add")
    flush()
    pr = gh.open_pr("acme", "app", head="feature", title="Add docs")
    flush()
    gh.comment("acme", "app", pr["number"], "looks good")
    flush()
    assert httpx.post(f"{mocks}/_/items/v1/items", json={"x": 1}).status_code == 201
    assert httpx.get(f"{mocks}/_/items/nope").status_code == 501
    flush()
    assert httpx.post(f"{control}/__admin/reset").status_code == 200
    flush()


def test_serve_all_tree_equals_multi_process_tree(tmp_path: Path) -> None:
    # one process
    ws_all = make_workspace(tmp_path / "all")
    mocks_dir = ws_all["mocks"]
    proc = spawn("all", ["all", "--config", str(ws_all["config"]), "--state",
                         str(ws_all["state"]), "--mocks", str(mocks_dir), "--data",
                         str(ws_all["data"]), "--port-base", "0"], tmp_path)
    procs: list[Proc] = [proc]
    try:
        ep = proc.wait_started()
        wait_healthy(ep["control"])
        scenario(ep["control"], ep["components"]["ghes"], ep["components"]["mocks"])
        assert proc.terminate() == 0
        all_tree = tree(ws_all["state"])

        # three processes, same config and the same mocks folder
        ws = make_workspace(tmp_path / "multi")
        port = free_port()
        control = f"http://127.0.0.1:{port}"
        ghes = spawn("ghes", ["ghes", "--config", str(ws["config"]), "--data",
                              str(ws["data"] / "ghes"), "--control", control, "--port", "0"],
                     tmp_path)
        mocks = spawn("mocks", ["mocks", "--dir", str(mocks_dir), "--control", control,
                                "--port", "0"], tmp_path)
        ctl = spawn("control", ["control", "--state", str(ws["state"]), "--config",
                                str(ws["config"]), "--port", str(port), "--expect",
                                "ghes,mocks"], tmp_path)
        procs += [ghes, mocks, ctl]
        for p in (ghes, mocks, ctl):
            p.wait_started()
        wait_healthy(control)
        scenario(control, ghes.url("ghes"), mocks.url("mocks"))
        for p in (ghes, mocks, ctl):
            assert p.terminate() == 0
        multi_tree = tree(ws["state"])
    finally:
        for p in procs:
            p.kill()

    assert set(all_tree) == set(multi_tree)
    for path in all_tree:
        assert all_tree[path] == multi_tree[path], path
    # the scenario reached every part of the tree
    assert any(p.startswith("history/") and "/pulls/" in p for p in all_tree)
    assert any("/comments/" in p for p in all_tree)
    assert any(p.startswith("history/") and "mocks/items/unmatched" in p for p in all_tree)
    assert "ghes/repos/acme/app.yaml" in all_tree and "mocks/items/status.yaml" in all_tree


def test_single_port_mode(tmp_path: Path) -> None:
    ws = make_workspace(tmp_path)
    port = free_base()
    proc = spawn("single", ["all", "--config", str(ws["config"]), "--state", str(ws["state"]),
                            "--mocks", str(ws["mocks"]), "--data", str(ws["data"]),
                            "--port-base", str(port), "--single-port"], tmp_path)
    try:
        ep = proc.wait_started()
        base = f"http://127.0.0.1:{port}"
        assert ep["control"] == base and set(ep["components"].values()) == {base}
        health = wait_healthy(base)
        assert set(health["components"]) == {"ghes", "mocks"}
        assert httpx.get(f"{base}/api/v3/meta").status_code == 200
        assert httpx.get(f"{base}/__ghes/healthz").json()["started"] is True
        assert httpx.post(f"{base}/_/items/v1/items", json={}).status_code == 201
        assert httpx.post(f"{base}/v1/items", json={},
                          headers={"Host": "items.corp.test"}).status_code == 201
        assert httpx.get(f"{base}/__component/mocks/healthz").json()["component"] == "mocks"
        assert httpx.get(f"{base}/__mocks/healthz").json()["mocks"] == ["items"]
        assert httpx.post(f"{base}/__admin/reset").json()["epoch"] == 2
        git = httpx.get(f"{base}/acme/app.git/info/refs?service=git-upload-pack")
        assert git.status_code == 200 and b"refs/heads/main" in git.content
    finally:
        assert proc.terminate() == 0


def test_serve_all_listens_on_claimed_mock_ports(tmp_path: Path) -> None:
    """`hostnames: [items.corp.test:<port>]`: `serve all` also answers on that port, for the
    claimed hostname and for a client that only knows `localhost:<port>`."""
    ws = make_workspace(tmp_path)
    claimed = free_port()
    (ws["mocks"] / "items" / "mock.yaml").write_text(
        f"name: items\nhostnames: [items.corp.test, 'prometheus.monitoring.svc:{claimed}']\n")
    proc = spawn("claimed", ["all", "--config", str(ws["config"]), "--state", str(ws["state"]),
                             "--mocks", str(ws["mocks"]), "--data", str(ws["data"]),
                             "--port-base", "0"], tmp_path)
    try:
        wait_healthy(proc.wait_started()["control"])
        base = f"http://127.0.0.1:{claimed}"
        assert httpx.post(f"{base}/v1/items", json={}).status_code == 201
        assert httpx.post(f"{base}/v1/items", json={}, headers={
            "Host": f"prometheus.monitoring.svc:{claimed}"}).status_code == 201
    finally:
        assert proc.terminate() == 0


def test_component_starts_without_control_and_stops_on_sigterm(tmp_path: Path) -> None:
    ws = make_workspace(tmp_path)
    proc = spawn("mocks", ["mocks", "--dir", str(ws["mocks"]), "--control",
                           f"http://127.0.0.1:{free_port()}", "--port", "0",
                           "--drain-timeout", "0.3"], tmp_path)
    try:
        url = proc.wait_started()["components"]["mocks"]
        health = httpx.get(url + "/healthz").json()
        assert health["component"] == "mocks" and health["mocks"]["mocks"] == ["items"]
        assert health["sink"]["sink"] == "http"
        proc.popen.send_signal(signal.SIGTERM)
        assert proc.popen.wait(10) == 0
        msgs = [line["msg"] for line in proc.log_lines()]
        assert "shutting down" in msgs and msgs[-1] == "stopped"
        assert proc.popen.returncode == 0
    finally:
        proc.kill()


def test_serve_cli_is_wired(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli_main(["serve", "--help"])
    out = capsys.readouterr().out
    for name in ("control", "ghes", "mocks", "all"):
        assert name in out
    with pytest.raises(SystemExit):
        cli_main(["ghes", "serve", "--help"])
    assert "--config" in capsys.readouterr().out


def test_component_missing_inputs_is_a_clear_error(tmp_path: Path) -> None:
    proc = spawn("ghes", ["ghes", "--control", "http://127.0.0.1:1"], tmp_path)
    assert proc.popen.wait(30) == 2
    assert "ghes needs --config" in proc.log.read_text()


def test_reset_runs_spinnaker_first_and_baseline_in_registry_order() -> None:
    """Spinnaker resets first (cancel, delete what it applied, wait until gone), so no
    pipeline still reads GHES or calls mocks while those reset; baseline keeps registry order."""
    import asyncio

    from mockyard.serve.control import RESET_FIRST, ComponentDirectory

    calls: list[tuple[str, str]] = []

    class Handle:
        def __init__(self, name: str) -> None:
            self.name, self.url, self.version = name, f"http://{name}", "0"

        async def call(self, op: str, timeout: float) -> dict:
            calls.append((op, self.name))
            return {}

        async def aclose(self) -> None:
            pass

    async def scenario() -> None:
        d = ComponentDirectory()
        for name in ("mocks", "spinnaker", "ghes"):
            await d.register(Handle(name))  # type: ignore[arg-type]
        assert [h.name for h in d.handles()] == ["ghes", "mocks", "spinnaker"]
        assert [h.name for h in d.handles(RESET_FIRST)] == ["spinnaker", "ghes", "mocks"]

    asyncio.run(scenario())
    assert RESET_FIRST == ("spinnaker",)
