"""`mockyard dev`: argument handling, --status/--stop output, the status line and hint."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from test_dev_takeover import SERVICES, deployment, rec

from mockyard.cli import app, dev
from mockyard.cluster import devbridge_env as de
from mockyard.cluster import devtakeover as dt
from mockyard.cluster.status import Check, ClusterStatus, EnvironmentStatus, status_hint
from mockyard.core.errors import MockyardError


def test_split_command() -> None:
    assert dev.split_command(["x", "-n", "app", "--", "python", "-m", "y", "--", "z"]) == (
        ["x", "-n", "app"], ["python", "-m", "y", "--", "z"])
    assert dev.split_command(["x", "--stop"]) == (["x", "--stop"], [])


def test_pod_variables_win_over_the_shell_and_are_named() -> None:
    """prgate: `PRGATE_DB_PATH` set in the shell was replaced by the pod's without a word.
    The pod's values win (documented); the replaced names are returned for a printed line."""
    import sys

    shell = {"PRGATE_DB_PATH": "/tmp/x.db", "HOME": "/Users/me", "SAME": "1",
             "VIRTUAL_ENV": sys.prefix}
    env, replaced = dev.merged_env(shell, {"PRGATE_DB_PATH": "/data/db", "SAME": "1"},
                                   ["python", "-m", "prgate"])
    assert env["PRGATE_DB_PATH"] == "/data/db" and env["HOME"] == "/Users/me"
    assert replaced == ["PRGATE_DB_PATH"] and env["VIRTUAL_ENV"] == sys.prefix
    env, _ = dev.merged_env(shell, {}, ["uv", "run", "prgate"])  # nested uv: no warning
    assert "VIRTUAL_ENV" not in env
    env, _ = dev.merged_env({"VIRTUAL_ENV": "/elsewhere"}, {}, ["uv", "run", "x"])
    assert env["VIRTUAL_ENV"] == "/elsewhere"


def test_port_maps() -> None:
    plan = dt.plan_takeover(deployment(), SERVICES)
    assert dev.port_maps([], plan) == {8080: 8080, 9090: 9090}
    assert dev.port_maps(["8080:8081"], plan) == {8080: 8081, 9090: 9090}
    assert dev.port_maps(["http:9000", "metrics:9999"], plan) == {8080: 9000, 9090: 9999}
    assert dev.port_maps(["80:1234"], plan)[9090] == 1234  # Service port of `metrics`
    with pytest.raises(MockyardError, match="invalid --port"):
        dev.port_maps(["8080"], plan)
    with pytest.raises(MockyardError, match=r"no Service port or target port '81'.*"
                                            r"release-api:8080"):
        dev.port_maps(["81:81"], plan)


def parse(*argv: str) -> Any:
    argv_l, command = dev.split_command(list(argv))
    args = app.build_parser(argv_l).parse_args(argv_l)
    args.dev_command = command
    return args


def test_parser() -> None:
    a = parse("dev", "release-api", "-n", "app", "--port", "8080:8081", "--env-file",
              "x.env", "--keep", "--", "python", "-m", "mockyard.standin", "-v")
    assert a.command == "dev" and a.workload == "release-api" and a.namespace == "app"
    assert a.port == ["8080:8081"] and a.keep and a.env_file == Path("x.env")
    assert a.dev_command == ["python", "-m", "mockyard.standin", "-v"]
    assert a.hide == "uvloop" and not a.stop and not a.status
    with pytest.raises(SystemExit):
        parse("dev", "x", "--stop", "--status")


class FakeEnv:
    def __init__(self, takeovers: list[de.Takeover]) -> None:
        self.found = takeovers
        self.restored: list[tuple[str, str, str]] = []

        class H:
            key = "hub"

        self.hub = H()

    def dev_takeovers(self, *, cluster: str | None = None, probe: bool = True
                      ) -> list[de.Takeover]:
        return self.found

    def cluster(self, key: str) -> Any:
        return self.hub

    def dev_dir(self, cluster: str, namespace: str, name: str) -> Path:
        return Path("/nonexistent") / cluster / namespace / name

    def dev_restore(self, cluster: str, namespace: str, name: str, **_: Any) -> de.RestoreResult:
        self.restored.append((cluster, namespace, name))
        return de.RestoreResult(f"{namespace}/{name}", 1, 2.5, ["pod/x"])


