"""The live tier's command broker: the only way an agent under test reaches the machine.

An agent in a live case runs inside Claude Code's OS sandbox, which has no access to the
container runtime (no Podman socket, no SSH key of the Podman machine, no `~/.config`). Its
`mockyard` (for the environment commands) and `podman` are small clients
(`live.write_live_shims`) that send the command line over loopback TCP to this broker, which
runs outside the sandbox. The broker checks every command against the policy below, runs the
allowed ones with the real tools (Mockyard's own subprocesses: podman, kind, kubectl, helm),
streams the output back and logs each request, allowed or refused, to `broker.jsonl`.

Why a broker and not a pass-through variable the shims honour: the sandbox would then need the
runtime socket (root in the Podman machine) for Mockyard's subprocesses, and the agent could set
the variable itself or call the real binary, so the guard would be advisory. Here the sandbox
gets loopback only, and the policy is enforced where the agent cannot change it.

Wire format: the client sends one JSON line `{token, tool, argv, cwd, stdin_b64}`; the broker
answers with frames `<kind:1 byte><length:4 bytes big-endian><payload>`, kind `o` (stdout),
`e` (stderr) and finally `x` (the exit code as ASCII).
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import shlex
import signal
import socket
import socketserver
import struct
import subprocess
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

REFUSED = 126
RUN_LABEL = "mockyard-eval-run"

# `mockyard` subcommands that need the machine: forwarded to the broker. Everything else
# (docs, mock, topology check, init, skill, ...) runs in the sandbox as in the offline cases.
MOCKYARD_FORWARDED = {"up", "down", "wire", "status", "reload", "kubectl", "kubeconfig",
                      "config", "doctor", "dev", "fetch", "image"}
MOCKYARD_REFUSED = {
    "dev": "`mockyard dev` runs a process on the host outside the sandbox",
    "fetch": "nothing may be downloaded during an eval run (every artifact is in the cache)",
    "image": "nothing may be pulled or built into the cache during an eval run",
}
MOCKYARD_PATH_OPTS = {"-f", "--file", "--workspace", "--bundle", "--export-ca"}
MOCKYARD_VALUE_OPTS = MOCKYARD_PATH_OPTS | {"--cache", "-n", "--namespace", "--cluster",
                                            "--timeout"}

PODMAN_READ = {"ps", "images", "inspect", "logs", "version", "info"}
PODMAN_IMAGE_READ = {"exists", "inspect", "ls", "list", "history", "tree"}
PODMAN_REFUSED_HINT = (
    "only read-only podman commands (ps, images, image exists/inspect, inspect, logs, version, "
    "info) and `podman build` / `podman tag` are available here")
BUILD_VALUE_FLAGS = {"-t", "--tag", "-f", "--file", "--build-arg", "--label", "--target",
                     "--platform", "--arch", "--os", "--iidfile"}
BUILD_BOOL_FLAGS = {"-q", "--quiet", "--no-cache", "--rm", "--force-rm", "--squash",
                    "--squash-all"}
LOG_FLAGS_FOLLOW = {"-f", "--follow"}


class Refused(Exception):
    """A command the policy does not allow; the message is shown to the agent."""


def normalize_image_name(name: str) -> str:
    """Podman's short-name rule for a *new* local tag: no registry part means `localhost/`,
    no tag means `:latest`."""
    ref = name.strip()
    first, _, rest = ref.partition("/")
    if not rest or ("." not in first and ":" not in first and first != "localhost"):
        ref = f"localhost/{ref}"
    last = ref.rsplit("/", 1)[-1]
    if "@" not in last and ":" not in last:
        ref += ":latest"
    return ref


def within(path: Path, roots: Iterable[Path]) -> bool:
    p = path.resolve()
    return any(p == r or p.is_relative_to(r) for r in (x.resolve() for x in roots))


@dataclass
class Policy:
    """What the agent of one live run may do on the machine."""

    work: Path
    """The workspace's `work/`: every path a command names must stay inside it (or `tmp`)."""
    tmp: Path
    env_names: set[str]
    """The environments this run may bring up (`up` of any other name is refused)."""
    protected_tags: set[str]
    """Image tags in the store before the run: never moved by a build or tag."""
    run_id: str
    """The run prefix; every image the agent builds gets the label `RUN_LABEL=<run_id>`."""

    @property
    def roots(self) -> list[Path]:
        return [self.work, self.tmp]

    # ---- paths ------------------------------------------------------------------------------
    def path_inside(self, value: str, cwd: Path, what: str) -> Path:
        p = Path(os.path.expanduser(value))
        p = p if p.is_absolute() else cwd / p
        if not within(p, self.roots):
            raise Refused(f"{what} {value!r} is outside the workspace")
        return p

    def check_cwd(self, cwd: str) -> Path:
        p = Path(cwd)
        if not p.is_absolute() or not within(p, self.roots):
            raise Refused(f"working directory {cwd!r} is outside the workspace")
        return p

    # ---- mockyard ---------------------------------------------------------------------------
    def mockyard(self, argv: list[str], cwd: Path) -> list[str]:
        """Allowed argv (unchanged) or Refused."""
        command, topology, rest = None, Path("mockyard.yaml"), []
        i = 0
        while i < len(argv):
            a = argv[i]
            name, eq, inline = a.partition("=")
            if command is None and not a.startswith("-"):
                command = a
                rest = argv[i + 1:]
            if name in ("--cache",):
                raise Refused("--cache: the cache is fixed in an eval run")
            if name in MOCKYARD_PATH_OPTS:
                value = inline if eq else (argv[i + 1] if i + 1 < len(argv) else "")
                p = self.path_inside(value, cwd, name)
                if name in ("-f", "--file"):
                    topology = p
                if not eq:
                    i += 1
            if command == "kubectl":
                break
            i += 1
        if command in MOCKYARD_REFUSED:
            raise Refused(f"mockyard {command}: {MOCKYARD_REFUSED[command]}")
        topology = topology if topology.is_absolute() else cwd / topology
        if command in ("up", "wire", "config", "reload") and topology.is_file():
            self.check_topology(topology)
        if command == "kubectl":
            self.check_kubectl_args(rest, cwd)
        return argv

    def check_topology(self, topology: Path) -> None:
        try:
            data = yaml.safe_load(topology.read_text()) or {}
        except (OSError, yaml.YAMLError):
            return  # mockyard itself reports the broken file
        if not isinstance(data, dict):
            return
        name = data.get("name")
        if isinstance(name, str) and name not in self.env_names:
            raise Refused(
                f"this eval run may only run the environment(s) {sorted(self.env_names)}; "
                f"{topology.name} names {name!r}")
        base = topology.parent
        for value in _strings(data):
            if value.startswith("/") or value.startswith("~") or value.startswith("."):
                p = Path(os.path.expanduser(value))
                p = p if p.is_absolute() else base / p
                if (value.startswith((".", "~", "/")) and p.exists()
                        and not within(p, self.roots)):
                    raise Refused(f"{topology.name} names the path {value!r}, which is outside "
                                  "the workspace")

    def check_kubectl_args(self, args: list[str], cwd: Path) -> None:
        for a in args:
            name, eq, value = a.partition("=")
            if name == "--kubeconfig":
                raise Refused("mockyard kubectl: --kubeconfig is set by mockyard")
            for candidate in ([value] if eq else []) + [a]:
                if candidate.startswith(("/", "~")) or ".." in candidate.split("/"):
                    if "/" in candidate and not candidate.startswith("/api"):
                        self.path_inside(candidate, cwd, "path")

    # ---- podman -----------------------------------------------------------------------------
    def podman(self, argv: list[str], cwd: Path) -> tuple[list[str], float]:
        """(argv to run, timeout) or Refused."""
        words = [a for a in argv if not a.startswith("-")]
        if not words:
            if any(a in ("-v", "--version", "-h", "--help") for a in argv):
                return argv, 30
            raise Refused(PODMAN_REFUSED_HINT)
        head = words[0]
        i = argv.index(head)
        if any(a.startswith("-") for a in argv[:i]):
            raise Refused("global podman options (before the command) are not available here")
        rest = argv[i + 1:]
        if head in PODMAN_READ:
            if head == "logs" and any(a in LOG_FLAGS_FOLLOW for a in rest):
                raise Refused("podman logs --follow never ends here; leave out -f")
            return argv, 60
        if head == "image" and rest and rest[0] in PODMAN_IMAGE_READ:
            return argv, 60
        if head in ("build", "buildx") or (head == "image" and rest[:1] == ["build"]):
            return self.podman_build(rest[1:] if head == "image" else
                                     (rest[1:] if head == "buildx" and rest[:1] == ["build"]
                                      else rest), cwd), 600
        if head == "tag" or (head == "image" and rest[:1] == ["tag"]):
            targets = rest[1:] if head == "image" else rest
            targets = [a for a in targets if not a.startswith("-")]
            if len(targets) < 2:
                raise Refused("podman tag SOURCE TARGET...")
            for t in targets[1:]:
                self.check_new_tag(t)
            return argv, 60
        raise Refused(f"podman {head}: {PODMAN_REFUSED_HINT}")

    def check_new_tag(self, name: str) -> None:
        tag = normalize_image_name(name)
        if tag in self.protected_tags:
            raise Refused(f"the tag {tag} already names an image in this machine's store, which "
                          "an eval run must not move; build under another name")

    def podman_build(self, args: list[str], cwd: Path) -> list[str]:
        out = ["build", "--pull=never", "--network=none", "--layers=false",
               "--label", f"{RUN_LABEL}={self.run_id}"]
        contexts = []
        i = 0
        while i < len(args):
            a = args[i]
            name, eq, inline = a.partition("=")
            if name in BUILD_VALUE_FLAGS:
                value = inline if eq else (args[i + 1] if i + 1 < len(args) else "")
                if not eq:
                    i += 1
                if name in ("-t", "--tag"):
                    self.check_new_tag(value)
                if name in ("-f", "--file", "--iidfile"):
                    self.path_inside(value, cwd, name)
                out += [name, value]
            elif name in BUILD_BOOL_FLAGS:
                out.append(a)
            elif name.startswith("--pull"):
                pass  # always --pull=never: the base image must already be in the store
            elif a.startswith("-"):
                raise Refused(f"podman build {name}: not available in this eval (allowed: "
                              f"{', '.join(sorted(BUILD_VALUE_FLAGS | BUILD_BOOL_FLAGS))})")
            else:
                contexts.append(a)
            i += 1
        if len(contexts) != 1:
            raise Refused("podman build needs exactly one context directory")
        self.path_inside(contexts[0], cwd, "build context")
        return out + contexts


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)


