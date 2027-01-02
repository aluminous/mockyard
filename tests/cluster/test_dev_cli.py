"""`mockyard dev`: argument handling, --status/--stop output, the status line and hint."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_dev_takeover import SERVICES, deployment, rec

from mockyard.cli import app, dev
from mockyard.cluster import devbridge_env as de
from mockyard.cluster import devenv
from mockyard.cluster import devtakeover as dt
from mockyard.cluster.status import Check, ClusterStatus, EnvironmentStatus, status_hint
from mockyard.core.errors import MockyardError
from mockyard.devbridge.run import read_env_file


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


def test_a_proxy_variable_replaces_the_shells_in_either_case() -> None:
    env, _ = dev.merged_env({"http_proxy": "http://corp", "HTTPS_PROXY": "http://corp"},
                            {"HTTP_PROXY": "http://pod"}, ["x"])
    assert env == {"HTTP_PROXY": "http://pod", "HTTPS_PROXY": "http://corp"}


@pytest.mark.parametrize("host", ["127.0.0.1", "0.0.0.0", "::1", "::"])
def test_local_listener_sees_loopback_and_wildcard_listeners(host: str) -> None:
    """On macOS 127.0.0.1 can be bound next to a wildcard listener: a server on 0.0.0.0:8000
    was taken for a free port and received the application's inbound calls."""
    import os
    import socket

    with socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET) as srv:
        try:
            srv.bind((host, 0))
        except OSError:
            pytest.skip(f"cannot bind {host} here")
        srv.listen()
        port = srv.getsockname()[1]
        holder = dev.local_listener(port)
        assert holder == "another program" or holder.startswith(f"pid {os.getpid()}, ")
    assert dev.local_listener(port) is None


def session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *argv: str,
            pod_env: dict[str, str] | None = None) -> Any:
    """A Session far enough along to build the process environment (no cluster)."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    s = object.__new__(dev.Session)
    s.args, s.ns, s.name, s.dir = parse("dev", "release-api", *argv), "app", "release-api", tmp_path
    s.command = s.args.dev_command
    s.forward = None
    monkeypatch.setattr(s, "_ca_env", lambda: ({}, ""), raising=False)
    monkeypatch.setattr(s, "_sources", lambda _spec: devenv.Sources(), raising=False)
    s.deploy = deployment()
    s.deploy["spec"]["template"]["spec"]["containers"][1]["env"] = [
        {"name": k, "value": v} for k, v in (pod_env or {}).items()]
    return s


def process_env(s: Any, upstreams: Any = ()) -> tuple[dict[str, str], str]:
    s.agent = SimpleNamespace(agent=SimpleNamespace(socket_path="/a.sock", proxy_port=4321,
                                                    upstreams=upstreams))
    plan = dt.plan_takeover(s.deploy, SERVICES, container="standin")
    env, _argv, lines = s._environment(s.deploy, plan, {}, {})
    return env, "\n".join(lines)


def test_child_programs_get_the_agents_proxy(monkeypatch: pytest.MonkeyPatch,
                                             tmp_path: Path) -> None:
    proxy = "http://127.0.0.1:4321"
    env_file = tmp_path / "x.env"
    s = session(monkeypatch, tmp_path, "--env-file", str(env_file), "--", "x")
    env, lines = process_env(s)
    for k in ("HTTP_PROXY", "https_proxy", "MOCKYARD_DEV_PROXY"):
        assert env[k] == proxy and f"{k}={proxy}" in env_file.read_text()
    assert env["NO_PROXY"] == env["no_proxy"] == "localhost,127.0.0.1,::1"
    assert "MOCKYARD_DEV_BLOCK" not in env
    assert "programs the process starts (git, kubectl, curl) reach the cluster" in lines
    env, _ = process_env(s, upstreams=["corp"])  # Python has to chain through the agent's too
    assert env["HTTP_PROXY"] == proxy and "MOCKYARD_DEV_PROXY" not in env
    env, lines = process_env(session(monkeypatch, tmp_path, "--no-proxy-env", "--", "x"))
    assert "HTTP_PROXY" not in env and "programs the process starts" not in lines
    env, lines = process_env(session(monkeypatch, tmp_path, "--block-unknown-hosts", "--", "x"))
    assert env["MOCKYARD_DEV_BLOCK"] == "1" and "--block-unknown-hosts" in lines


def test_env_file_is_private_and_names_what_it_cannot_hold(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    pem = "-----BEGIN KEY-----\nabc\n-----END KEY-----\n"
    env_file = tmp_path / "x.env"
    (tmp_path / "x.env.tmp").write_text("left by a crash")  # with the default mode
    s = session(monkeypatch, tmp_path, "--env-file", str(env_file), "--", "x", pod_env={
        "TLS_KEY": pem, "QUOTED": '"x"', "JSON": '{"a": "b c"}', "TOKEN": "t k\n"})
    modes = []
    replace = os.replace
    monkeypatch.setattr(os, "replace", lambda a, b: (
        modes.append((Path(a).stat().st_mode & 0o777, Path(a).read_text())), replace(a, b)))
    umask = os.umask(0o022)
    try:
        env, lines = process_env(s)
    finally:
        os.umask(umask)
    # Complete and private before it takes its name: `clean_session` knows it by the first line.
    [(mode, text)] = [m for m in modes if "TOKEN" in m[1]]
    assert mode == 0o600 and env_file.stat().st_mode & 0o777 == 0o600
    assert text == env_file.read_text() and text.startswith(f"{de.ENV_FILE_MARK} app/release-api;")
    assert env["TLS_KEY"] == pem  # a command gets it whole
    got = read_env_file(env_file)
    assert got["JSON"] == '{"a": "b c"}' and got["TOKEN"] == "t k"
    assert "BEGIN KEY" not in text and not {"TLS_KEY", "QUOTED"} & set(got)
    assert f"note: not in {env_file}: TLS_KEY, QUOTED (" in lines and "abc" not in lines
    assert f"({len(got)} variables, mode 0600)" in lines


def test_the_pods_proxy_settings_win(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    s = session(monkeypatch, tmp_path, "--", "x", pod_env={"https_proxy": "http://pod:1"})
    env, lines = process_env(s)
    assert env["https_proxy"] == "http://pod:1"
    assert not {"HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "NO_PROXY", "no_proxy",
                "MOCKYARD_DEV_PROXY"} & set(env)
    assert "note: the Deployment sets https_proxy: programs the process starts use" in lines


def test_agent_configuration(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from mockyard.core import portforward
    from mockyard.devbridge import run

    class Started:
        def __init__(self, *args: Any, **_: Any) -> None:
            self.cfg, self.local = args[0], {7070: 1234}

        def start(self) -> bool:
            return True

    monkeypatch.setattr(portforward, "PortForward", Started)
    monkeypatch.setattr(run, "AgentThread", Started)
    record = SimpleNamespace(clusters={})

    def cfg(*argv: str) -> Any:
        s = session(monkeypatch, tmp_path, *argv)
        monkeypatch.setenv("HTTPS_PROXY", "http://corp:3128")
        s.h = SimpleNamespace(key="hub", kubeconfig=tmp_path / "k")
        s._connect(SimpleNamespace(bridge="b", agent_port=7070), {}, "t", record)
        return s.agent.cfg

    c = cfg("--direct", "a.example, *.b", "--block-unknown-hosts")
    assert c.direct == ["a.example", "*.b"] and c.block and c.upstreams.https.name == "corp:3128"
    assert not cfg().block
    monkeypatch.setenv("MOCKYARD_DEV_BLOCK", "1")
    assert cfg().block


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