def takeover(state_alive: bool) -> de.Takeover:
    r = rec(host="here")
    live = dt.judge(r, this_host="here", process_alive=state_alive,
                    agent={"identity": {}} if state_alive else None, bridge_ready=True)
    return de.Takeover("hub", "app", "release-api", r, live, True,
                       dt.stop_command("release-api", "app", "hub", "hub"))


def run_dev(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], env: Any,
            *argv: str) -> tuple[int, str, str]:
    monkeypatch.setattr(app, "_environment", lambda _args: env)
    code = app.main(["dev", *argv])
    out, err = capsys.readouterr()
    return code, out, err


def test_status_and_stop(monkeypatch: pytest.MonkeyPatch,
                         capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run_dev(monkeypatch, capsys, FakeEnv([]), "--status")
    assert code == 0 and "no workload is taken over" in out
    code, out, _ = run_dev(monkeypatch, capsys, FakeEnv([takeover(True)]), "--status")
    assert code == 0 and out.startswith("app/release-api is served from this laptop")
    code, out, _ = run_dev(monkeypatch, capsys, FakeEnv([takeover(False)]), "--status",
                           "--json")
    doc = json.loads(out)
    assert code == 1 and doc[0]["state"] == "stale" and doc[0]["stop"].endswith("--stop")
    env = FakeEnv([])
    code, out, _ = run_dev(monkeypatch, capsys, env, "release-api", "-n", "app", "--stop")
    assert code == 0 and env.restored == [("hub", "app", "release-api")]
    assert "restored app/release-api (1 replica(s) Ready)" in out


def test_errors(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = run_dev(monkeypatch, capsys, FakeEnv([]))
    assert code == 1 and "name the Deployment" in err and "--status" in err
    code, _, err = run_dev(monkeypatch, capsys, FakeEnv([]), "x", "--json")
    assert code == 1 and "--json goes with --status or --stop" in err
    code, _, err = run_dev(monkeypatch, capsys, FakeEnv([]), "statefulset/db", "--stop")
    assert code == 1 and "Deployments only" in err


def test_status_hint_for_a_stale_takeover() -> None:
    cs = ClusterStatus("hub", "k", "n", ["hub"], "running", True, True,
                       checks=[Check("dev app/release-api", "fail", "stale")])
    st = EnvironmentStatus("e", True, "net", True, clusters=[cs])
    assert not st.healthy
    assert "mockyard dev <name> --stop" in status_hint(st)
    cs.checks.append(Check("registry", "fail", "x"))
    assert "mockyard dev" not in status_hint(st)
    cs.checks = [Check("dev app/release-api", "warn", "served from this laptop")]
    assert st.healthy  # an active takeover warns, it does not fail


def test_yard_sessions_refuse_stale_and_ci_takeovers(capsys: pytest.CaptureFixture[str]) -> None:
    from mockyard.testing.backend import BackendError, check_takeovers, in_ci

    assert check_takeovers([], environ={"CI": "true"}) == []
    with pytest.raises(BackendError, match="stale: run `mockyard dev release-api -n app"):
        check_takeovers([takeover(False)], environ={})
    with pytest.raises(BackendError, match="refusing to run in CI"):
        check_takeovers([takeover(True)], environ={"GITHUB_ACTIONS": "true"})
    with pytest.raises(BackendError, match="refusing to run offline"):
        check_takeovers([takeover(True)], offline=True, environ={})
    assert check_takeovers([takeover(True)], environ={"CI": "false"})
    assert "served from this laptop" in capsys.readouterr().err
    assert in_ci({"JENKINS_URL": "http://j"}) and not in_ci({"CI": "0"})
