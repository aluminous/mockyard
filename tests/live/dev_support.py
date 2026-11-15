"""Support for the `mockyard dev` live tests: the laptop process, its logs, measurements."""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from live_support import REPO, python_pod

from mockyard.cluster import Environment

NAMED_CLI = REPO / "tests" / "live" / "named_cli.py"
STALL = REPO / "tests" / "live" / "standin_stall.py"
MATRIX_PYTHON = REPO / ".tools" / "devbridge-matrix" / "venv" / "bin" / "python"
STANDIN = ["python", "-m", "mockyard.standin", "-v"]


def mockyard(env: Environment, *argv: str, timeout: float = 600) -> subprocess.CompletedProcess:
    """`mockyard <argv>` against this environment (renamed), from another process."""
    assert env.topology.source is not None
    return subprocess.run(
        [sys.executable, str(NAMED_CLI), env.name, *argv[:1], "-f", str(env.topology.source),
         "--workspace", str(REPO), *argv[1:]],
        capture_output=True, text=True, timeout=timeout, cwd=REPO)


def port_free(port: int) -> bool:
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # TIME_WAIT is fine
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


class LaptopApp:
    """`mockyard dev <workload> -- <command>` as a separate process (its own session, so the
    test can signal it like a terminal or an IDE would)."""

    def __init__(self, env: Environment, command: list[str], *, workload: str = "release-api",
                 namespace: str = "app", cluster: str | None = None,
                 extra: list[str] | None = None, tag: str = "dev") -> None:
        self.env = env
        self.command = command
        self.workload = workload
        self.namespace = namespace
        self.cluster = cluster or env.hub.key
        self.extra = list(extra or [])
        self.log_path = env.layout.root / f"laptop-{tag}.log"
        self.proc: subprocess.Popen[bytes] | None = None
        self.takeover_s: float | None = None
        self.wall_takeover_s: float | None = None

    @property
    def session_dir(self) -> Path:
        return self.env.dev_dir(self.cluster, self.namespace, self.workload)

    def session(self) -> dict[str, Any]:
        try:
            return dict(json.loads((self.session_dir / "dev.json").read_text()))
        except (OSError, ValueError):
            return {}

    def start(self, timeout: float = 180) -> LaptopApp:
        assert self.env.topology.source is not None
        argv = [sys.executable, str(NAMED_CLI), self.env.name, "dev", self.workload, "-n",
                self.namespace, "-f", str(self.env.topology.source), "--workspace", str(REPO),
                *(["--cluster", self.cluster] if self.cluster != self.env.hub.key else []),
                *self.extra, "--", *self.command]
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        log = open(self.log_path, "wb")  # noqa: SIM115 - the child writes to it
        t0 = time.monotonic()
        self.proc = subprocess.Popen(
            argv, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, cwd=REPO,
            start_new_session=True,
            env={**os.environ, "PYTHONUNBUFFERED": "1", "MOCKYARD_DEV_VERBOSE": "1"})
        log.close()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            m = re.search(r"taken over in ([\d.]+)s", self.text())
            if m:
                self.takeover_s = float(m.group(1))
                self.wall_takeover_s = round(time.monotonic() - t0, 1)
                return self
            if self.proc.poll() is not None:
                raise AssertionError(f"mockyard dev exited {self.proc.returncode}:\n"
                                     + self.tail())
            time.sleep(0.2)
        raise AssertionError("mockyard dev did not take over in time:\n" + self.tail())

    def text(self) -> str:
        try:
            return self.log_path.read_text(errors="replace")
        except OSError:
            return ""

    def tail(self, n: int = 30) -> str:
        return "\n".join(self.text().splitlines()[-n:])

    def json_lines(self) -> list[dict[str, Any]]:
        out = []
        for line in self.text().splitlines():
            if line.startswith("{"):
                with contextlib.suppress(ValueError):
                    out.append(json.loads(line))
        return out

    def wait_listening(self, port: int = 8080, timeout: float = 60) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port),
                                                                        timeout=1):
                return
            time.sleep(0.2)
        raise AssertionError(f"the laptop process does not listen on {port}:\n{self.tail()}")

    def stop(self, sig: int = signal.SIGINT, timeout: float = 300) -> float:
        """Signal `mockyard dev` (as `kill -INT` would); returns the restore seconds it
        printed."""
        assert self.proc is not None
        self.proc.send_signal(sig)
        return self.wait_exit(timeout)

    def wait_exit(self, timeout: float = 300) -> float:
        assert self.proc is not None
        try:
            self.proc.wait(timeout)
        except subprocess.TimeoutExpired:
            raise AssertionError("mockyard dev did not exit:\n" + self.tail()) from None
        m = re.search(r"restored \S+: \d+ replica\(s\) Ready in ([\d.]+)s", self.text())
        assert m, self.tail()
        return float(m.group(1))

    def kill9(self, *, janitor: bool) -> dict[str, Any]:
        """SIGKILL `mockyard dev` (and first its janitor when `janitor`: as if the laptop lost
        power). Returns the session file as it was."""
        assert self.proc is not None
        s = self.session()
        if janitor and s.get("janitor_pid"):
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(s["janitor_pid"]), signal.SIGKILL)
        self.proc.kill()
        self.proc.wait(10)
        return s

    @staticmethod
    def kill_leftovers(s: dict[str, Any]) -> None:
        """What a SIGKILLed `mockyard dev` leaves when its janitor is gone too."""
        pids = [int(s.get(k) or 0) for k in ("command_pid", "forward_pid")]
        for pid in pids:
            if pid:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + 15
        for pid in pids:
            while pid and time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.1)

    def close(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGINT)
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.proc.wait(120)


