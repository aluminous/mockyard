"""Run a command with the dev bridge: agent + application in one step.

    python -m mockyard.devbridge.run --server HOST:PORT [--port SERVICE:LOCAL ...]
        [--env-file PATH] [--hide MODULES] [--direct NAMES] [--no-proxy-env]
        [--block-unknown-hosts] [--detach | --stop] [-- COMMAND ...]

With a command: starts the agent, waits until it reaches the server, runs the command with the
bridge environment (stdio passed through, SIGTERM/SIGHUP/SIGQUIT/SIGUSR1/SIGUSR2 forwarded, and
SIGINT when it was not sent by the terminal, whose Ctrl-C reaches the command directly), exits
with the command's status and stops the agent.

Without a command: writes the environment to ``--env-file`` (for an IDE run configuration) and
keeps the agent running in the foreground until interrupted. ``--detach`` starts the agent in the
background instead (log in the session directory) and returns; ``--stop`` stops it.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mockyard.devbridge import PRELOAD_DIR, agent
from mockyard.devbridge.agent import AgentConfig

DEFAULT_CONNECT_TIMEOUT = 15.0
FORWARDED_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT, signal.SIGUSR1,
                     signal.SIGUSR2)


def say(msg: str) -> None:
    print(f"[mockyard-dev] {msg}", file=sys.stderr, flush=True)


def bridge_env(control_socket: Path | str, proxy_port: int, *, hide: str = "uvloop",
               direct: str = "", proxy_env: bool = True, upstream: bool = False,
               block: bool = False, base_pythonpath: str | None = None) -> dict[str, str]:
    """The variables a bridged process needs (all harmless for non-Python programs).

    ``proxy_env`` sends the programs it starts through the agent's proxy. The Python process
    itself does not use that proxy (``MOCKYARD_DEV_PROXY`` tells the preload which one to
    ignore), except with an ``upstream`` proxy, which only the agent's proxy chains to."""
    pythonpath = str(PRELOAD_DIR)
    if base_pythonpath:
        pythonpath += os.pathsep + base_pythonpath
    proxy = f"http://127.0.0.1:{proxy_port}"
    env = {"PYTHONPATH": pythonpath, "MOCKYARD_DEV_CONTROL": str(control_socket),
           "MOCKYARD_DEV_HIDE": hide, "grpc_proxy": proxy}
    if direct:
        env["MOCKYARD_DEV_DIRECT"] = direct
    if block:
        env["MOCKYARD_DEV_BLOCK"] = "1"
    if proxy_env:
        # Loopback only: the shell's own NO_PROXY may list .svc or 10.0.0.0/8, and those would
        # miss the bridge. The agent applies --direct and the shell's NO_PROXY itself.
        no_proxy = "localhost,127.0.0.1,::1"
        env.update({"HTTP_PROXY": proxy, "HTTPS_PROXY": proxy, "http_proxy": proxy,
                    "https_proxy": proxy, "NO_PROXY": no_proxy, "no_proxy": no_proxy})
        if not upstream:
            env["MOCKYARD_DEV_PROXY"] = proxy
    return env


def mode_lines(proxy_env: bool, block: bool) -> list[str]:
    """What to print at start about child programs and blocking."""
    lines = []
    if proxy_env:
        lines.append("programs the process starts (git, kubectl, curl) reach the cluster through "
                     "HTTP_PROXY/HTTPS_PROXY (--no-proxy-env: not set)")
    if block:
        lines.append("connections that are neither for the cluster nor local are refused "
                     "(--block-unknown-hosts); allow one with --direct NAME")
    return lines


def write_env_file(path: Path, env: dict[str, str], *, header: str = "# written by python -m "
                   "mockyard.devbridge.run; valid while its agent runs") -> list[str]:
    """``KEY=VALUE`` lines (VS Code ``envFile``, PyCharm and docker-style env files), mode 0600
    from the start: values may be Secrets. Returns the variables left out because a line cannot
    hold their value (line breaks, as in a PEM key, or quotes around all of it). Line breaks
    at the end are dropped: a Secret made from a file often has one."""
    lines, left_out = [header], []
    for k, v in env.items():
        v = v.rstrip("\r\n")
        needs_quotes = any(c in v for c in " #'\"\\$`")
        line = f'{k}="{v}"' if needs_quotes and '"' not in v else f"{k}={v}"
        if parse_env(line) == {k: v}:
            lines.append(line)
        else:
            left_out.append(k)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.unlink(missing_ok=True)  # one left by a crash would keep its own mode
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, path)
    return left_out


def left_out_line(path: Path, names: list[str]) -> str:
    return (f"note: not in {path}: {', '.join(names)} (a KEY=VALUE line cannot hold the value, "
            "such as one with line breaks); a command given after `--` gets every variable")


def read_env_file(path: Path) -> dict[str, str]:
    return parse_env(path.read_text())


def parse_env(text: str) -> dict[str, str]:
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        if len(v) >= 2 and v[0] == v[-1] == '"':
            v = v[1:-1]
        out[k] = v
    return out