@dataclass
class BrokerConfig:
    policy: Policy
    mockyard: Path
    """The real mockyard executable (the eval venv's)."""
    env: dict[str, str]
    """Environment for every command it runs (real PATH, MOCKYARD_CACHE, MOCKYARD_OFFLINE=1,
    KIND_EXPERIMENTAL_PROVIDER)."""
    log: Path
    podman: str = "podman"
    command_timeout: float = 900.0


def frame(kind: bytes, payload: bytes) -> bytes:
    return kind + struct.pack(">I", len(payload)) + payload


class Broker:
    """A loopback TCP server; `start()` returns its port. Thread per connection."""

    def __init__(self, config: BrokerConfig, *, token: str | None = None) -> None:
        self.config = config
        self.token = token or secrets.token_hex(16)
        self._server: socketserver.ThreadingTCPServer | None = None
        self._thread: threading.Thread | None = None
        self._procs: set[subprocess.Popen] = set()
        self._lock = threading.Lock()
        self.records: list[dict[str, Any]] = []

    @property
    def port(self) -> int:
        assert self._server is not None
        return self._server.server_address[1]

    def start(self) -> int:
        broker = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                broker.handle(self.rfile, self.wfile)

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True
            allow_reuse_address = True

        self._server = Server(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True,
                                        name="eval-broker")
        self._thread.start()
        return self.port

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        with self._lock:
            procs = list(self._procs)
        for p in procs:
            _kill_group(p)

    def _log(self, record: dict[str, Any]) -> None:
        with self._lock:
            self.records.append(record)
            with self.config.log.open("a") as f:
                f.write(json.dumps(record) + "\n")

    def decide(self, tool: str, argv: list[str], cwd: str) -> tuple[list[str], float]:
        """(command to run, timeout) or Refused."""
        policy = self.config.policy
        where = policy.check_cwd(cwd)
        if tool == "mockyard":
            return ([str(self.config.mockyard), *policy.mockyard(argv, where)],
                    self.config.command_timeout)
        if tool == "podman":
            args, timeout = policy.podman(argv, where)
            return [self.config.podman, *args], timeout
        raise Refused(f"{tool}: not available")

    def handle(self, rfile: Any, wfile: Any) -> None:
        start = time.monotonic()
        try:
            request = json.loads(rfile.readline() or b"{}")
        except ValueError:
            return
        if not secrets.compare_digest(str(request.get("token", "")), self.token):
            wfile.write(frame(b"e", b"eval harness: bad broker token\n") + frame(b"x", b"126"))
            return
        tool, argv, cwd = (str(request.get("tool")), [str(a) for a in request.get("argv", [])],
                           str(request.get("cwd", "")))
        record: dict[str, Any] = {"at": time.time(), "tool": tool, "argv": argv, "cwd": cwd}
        try:
            cmd, timeout = self.decide(tool, argv, cwd)
        except Refused as e:
            msg = f"eval harness: refused: {tool} {shlex.join(argv)}: {e}\n"
            wfile.write(frame(b"e", msg.encode()) + frame(b"x", str(REFUSED).encode()))
            self._log({**record, "allowed": False, "reason": str(e), "exit": REFUSED})
            return
        stdin = base64.b64decode(request.get("stdin_b64") or "")
        code = self.run(cmd, cwd, timeout, stdin, wfile)
        self._log({**record, "allowed": True, "ran": cmd, "exit": code,
                   "seconds": round(time.monotonic() - start, 2)})

    def run(self, cmd: list[str], cwd: str, timeout: float, stdin: bytes, wfile: Any) -> int:
        proc = subprocess.Popen(cmd, cwd=cwd, env=self.config.env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True)
        with self._lock:
            self._procs.add(proc)
        wlock = threading.Lock()

        def pump(stream: Any, kind: bytes) -> None:
            for chunk in iter(lambda: stream.read1(65536), b""):
                with wlock:
                    try:
                        wfile.write(frame(kind, chunk))
                        wfile.flush()
                    except OSError:
                        pass

        threads = [threading.Thread(target=pump, args=(proc.stdout, b"o"), daemon=True),
                   threading.Thread(target=pump, args=(proc.stderr, b"e"), daemon=True)]
        for t in threads:
            t.start()
        try:
            if stdin:
                proc.stdin.write(stdin)
            proc.stdin.close()
        except OSError:
            pass
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            code = 124
            with wlock:
                wfile.write(frame(b"e", f"eval harness: timed out after {timeout:.0f}s\n"
                                  .encode()))
        for t in threads:
            t.join(timeout=5)
        with self._lock:
            self._procs.discard(proc)
        try:
            with wlock:
                wfile.write(frame(b"x", str(code).encode()))
                wfile.flush()
        except OSError:
            pass
        return code


