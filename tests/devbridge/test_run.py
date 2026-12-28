"""``python -m mockyard.devbridge.run``: agent + command, env files, teardown, failures."""

from __future__ import annotations

import os
import signal
import subprocess
import textwrap
import time
from pathlib import Path

import pytest

from mockyard.devbridge import PRELOAD_DIR
from mockyard.devbridge.agent import running_agent_pid
from mockyard.devbridge.run import read_env_file

from .conftest import LAPTOP, PY, Proc, free_port, shell_env, wait_for

pytestmark = pytest.mark.timeout(60)


def run_argv(lab, *extra: str) -> list[str]:
    argv = [PY, LAPTOP, "mockyard.devbridge.run", *lab.agent_argv(), "--connect-timeout", "10"]
    return argv + list(extra)


def script(tmp: Path, code: str) -> str:
    p = tmp / f"cmd-{time.monotonic_ns()}.py"
    p.write_text(textwrap.dedent(code))
    return str(p)


def clean_env() -> dict[str, str]:
    return {k: v for k, v in shell_env().items() if k != "PYTHONPATH"}


def test_runs_the_command_and_tears_down(make_lab, tmp_path) -> None:
    svc, app_port = free_port(), free_port()
    lab = make_lab(ports={svc: app_port})
    lab.start_server()
    cmd = script(tmp_path, f"""
        import os, socket, sys, threading, urllib.request
        print("env", os.environ["PYTHONPATH"].split(os.pathsep)[0],
              os.environ["HTTP_PROXY"] == os.environ["https_proxy"] == os.environ["grpc_proxy"],
              "ALL_PROXY" in os.environ, os.environ["NO_PROXY"])
        print("out", urllib.request.urlopen("http://catalog.corp.test/x", timeout=10).status)
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", {app_port}))
        srv.listen()
        def ask():
            c = socket.create_connection(("127.0.0.1", {svc}), 10)
            print("in", c.recv(100).decode().strip(), flush=True)
        t = threading.Thread(target=ask)
        t.start()
        conn, _ = srv.accept()
        conn.sendall(b"inbound ok\\n")
        conn.close()
        t.join()
        sys.stderr.write("to stderr\\n")
        sys.exit(3)
    """)
    p = subprocess.run(run_argv(lab, "--", PY, cmd), capture_output=True, text=True, timeout=40,
                       env=clean_env())
    assert p.returncode == 3, p.stderr
    lines = p.stdout.splitlines()
    env_line = next(ln for ln in lines if ln.startswith("env")).split()
    assert env_line[1] == str(PRELOAD_DIR)
    assert env_line[2:5] == ["True", "False", "localhost,127.0.0.1,::1"]  # never ALL_PROXY
    assert "programs the process starts (git, kubectl, curl) reach the cluster" in p.stderr
    assert "out 200" in lines and "in inbound ok" in lines
    assert "to stderr" in p.stderr
    assert running_agent_pid(lab.session) is None
    assert not (lab.session / "agent.sock").exists()


def test_forwards_sigterm_and_returns_the_status(make_lab, tmp_path) -> None:
    lab = make_lab()
    lab.start_server()
    cmd = script(tmp_path, """
        import signal, sys, time
        def bye(*_):
            print("got SIGTERM", flush=True)
            sys.exit(7)
        signal.signal(signal.SIGTERM, bye)
        print("CHILD-READY", flush=True)
        time.sleep(60)
    """)
    proc = Proc("run", run_argv(lab, "--", PY, "-u", cmd), lab.workdir / "run.log",
                env={"PYTHONPATH": ""})
    lab.procs.append(proc)
    wait_for(lambda: "CHILD-READY" in proc.text(), 15, "command start")
    os.kill(proc.popen.pid, signal.SIGTERM)  # only the run process, not its group
    code = proc.popen.wait(15)
    assert code == 7, proc.text()
    assert "got SIGTERM" in proc.text()
    assert running_agent_pid(lab.session) is None


def test_forwards_sigint_sent_by_pid_and_returns_the_status(make_lab, tmp_path) -> None:
    """SIGINT sent to the run process alone (an IDE's stop button, `kill -INT`), not by the
    terminal, reaches the command, and run exits with the command's status."""
    lab = make_lab()
    lab.start_server()
    cmd = script(tmp_path, """
        import signal, sys, time
        def bye(*_):
            print("got SIGINT", flush=True)
            sys.exit(5)
        signal.signal(signal.SIGINT, bye)
        print("CHILD-READY", flush=True)
        time.sleep(60)
    """)
    proc = Proc("run", run_argv(lab, "--", PY, "-u", cmd), lab.workdir / "run.log",
                env={"PYTHONPATH": ""})
    lab.procs.append(proc)
    wait_for(lambda: "CHILD-READY" in proc.text(), 15, "command start")
    os.kill(proc.popen.pid, signal.SIGINT)  # only the run process, not its group
    code = proc.popen.wait(15)
    assert code == 5, proc.text()
    assert "got SIGINT" in proc.text()
    assert running_agent_pid(lab.session) is None