class AgentThread:
    """The agent on its own event loop in a thread of this process (it dies with the process)."""

    def __init__(self, cfg: AgentConfig, connect_timeout: float) -> None:
        self.cfg = cfg
        self.connect_timeout = connect_timeout
        self.agent: agent.Agent | None = None
        self.exit_code: int | None = None
        self.ready = threading.Event()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.stop_event: asyncio.Event | None = None
        self.thread = threading.Thread(target=self._main, name="mockyard-dev-agent",
                                       daemon=True)

    def _main(self) -> None:
        async def body() -> int:
            self.loop = asyncio.get_running_loop()
            self.stop_event = asyncio.Event()
            return await agent.run_agent(self.cfg, self.stop_event, self.connect_timeout,
                                         on_ready=self._on_ready)

        try:
            self.exit_code = asyncio.run(body())
        finally:
            self.ready.set()

    def _on_ready(self, a: agent.Agent) -> None:
        self.agent = a
        self.ready.set()

    def start(self) -> bool:
        self.thread.start()
        self.ready.wait()
        return self.agent is not None and self.exit_code is None

    @property
    def failed(self) -> bool:
        return self.exit_code not in (None, 0)

    def stop(self) -> None:
        if self.loop is not None and self.stop_event is not None and self.thread.is_alive():
            with contextlib.suppress(RuntimeError):
                self.loop.call_soon_threadsafe(self.stop_event.set)
        self.thread.join(15)


def _child_status(code: int) -> int:
    return 128 - code if code < 0 else code


def terminal_delivers_sigint() -> bool:
    """True when Ctrl-C in our terminal already reaches the child (same foreground group)."""
    try:
        return os.tcgetpgrp(sys.stdin.fileno()) == os.getpgrp()
    except (OSError, ValueError):
        return False


def watch(done: Callable[[], int | None], agent_thread: AgentThread | None, *,
          say: Callable[[str], None] = say, check: Callable[[], None] | None = None) -> int:
    """Until ``done()`` returns an exit code (a negative one is a signal: 128+N); says once
    when the agent stops and calls ``check`` (other things to report) every 0.3 s."""
    told = False
    while True:
        code = done()
        if code is not None:
            return _child_status(code)
        time.sleep(0.3)
        if agent_thread is not None and agent_thread.failed and not told:
            told = True
            say("the dev bridge agent stopped (see its error above); the process keeps "
                "running without the bridge")
        if check is not None:
            check()


def run_command(command: list[str], env: dict[str, str], agent_thread: AgentThread | None, *,
                say: Callable[[str], None] = say,
                started: Callable[[subprocess.Popen[bytes]], None] | None = None,
                check: Callable[[], None] | None = None) -> int:
    """Run ``command`` (stdio passed through) until it exits; its exit status (127 when it
    cannot start). SIGTERM, SIGHUP, SIGQUIT, SIGUSR1 and SIGUSR2 are forwarded to it, and
    SIGINT unless the terminal delivers it (Ctrl-C reaches the child directly: not twice;
    sent by pid, from an IDE's stop button or ``kill -INT``, it is forwarded). ``started``
    gets the child once it runs; ``check`` as for :func:`watch`."""
    try:
        child = subprocess.Popen(command, env=env)
    except OSError as e:
        say(f"cannot start {shlex.join(command)}: {e.strerror or e}")
        return 127
    if started is not None:
        started(child)
    previous: dict[int, Any] = {}

    def forward(signum: int, _frame: Any) -> None:
        with contextlib.suppress(ProcessLookupError):
            child.send_signal(signum)

    def interrupt(signum: int, frame: Any) -> None:
        if not terminal_delivers_sigint():
            forward(signum, frame)

    for sig in FORWARDED_SIGNALS:
        previous[sig] = signal.signal(sig, forward)
    previous[signal.SIGINT] = signal.signal(signal.SIGINT, interrupt)
    try:
        return watch(child.poll, agent_thread, say=say, check=check)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _stop_detached(session_dir: Path) -> int:
    pid = agent.running_agent_pid(session_dir)
    if pid is None:
        say(f"no agent is running for session {session_dir}")
        return 1
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if agent.running_agent_pid(session_dir) is None:
            say(f"stopped the agent (pid {pid})")
            return 0
        time.sleep(0.1)
    say(f"the agent (pid {pid}) did not stop within 10s")
    return 1