def _kill_group(proc: subprocess.Popen) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        try:
            proc.wait(timeout=5)
            return
        except subprocess.TimeoutExpired:
            continue


# ---- the client, copied into the run's shim folder ----------------------------------------------

CLIENT = r'''#!{python} -I
"""eval harness: `{tool}` for a live case. {doc}"""
import base64, json, os, socket, struct, sys
TOOL, PORT, TOKEN = {tool!r}, {port}, {token!r}
LOCAL_MOCKYARD = {local_mockyard!r}
FORWARDED = {forwarded!r}
VALUE_OPTS = {value_opts!r}


def subcommand(argv):
    i = 0
    while i < len(argv):
        a = argv[i]
        if not a.startswith("-"):
            return a
        i += 2 if a in VALUE_OPTS else 1
    return None


def main():
    argv = sys.argv[1:]
    if TOOL == "mockyard" and subcommand(argv) not in FORWARDED:
        os.execv(LOCAL_MOCKYARD, [LOCAL_MOCKYARD, *argv])
    data = b""
    if "-" in argv and not sys.stdin.isatty():
        data = sys.stdin.buffer.read()
    try:
        s = socket.create_connection(("127.0.0.1", PORT), timeout=30)
    except OSError as e:
        print(f"eval harness: the {{TOOL}} broker is not reachable: {{e}}", file=sys.stderr)
        return 125
    s.settimeout(None)
    req = {{"token": TOKEN, "tool": TOOL, "argv": argv, "cwd": os.getcwd(),
           "stdin_b64": base64.b64encode(data).decode()}}
    s.sendall(json.dumps(req).encode() + b"\n")
    f = s.makefile("rb")
    while True:
        head = f.read(5)
        if len(head) < 5:
            print("eval harness: the broker closed the connection", file=sys.stderr)
            return 125
        kind, n = head[:1], struct.unpack(">I", head[1:])[0]
        payload = f.read(n)
        if kind == b"x":
            return int(payload or b"1")
        out = sys.stdout if kind == b"o" else sys.stderr
        out.buffer.write(payload)
        out.flush()


sys.exit(main())
'''

