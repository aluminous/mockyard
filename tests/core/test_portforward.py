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