def _detach(a: argparse.Namespace, cfg: AgentConfig, agent_argv: list[str]) -> int:
    cfg.session_dir.mkdir(parents=True, exist_ok=True)
    log_path = cfg.session_dir / "agent.log"
    with open(log_path, "ab") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "mockyard.devbridge.agent", *agent_argv,
             "--session-dir", str(cfg.session_dir),
             "--connect-timeout", str(a.connect_timeout)],
            stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    deadline = time.monotonic() + a.connect_timeout + 5
    status: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            tail = log_path.read_text(errors="replace").strip().splitlines()[-3:]
            say("the agent did not start:\n  " + "\n  ".join(tail))
            return 2
        status = _agent_status(agent.control_socket_path(cfg.session_dir))
        if status and status.get("connected"):
            break
        time.sleep(0.1)
    if not status or not status.get("connected"):
        proc.terminate()
        say(f"the agent did not connect within {a.connect_timeout:g}s; see {log_path}")
        return 2
    env = bridge_env(status["control_socket"], int(status["proxy_port"]), hide=a.hide,
                     direct=a.direct, proxy_env=a.proxy_env, upstream=status["upstream"],
                     block=a.block_unknown_hosts, base_pythonpath=os.environ.get("PYTHONPATH"))
    if a.env_file:
        left_out = write_env_file(a.env_file, env)
        say(f"wrote {a.env_file}")
        if left_out:
            say(left_out_line(a.env_file, left_out))
    for line in [cfg.upstreams.note, *mode_lines(a.proxy_env, a.block_unknown_hosts)]:
        if line:
            say(line)
    say(f"agent running in the background (pid {proc.pid}, log {log_path}); stop it with "
        f"python -m mockyard.devbridge.run --server {a.server} --session-dir "
        f"{shlex.quote(str(cfg.session_dir))} --stop")
    return 0


def _agent_status(path: Path) -> dict[str, Any] | None:
    import json
    import socket as _s

    try:
        with _s.socket(_s.AF_UNIX, _s.SOCK_STREAM) as s:
            s.settimeout(5)
            s.connect(str(path))
            s.sendall(b'{"op": "status"}\n')
            data = b""
            while not data.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
        return json.loads(data)
    except (OSError, ValueError):
        return None


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="python -m mockyard.devbridge.run",
        description="Run a command (or only the agent) with the Mockyard dev bridge.",
        usage="%(prog)s --server HOST:PORT [options] [-- COMMAND ...]")
    agent.add_agent_arguments(ap)
    ap.add_argument("--env-file", type=Path,
                    help="also write the bridge environment to this file (KEY=VALUE lines)")
    ap.add_argument("--hide", default=os.environ.get("MOCKYARD_DEV_HIDE", "uvloop"),
                    help="comma-separated modules the application cannot import "
                         "(MOCKYARD_DEV_HIDE; default uvloop; empty hides nothing)")
    ap.add_argument("--proxy-env", action=argparse.BooleanOptionalAction, default=True,
                    help="set HTTP_PROXY/HTTPS_PROXY/NO_PROXY to the agent's proxy port, for the "
                         "programs the command starts (default: set)")
    ap.add_argument("--connect-timeout", type=float, default=DEFAULT_CONNECT_TIMEOUT,
                    help="seconds to wait for the server before giving up")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--detach", action="store_true",
                      help="start the agent in the background and return (no command)")
    mode.add_argument("--stop", action="store_true",
                      help="stop the background agent of this session")
    return ap


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    command: list[str] = []
    if "--" in argv:
        i = argv.index("--")
        argv, command = argv[:i], argv[i + 1:]
    ap = build_parser()
    a = ap.parse_args(argv)
    try:
        cfg = agent.config_from_args(a)
    except ValueError as e:
        ap.error(str(e))
    if a.stop:
        return _stop_detached(cfg.session_dir)
    if a.detach:
        if command:
            ap.error("--detach takes no command")
        skip = {"--env-file", "--hide", "--connect-timeout", "--session-dir"}
        agent_argv: list[str] = []
        it = iter(argv)
        for item in it:
            name = item.split("=", 1)[0]
            if name in ("--detach", "--proxy-env", "--no-proxy-env"):
                continue
            if name in skip:
                if "=" not in item:
                    next(it, None)
                continue
            agent_argv.append(item)
        return _detach(a, cfg, agent_argv)

    watch = AgentThread(cfg, a.connect_timeout)
    if not watch.start():
        watch.stop()
        return 2
    try:
        assert watch.agent is not None
        env = bridge_env(watch.agent.socket_path, watch.agent.proxy_port, hide=a.hide,
                         direct=a.direct, proxy_env=a.proxy_env,
                         upstream=bool(watch.agent.upstreams), block=a.block_unknown_hosts,
                         base_pythonpath=os.environ.get("PYTHONPATH"))
        for line in mode_lines(a.proxy_env, a.block_unknown_hosts):
            say(line)
        if a.env_file:
            left_out = write_env_file(a.env_file, env)
            say(f"wrote {a.env_file}")
            if left_out:
                say(left_out_line(a.env_file, left_out))
        if command:
            return run_command(command, {**os.environ, **env}, watch)
        say("agent running; press Ctrl-C to stop it")
        stopped = threading.Event()
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, lambda *_: stopped.set())
        while not stopped.wait(0.5):
            if not watch.thread.is_alive():
                return watch.exit_code or 2
        return 0
    finally:
        watch.stop()


if __name__ == "__main__":
    sys.exit(main())
