"""A supervised `kubectl port-forward` (used by the `yard` cluster backend and `mockyard dev`)."""

from __future__ import annotations

import socket
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path

import httpx

from mockyard.core.http import trust_env


class PortForwardError(RuntimeError):
    """kubectl port-forward could not be started; the message carries its last output."""


def free_or_same(port: int) -> int:
    """`port` if it is free on 127.0.0.1, else any free port."""
    for candidate in (port, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", candidate))
            except OSError:
                continue
            return int(sock.getsockname()[1])
    raise PortForwardError("no free local port for a port-forward")


class PortForward:
    """``kubectl port-forward`` to a workload, supervised: restarted when the process exits
    (the pod was replaced) or the target stops answering through it (a container restarted
    under a live forward).

    Local ports equal the pod's ports when they are free, so URLs built on this machine
    (``yard.mocks.url(...)`` handed to GHES as a webhook URL) also work inside the pod;
    ``same_ports=False`` takes any free ports instead (the application's forward: its port is
    the one an application run on this machine with ``mockyard dev`` listens on).
    ``on_launch`` is called with each new kubectl process id (``mockyard dev`` records it, so
    a crash cleanup can stop it)."""

    def __init__(self, kubeconfig: Path, namespace: str, target: str, ports: list[int], *,
                 kubectl: str = "kubectl", health_path: str = "/healthz",
                 any_response: bool = False, same_ports: bool = True,
                 on_launch: Callable[[int], None] | None = None) -> None:
        self.health_path = health_path
        self.any_response = any_response
        """Count any HTTP answer as a live forward (Jenkins answers 503 while starting)."""
        self.kubeconfig = kubeconfig
        self.namespace = namespace
        self.target = target
        self.kubectl = kubectl
        self.on_launch = on_launch
        self.local = {p: free_or_same(p) if same_ports else free_or_same(0)
                      for p in ports}
        self.proc: subprocess.Popen[str] | None = None
        self.restarts = 0
        self.log: list[str] = []
        self._stop = False
        self._ready = threading.Event()
        self._watchdog: threading.Thread | None = None
        self._reader: threading.Thread | None = None

    def url(self, remote_port: int) -> str:
        return f"http://127.0.0.1:{self.local[remote_port]}"

    def _launch(self) -> None:
        self._ready.clear()
        pairs = [f"{lp}:{rp}" for rp, lp in self.local.items()]
        try:
            self.proc = subprocess.Popen(
                [self.kubectl, "--kubeconfig", str(self.kubeconfig), "-n", self.namespace,
                 "port-forward", "--address", "127.0.0.1", self.target, *pairs],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                text=True, start_new_session=True,
            )
        except FileNotFoundError:
            raise PortForwardError(f"cannot run {self.kubectl!r} for the port-forward to "
                                   f"{self.target}: not found (is kubectl on PATH?)") from None
        proc = self.proc
        if self.on_launch is not None:
            self.on_launch(proc.pid)

        def read() -> None:
            seen = 0
            assert proc.stdout is not None
            for line in proc.stdout:
                self.log = (self.log + [line.rstrip()])[-50:]
                if line.startswith("Forwarding from"):
                    seen += 1
                    if seen >= len(self.local):
                        self._ready.set()

        self._reader = threading.Thread(target=read, daemon=True, name="port-forward-log")
        self._reader.start()

    def _healthy(self) -> bool:
        try:
            base = self.url(min(self.local))
            status = httpx.get(base + self.health_path, timeout=3.0,
                               trust_env=trust_env(base)).status_code
            return self.any_response or status < 500
        except httpx.HTTPError:
            return False

    def start(self, timeout: float = 60.0) -> None:
        self._launch()
        deadline = time.monotonic() + timeout
        while not self._ready.wait(0.05):
            proc = self.proc
            if proc is not None and proc.poll() is not None:  # exited: no point in waiting
                if self._reader is not None:
                    self._reader.join(1.0)  # the rest of its output
                self.stop()
                raise PortForwardError(f"kubectl port-forward to {self.target} exited with "
                                       f"{proc.returncode}: " + " | ".join(self.log[-5:]))
            if time.monotonic() > deadline:
                self.stop()
                raise PortForwardError("kubectl port-forward did not start: "
                                       + " | ".join(self.log[-5:]))
        self._watchdog = threading.Thread(target=self._watch, daemon=True, name="port-forward")
        self._watchdog.start()

    def _watch(self) -> None:
        failures = 0
        while not self._stop:
            time.sleep(1.0)
            if self._stop:
                return
            proc = self.proc
            dead = proc is None or proc.poll() is not None
            failures = 0 if dead or self._healthy() else failures + 1
            if dead or failures >= 3:
                self._kill()
                time.sleep(1.0)
                if self._stop:
                    return
                self.restarts += 1
                try:
                    self._launch()
                except PortForwardError as exc:  # kubectl gone: try again on the next round
                    self.log = (self.log + [str(exc)])[-50:]
                    continue
                self._ready.wait(30)
                failures = 0

    def _kill(self) -> None:
        proc, self.proc = self.proc, None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def stop(self) -> None:
        self._stop = True
        self._kill()
