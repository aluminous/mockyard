from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import textwrap
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[2]
GHES_CONFIG = ROOT / "fixtures" / "ghes" / "config"


@dataclass
class Proc:
    name: str
    popen: subprocess.Popen[bytes]
    log: Path
    endpoints_file: Path
    endpoints: dict[str, Any] = field(default_factory=dict)

    def wait_started(self, timeout: float = 60.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while not self.endpoints_file.exists():
            if self.popen.poll() is not None:
                raise AssertionError(f"{self.name} exited {self.popen.returncode}:\n"
                                     + self.log.read_text())
            if time.monotonic() > deadline:
                raise AssertionError(f"{self.name} did not start:\n{self.log.read_text()}")
            time.sleep(0.02)
        self.endpoints = json.loads(self.endpoints_file.read_text())
        return self.endpoints

    def url(self, name: str | None = None) -> str:
        if name is None or name == "control":
            return str(self.endpoints["control"])
        return str(self.endpoints["components"][name])

    def terminate(self, timeout: float = 15.0) -> int:
        if self.popen.poll() is None:
            self.popen.send_signal(signal.SIGTERM)
        return self.popen.wait(timeout)

    def kill(self) -> None:
        if self.popen.poll() is None:
            self.popen.kill()
            self.popen.wait(5)

    def log_lines(self) -> list[dict[str, Any]]:
        out = []
        for line in self.log.read_text().splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
        return out


def spawn(name: str, args: list[str], workdir: Path) -> Proc:
    log = workdir / f"{name}.log"
    endpoints = workdir / f"{name}.endpoints.json"
    endpoints.unlink(missing_ok=True)
    popen = subprocess.Popen(
        [sys.executable, "-m", "mockyard.serve", *args, "--endpoints-file", str(endpoints)],
        stdout=subprocess.DEVNULL, stderr=open(log, "wb"), stdin=subprocess.DEVNULL,
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
    )
    return Proc(name, popen, log, endpoints)


MOCK_PY = """
from mockyard.mocks import Mock
mock = Mock("items", state={"items": {}})

@mock.post("/v1/items")
async def create(request):
    item_id = mock.state.next_id("item")
    mock.state["items"][item_id] = await request.json()
    return {"id": item_id}, 201
"""


def make_workspace(root: Path) -> dict[str, Path]:
    """The cluster layout: share/config, share/state, a mocks dir and pod-local data."""
    share = root / "share"
    shutil.copytree(GHES_CONFIG, share / "config")
    mocks = root / "mocks"
    (mocks / "items").mkdir(parents=True)
    (mocks / "items" / "mock.yaml").write_text("name: items\nhostnames: [items.corp.test]\n")
    (mocks / "items" / "mock.py").write_text(textwrap.dedent(MOCK_PY))
    return {"config": share / "config", "state": share / "state", "mocks": mocks,
            "data": root / "data", "root": root}


def free_port() -> int:
    from mockyard_emulators.core.app import free_port as fp

    return fp()


def free_base(offsets: tuple[int, ...] = (0, 99, 100)) -> int:
    """A port whose ``+offsets`` are free too (single-port mode also binds base + 99, the
    proxy, and base + 100, the HTTPS twin)."""
    import socket

    for _ in range(50):
        base = free_port()
        try:
            for off in offsets:
                with socket.socket() as s:
                    s.bind(("127.0.0.1", base + off))
        except OSError:
            continue
        return base
    raise AssertionError("no free block of ports")


def wait_healthy(control: str, timeout: float = 30.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: Any = None
    while time.monotonic() < deadline:
        try:
            last = httpx.get(control + "/__admin/healthz", timeout=5).json()
            if last.get("ok"):
                return dict(last)
        except (httpx.HTTPError, ValueError) as exc:
            last = str(exc)
        time.sleep(0.05)
    raise AssertionError(f"not healthy: {last}")


SHA = re.compile(r"\b[0-9a-f]{40}\b")
TS = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z")
PORT = re.compile(r"127\.0\.0\.1:\d+")
DURATION_KEYS = {"duration", "duration_ms", "meta"}


def normalize(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: normalize(v) for k, v in value.items() if k not in DURATION_KEYS}
    if isinstance(value, list):
        return [normalize(v) for v in value]
    if isinstance(value, str):
        return PORT.sub("127.0.0.1:<port>", TS.sub("<ts>", SHA.sub("<sha>", value)))
    return value


def tree(state: Path) -> dict[str, Any]:
    """Every entity file of a state dir (history included), normalized for comparison."""
    out: dict[str, Any] = {}
    for path in sorted(state.rglob("*.yaml")):
        rel = path.relative_to(state)
        if any(p.startswith(".") for p in rel.parts):
            continue
        out[rel.as_posix()] = normalize(yaml.safe_load(path.read_text()))
    return out