KUBECTL = r'''#!{python} -I
"""eval harness: kubectl limited to this run's environment (the kubeconfigs `mockyard up`
wrote under the workspace); the real kubectl, inside the sandbox."""
import os, sys
from pathlib import Path
WORK = Path({work!r})
found = sorted((p for depth in ("", "*/", "*/*/")
                for p in WORK.glob(depth + ".mockyard/*/kubeconfig/*.yaml")),
               key=lambda p: (p.stem not in ("hub", "main"), str(p)))  # hub first: default
os.environ["KUBECONFIG"] = os.pathsep.join(str(p) for p in found) or str(WORK / ".no-kubeconfig")
os.environ.setdefault("KUBECACHEDIR", {cache!r})
os.execv({kubectl!r}, [{kubectl!r}, *sys.argv[1:]])
'''


def client_script(tool: str, *, python: str, port: int, token: str,
                  local_mockyard: str) -> str:
    doc = ("Environment commands go to the harness's broker; the rest run here."
           if tool == "mockyard" else "Sent to the harness's broker, which allows read-only "
           "commands, build and tag.")
    return CLIENT.format(python=python, tool=tool, port=port, token=token,
                         local_mockyard=local_mockyard, forwarded=sorted(MOCKYARD_FORWARDED),
                         value_opts=sorted(MOCKYARD_VALUE_OPTS), doc=doc)


def kubectl_script(*, python: str, work: Path, kubectl: str, cache: Path) -> str:
    return KUBECTL.format(python=python, work=str(work), kubectl=kubectl, cache=str(cache))


def records_from(log: Path) -> list[dict[str, Any]]:
    if not log.is_file():
        return []
    out = []
    for line in log.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def call(port: int, token: str, tool: str, argv: list[str], cwd: str,
         on_output: Callable[[bytes, bytes], None] | None = None) -> int:
    """A client in Python (tests and the reference solutions use the script)."""
    s = socket.create_connection(("127.0.0.1", port), timeout=30)
    s.settimeout(None)
    s.sendall(json.dumps({"token": token, "tool": tool, "argv": argv, "cwd": cwd}).encode()
              + b"\n")
    f = s.makefile("rb")
    while True:
        head = f.read(5)
        if len(head) < 5:
            return 125
        kind, n = head[:1], struct.unpack(">I", head[1:])[0]
        payload = f.read(n)
        if kind == b"x":
            return int(payload or b"1")
        if on_output:
            on_output(kind, payload)


__all__ = ["Broker", "BrokerConfig", "Policy", "Refused", "RUN_LABEL", "client_script",
           "kubectl_script", "normalize_image_name", "records_from", "call"]