def bridge_log(env: Environment, cluster: str, namespace: str = "app",
               pod: str = "release-api-mockyard-dev") -> list[dict[str, Any]]:
    h = env.cluster(cluster)
    out = h.kubectl.run("logs", pod, "-n", namespace, check=False).stdout
    events = []
    for line in out.splitlines():
        with contextlib.suppress(ValueError):
            events.append(json.loads(line))
    return events


def app_pods(env: Environment, cluster: str, namespace: str = "app") -> list[str]:
    h = env.cluster(cluster)
    out = h.kubectl.run("get", "pods", "-n", namespace, "-l",
                        "app.kubernetes.io/name=release-api,!mockyard.dev/bridge", "-o",
                        "jsonpath={.items[*].metadata.name}").stdout
    return out.split()


def inbound_latency(env: Environment, url: str, n: int = 40) -> dict[str, float]:
    """Milliseconds per HTTP GET from a fresh pod in the hub (a new connection each)."""
    code = (
        "import json,time,urllib.request\n"
        f"u={url!r}\n"
        "urllib.request.urlopen(u, timeout=30).read()\n"
        "lat=[]\n"
        f"for i in range({n}):\n"
        "    t=time.perf_counter(); urllib.request.urlopen(u, timeout=30).read()\n"
        "    lat.append((time.perf_counter()-t)*1000)\n"
        "lat.sort()\n"
        "print(json.dumps({'p50': round(lat[len(lat)//2],1), "
        "'p95': round(lat[int(len(lat)*0.95)],1), 'max': round(lat[-1],1)}))\n"
    )
    out = python_pod(env.hub.kubectl, "default", code, prefix="lat")
    return dict(json.loads(out.strip().splitlines()[-1]))


def outbound_routes(text: str) -> dict[str, str]:
    """`resolve NAME -> ADDR` lines of the preload (MOCKYARD_DEV_VERBOSE=1): name -> address."""
    out = {}
    for m in re.finditer(r"resolve (\S+) -> (\S+)", text):
        out[m.group(1)] = m.group(2)
    return out
