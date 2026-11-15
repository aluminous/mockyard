"""Fixture services: started by the runner around a run (or to produce golden responses)."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx

from .cases import FIXTURES_DIR, Case, Service


def port_free(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


def expand(arg: str, port: int) -> str:
    return (
        arg.replace("{python}", sys.executable)
        .replace("{fixtures}", str(FIXTURES_DIR))
        .replace("{port}", str(port))
    )


@contextmanager
def running(service: Service, log: Path | None = None, port: int | None = None) -> Iterator[str]:
    """Start the service, wait until `ready` answers, yield its base URL, always stop it."""
    port = port or service.port
    if not port_free(port):
        raise RuntimeError(f"port {port} for service {service.name} is in use")
    cmd = [expand(a, port) for a in service.command]
    out = log.open("w") if log else subprocess.DEVNULL
    proc = subprocess.Popen(
        cmd,
        cwd=expand(service.cwd, port) if service.cwd else FIXTURES_DIR,
        stdout=out,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + service.startup_seconds
        while True:
            if proc.poll() is not None:
                raise RuntimeError(f"service {service.name} exited with {proc.returncode}")
            try:
                if httpx.get(url + service.ready, timeout=1).status_code < 500:
                    break
            except httpx.HTTPError:
                pass
            if time.monotonic() > deadline:
                raise RuntimeError(
                    f"service {service.name} not ready after {service.startup_seconds}s"
                )
            time.sleep(0.2)
        yield url
    finally:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=10)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if log:
            out.close()


def golden_service(case: Case) -> Service | None:
    raw = (case.meta.get("harness") or {}).get("golden")
    if raw:
        return Service(**raw)
    return case.services[0] if case.services else None


def make_golden(case: Case, port: int | None = None, out: Path | None = None) -> Path:
    """Run the case's real service and record its answers to hidden/requests.yaml
    (into hidden/golden.json, or `out`)."""
    from .gradelib import httpx_sender, load_requests, replay

    service = golden_service(case)
    if service is None:
        raise RuntimeError(f"{case.id}: no service to produce golden responses from")
    spec = load_requests(case.path / "hidden" / "requests.yaml")
    with running(service, port=port) as url, httpx.Client(base_url=url, timeout=10) as client:
        exchanges = replay(httpx_sender(client), spec)
    data = {
        "service": service.name,
        "command": service.command,
        "exchanges": [
            {"id": e.id, "status": e.status, "headers": e.headers, "body": e.body}
            for e in exchanges
        ],
    }
    out = out or case.path / "hidden" / "golden.json"
    out.write_text(json.dumps(data, indent=2) + "\n")
    return out
