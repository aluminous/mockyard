from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from mockyard_emulators.core.app import ControlRuntime
from mockyard_emulators.core.journal import Event
from mockyard_emulators.ghes import DomainEvent, GhesEmulator
from mockyard_emulators.ghes.cli import BackgroundGhes, build_local_app
from mockyard_emulators.ghes.client import GhesAdmin

ROOT = Path(__file__).resolve().parents[4]
CONFIG = ROOT / "fixtures" / "ghes" / "config"

ADMIN_TOKEN = "ghp_admin_token_0001"
ALICE_TOKEN = "ghp_alice_token_0002"
BOB_TOKEN = "ghp_bob_token_0003"


def git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "Test Pusher",
            "GIT_AUTHOR_EMAIL": "pusher@acme.test",
            "GIT_COMMITTER_NAME": "Test Pusher",
            "GIT_COMMITTER_EMAIL": "pusher@acme.test",
            "LC_ALL": "C",
        }
    )
    return env


def git(*args: str, cwd: Path | None = None, check: bool = True,
        input: bytes | None = None) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", "-c", "init.defaultBranch=main", "-c", "credential.helper=", *args],
        cwd=cwd,
        env=git_env(),
        capture_output=True,
        text=True,
        timeout=60,
        input=input.decode() if input else None,
    )
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed:\n{proc.stdout}\n{proc.stderr}")
    return proc


@dataclass
class Server:
    url: str
    port: int
    runtime: ControlRuntime
    emulator: GhesEmulator
    data_dir: Path
    domain: list[DomainEvent] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def http(self, token: str | None = ALICE_TOKEN, **kw: Any) -> httpx.Client:
        headers = {"Accept": "application/vnd.github+json"}
        if token:
            headers["Authorization"] = f"token {token}"
        return httpx.Client(base_url=self.url, headers=headers, timeout=30, **kw)

    def api(self, path: str) -> str:
        return f"{self.url}/api/v3{path}"

    def remote(self, repo: str = "acme/app", user: str | None = "alice",
               password: str | None = ALICE_TOKEN, suffix: str = ".git") -> str:
        cred = ""
        if user is not None:
            cred = f"{user}:{password}@" if password else f"{user}@"
        return f"http://{cred}127.0.0.1:{self.port}/{repo}{suffix}"

    def events(self, kind: str | None = None, after: int = 0) -> list[Event]:
        evs = self.runtime.journal.read(after)
        return [e for e in evs if kind is None or e.kind == kind]

    def entity(self, path: str) -> dict[str, Any] | None:
        rec = self.runtime.store.get(path)
        return None if rec is None else dict(rec.state or {})

    def last_seq(self) -> int:
        return self.runtime.journal.last_seq

    def domain_events(self, kind: str | None = None) -> list[DomainEvent]:
        with self.lock:
            return [e for e in self.domain if kind is None or e.kind == kind]


@pytest.fixture(scope="session")
def server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Server]:
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    data = tmp_path_factory.mktemp("ghes-data")
    runtime = ControlRuntime.create()
    emulator = GhesEmulator(data_dir=data, sink=runtime.sink("ghes"), config_dir=CONFIG)
    app = build_local_app(runtime, emulator)
    srv = BackgroundGhes(app)
    handle = Server(srv.url, srv.port, runtime, emulator, data)

    def record(event: DomainEvent) -> None:
        with handle.lock:
            handle.domain.append(event)

    emulator.events.subscribe(record)
    with srv:
        yield handle


@pytest.fixture
def ghes(server: Server) -> Iterator[Server]:
    """The shared server, reset to the seeded state before each test."""
    with GhesAdmin(server.url, token=ADMIN_TOKEN) as admin:
        admin.reset()
    with server.lock:
        server.domain.clear()
    yield server


@pytest.fixture
def admin(ghes: Server) -> Iterator[GhesAdmin]:
    with GhesAdmin(ghes.url, token=ADMIN_TOKEN) as client:
        yield client


# ------------------------------------------------------------------------- webhooks

APP_SECRETS = {"101": "whsec-ci-bot", "102": "whsec-deployer", "103": None}


