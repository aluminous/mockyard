"""PortForward against a fake `kubectl` script (no cluster, no fixed ports)."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

from mockyard.core.portforward import PortForward, PortForwardError

# Reads its mode from the file passed as --kubeconfig: "ready" prints one "Forwarding from"
# line per port pair and stays; "fail" prints an error and exits at once; "once" exits after
# its first run (counted in <kubeconfig>.runs) and stays up on later runs.
FAKE = """\
import sys, time
from pathlib import Path
args = sys.argv[1:]
config = Path(args[args.index("--kubeconfig") + 1])
mode = config.read_text().strip()
runs = config.with_suffix(".runs")
count = int(runs.read_text()) + 1 if runs.exists() else 1
runs.write_text(str(count))
if mode == "fail":
    print("error: unable to forward port: pod not found", flush=True)
    sys.exit(1)
pairs = [a for a in args if ":" in a and a.split(":")[0].isdigit()]
for pair in pairs:
    local, remote = pair.split(":")
    print(f"Forwarding from 127.0.0.1:{local} -> {remote}", flush=True)
if mode == "once" and count == 1:
    time.sleep(0.2)
    sys.exit(0)
time.sleep(60)
"""


def _forward(tmp_path: Path, mode: str, *, kubectl: str | None = None) -> PortForward:
    script = tmp_path / "kubectl"
    script.write_text(f"#!{sys.executable}\n{FAKE}")
    script.chmod(0o755)
    config = tmp_path / "kubeconfig"
    config.write_text(mode)
    return PortForward(config, "ns", "deployment/x", [7300, 7301],
                       kubectl=kubectl or str(script), same_ports=False)


def test_ready_after_forwarding_lines(tmp_path: Path) -> None:
    fwd = _forward(tmp_path, "ready")
    try:
        fwd.start(timeout=10)
        assert sum(line.startswith("Forwarding from") for line in fwd.log) == 2
        assert fwd.proc is not None and fwd.proc.poll() is None
    finally:
        fwd.stop()
    assert fwd.proc is None


def test_immediate_exit_is_reported_at_once(tmp_path: Path) -> None:
    fwd = _forward(tmp_path, "fail")
    started = time.monotonic()
    with pytest.raises(PortForwardError, match="exited with 1.*pod not found"):
        fwd.start(timeout=30)
    assert time.monotonic() - started < 5


def test_missing_kubectl_is_a_port_forward_error(tmp_path: Path) -> None:
    fwd = _forward(tmp_path, "ready", kubectl=str(tmp_path / "no-such-kubectl"))
    with pytest.raises(PortForwardError, match="no-such-kubectl.*not found"):
        fwd.start(timeout=5)


RELAY = """\
import socket, sys, threading
from pathlib import Path
args = sys.argv[1:]
backend = int(Path(args[args.index("--kubeconfig") + 1]).read_text())
pair = next(a for a in args if ":" in a and a.split(":")[0].isdigit())
local = int(pair.split(":")[0])
srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", local)); srv.listen(8)
print(f"Forwarding from 127.0.0.1:{local} -> {pair.split(':')[1]}", flush=True)
def pump(a, b):
    try:
        while d := a.recv(65536):
            b.sendall(d)
    except OSError:
        pass
    try:
        b.shutdown(socket.SHUT_WR)
    except OSError:
        pass
while True:
    c, _ = srv.accept()
    u = socket.create_connection(("127.0.0.1", backend))
    threading.Thread(target=pump, args=(u, c), daemon=True).start()
    threading.Thread(target=pump, args=(c, u), daemon=True).start()
"""


def test_a_request_during_a_restart_waits_for_the_new_forward(tmp_path: Path) -> None:
    """prgate gap 9: after `kubectl scale` 0 -> 1 the next `yard.app` call failed with
    `ConnectError: Connection refused`: the old kubectl was gone and the local port with it.
    The local port is now the supervisor's own, so the call waits for the restarted kubectl."""
    import http.server
    import threading

    import httpx

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), type(
        "H", (http.server.BaseHTTPRequestHandler,), {
            "do_GET": lambda self: (self.send_response(200), self.send_header(
                "Content-Length", "2"), self.end_headers(), self.wfile.write(b"ok")),
            "log_message": lambda self, *a: None}))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    script = tmp_path / "kubectl"
    script.write_text(f"#!{sys.executable}\n{RELAY}")
    script.chmod(0o755)
    config = tmp_path / "kubeconfig"
    config.write_text(str(server.server_address[1]))
    fwd = PortForward(config, "ns", "service/app", [8080], kubectl=str(script),
                      same_ports=False, health_path="/")
    try:
        fwd.start(timeout=10)
        url = fwd.url(8080)
        assert httpx.get(url, timeout=5).text == "ok"
        assert fwd.proc is not None
        fwd.proc.kill()  # the pod went away with the scale to 0
        fwd.proc.wait()
        assert httpx.get(url + "/again", timeout=30).text == "ok"
        assert fwd.restarts == 1
    finally:
        fwd.stop()
        server.shutdown()
    with pytest.raises(httpx.ConnectError):  # stopped: the port is closed
        httpx.get(url, timeout=2)


def test_restarted_when_the_process_exits(tmp_path: Path) -> None:
    fwd = _forward(tmp_path, "once")
    try:
        fwd.start(timeout=10)
        deadline = time.monotonic() + 10
        while fwd.restarts < 1 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert fwd.restarts == 1
        while time.monotonic() < deadline and not (fwd.proc and fwd._ready.is_set()):
            time.sleep(0.05)
        assert fwd.proc is not None and fwd.proc.poll() is None
        assert (tmp_path / "kubeconfig.runs").read_text() == "2"
    finally:
        fwd.stop()