def test_server_unreachable(make_lab, tmp_path) -> None:
    lab = make_lab()
    lab.server_port = free_port()
    t = time.monotonic()
    p = subprocess.run([*run_argv(lab, "--", PY, "-c", "print('never')")[:-4],
                        "--connect-timeout", "1.5", "--", PY, "-c", "print('never')"],
                       capture_output=True, text=True, timeout=30, env=clean_env())
    assert p.returncode == 2
    assert "never" not in p.stdout
    assert "cannot reach the dev bridge server at 127.0.0.1:" in p.stderr
    assert "port-forward running?" in p.stderr
    assert time.monotonic() - t < 10


def test_agent_already_running_for_session(lab) -> None:
    p = subprocess.run(run_argv(lab, "--", PY, "-c", "print('never')"), capture_output=True,
                       text=True, timeout=30, env=clean_env())
    assert p.returncode == 2
    assert f"an agent is already running for this session (pid {lab.agent.popen.pid}" in p.stderr


def test_env_file_for_an_application_started_separately(make_lab, tmp_path) -> None:
    lab = make_lab()
    lab.start_server()
    env_file = tmp_path / "dev.env"
    runner = Proc("run", run_argv(lab, "--env-file", str(env_file), "--proxy-env",
                                  "--direct", "pypi.corp.example"),
                  lab.workdir / "run-agent.log", env={"PYTHONPATH": ""})
    lab.procs.append(runner)
    wait_for(env_file.exists, 15, "env file")
    env = read_env_file(env_file)
    assert env["PYTHONPATH"] == str(PRELOAD_DIR)
    assert env["MOCKYARD_DEV_HIDE"] == "uvloop"
    assert env["MOCKYARD_DEV_DIRECT"] == "pypi.corp.example"
    assert env["HTTP_PROXY"] == env["grpc_proxy"]
    assert env["NO_PROXY"] == "localhost,127.0.0.1,::1"  # --direct is the agent's to apply
    app = subprocess.run([PY, "-c", "import urllib.request; print(urllib.request.urlopen("
                                    "'http://catalog.corp.test/ide', timeout=10).status)"],
                         env={**clean_env(), **env}, capture_output=True, text=True, timeout=30)
    assert app.stdout.strip() == "200", app.stderr
    os.kill(runner.popen.pid, signal.SIGTERM)
    assert runner.popen.wait(15) == 0
    assert running_agent_pid(lab.session) is None


def test_detach_and_stop(make_lab, tmp_path) -> None:
    lab = make_lab()
    lab.start_server()
    env_file = tmp_path / "detached.env"
    p = subprocess.run(run_argv(lab, "--detach", "--env-file", str(env_file)),
                       capture_output=True, text=True, timeout=30, env=clean_env())
    try:
        assert p.returncode == 0, p.stderr
        assert "agent running in the background" in p.stderr
        pid = running_agent_pid(lab.session)
        assert pid
        env = read_env_file(env_file)
        out = subprocess.run([PY, "-c", "import socket; print(socket.gethostbyname('gate'))"],
                             env={**clean_env(), **env}, capture_output=True, text=True,
                             timeout=30)
        assert out.stdout.startswith("198.1"), out.stderr
    finally:
        stop = subprocess.run(run_argv(lab, "--stop"), capture_output=True, text=True,
                              timeout=30, env=clean_env())
    assert stop.returncode == 0, stop.stderr
    assert running_agent_pid(lab.session) is None
    with pytest.raises(OSError):
        os.kill(pid, 0)


def test_command_not_found(make_lab) -> None:
    lab = make_lab()
    lab.start_server()
    p = subprocess.run(run_argv(lab, "--", "/nonexistent/program"), capture_output=True,
                       text=True, timeout=30, env=clean_env())
    assert p.returncode == 127
    assert "cannot start /nonexistent/program" in p.stderr
    assert running_agent_pid(lab.session) is None


def test_bad_arguments() -> None:
    p = subprocess.run([PY, "-m", "mockyard.devbridge.run", "--server", "nohost",
                        "--", "true"], capture_output=True, text=True, timeout=30)
    assert p.returncode == 2 and "invalid --server 'nohost'" in p.stderr
    p = subprocess.run([PY, "-m", "mockyard.devbridge.run", "--server", "h:1", "--port",
                        "80:x", "--", "true"], capture_output=True, text=True, timeout=30)
    assert p.returncode == 2 and "invalid --port '80:x'" in p.stderr