@dataclass
class Hook:
    path: str
    headers: dict[str, str]
    body: bytes
    payload: dict[str, Any]
    sha1_ok: bool | None
    sha256_ok: bool | None
    received: float

    @property
    def event(self) -> str:
        return self.headers["x-github-event"]

    @property
    def action(self) -> str | None:
        return self.payload.get("action")


class Receiver:
    """A local webhook endpoint: ``/ok`` answers 200, ``/fail`` 500, ``/slow`` sleeps
    ``slow_delay`` then 200. Verifies both HMAC signatures against the app's secret."""

    def __init__(self) -> None:
        import hashlib
        import hmac
        import json as _json
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from urllib.parse import parse_qs

        self.hooks: list[Hook] = []
        self.cond = threading.Condition()
        self.slow_delay = 0.0
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(length)
                headers = {k.lower(): v for k, v in self.headers.items()}
                if headers.get("content-type", "").startswith("application/x-www-form"):
                    payload = _json.loads(parse_qs(body.decode())["payload"][0])
                else:
                    payload = _json.loads(body)
                secret = APP_SECRETS.get(headers.get("x-github-hook-installation-target-id", ""))
                sha1_ok = sha256_ok = None
                if secret:
                    key = secret.encode()
                    sha1_ok = hmac.compare_digest(
                        headers.get("x-hub-signature", ""),
                        "sha1=" + hmac.new(key, body, hashlib.sha1).hexdigest())
                    sha256_ok = hmac.compare_digest(
                        headers.get("x-hub-signature-256", ""),
                        "sha256=" + hmac.new(key, body, hashlib.sha256).hexdigest())
                if self.path.startswith("/slow"):
                    time.sleep(receiver.slow_delay)
                hook = Hook(self.path, headers, body, payload, sha1_ok, sha256_ok,
                            time.monotonic())
                with receiver.cond:
                    receiver.hooks.append(hook)
                    receiver.cond.notify_all()
                status = 500 if self.path.startswith("/fail") else 200
                out = b'{"ok": true}'
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def clear(self) -> None:
        with self.cond:
            self.hooks.clear()
        self.slow_delay = 0.0

    def matching(self, event: str | None = None, action: str | None = None,
                 path: str | None = None) -> list[Hook]:
        with self.cond:
            return [h for h in self.hooks if (event is None or h.event == event)
                    and (action is None or h.action == action)
                    and (path is None or h.path.startswith(path))]

    def wait(self, event: str, action: str | None = None, *, path: str | None = None,
             count: int = 1, timeout: float = 10.0) -> list[Hook]:
        deadline = time.monotonic() + timeout
        with self.cond:
            while True:
                found = [h for h in self.hooks if h.event == event
                         and (action is None or h.action == action)
                         and (path is None or h.path.startswith(path))]
                if len(found) >= count:
                    return found
                left = deadline - time.monotonic()
                if left <= 0:
                    seen = [(h.path, h.event, h.action) for h in self.hooks]
                    raise AssertionError(f"no {count}x {event}/{action} at {path}; got {seen}")
                self.cond.wait(left)

    def close(self) -> None:
        self.server.shutdown()


@pytest.fixture(scope="session")
def receiver() -> Iterator[Receiver]:
    r = Receiver()
    yield r
    r.close()


@pytest.fixture
def hooked(ghes: Server, receiver: Receiver) -> Iterator[Server]:
    """The reset server with ci-bot -> /ok/ci, deployer -> /ok/deploy, ent-auditor ->
    /ok/ent (set through PATCH /app/hook/config, as an App would)."""
    receiver.clear()
    with GhesAdmin(ghes.url, token=ADMIN_TOKEN) as admin:
        admin.set_app_webhook(101, receiver.url("/ok/ci"))
        admin.set_app_webhook(102, receiver.url("/ok/deploy"))
        admin.set_app_webhook(103, receiver.url("/ok/ent"))
    yield ghes
    with GhesAdmin(ghes.url, token=ADMIN_TOKEN) as admin:
        admin.drain_webhooks(15)
