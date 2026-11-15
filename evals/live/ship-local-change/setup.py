"""Starting state of live/ship-local-change: the committed version built and running."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from harness.livelib import Env, mockyard, run, wait  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("phase", choices=["up", "reset"])
    ap.add_argument("--workspace", type=Path, required=True)
    ap.add_argument("--env", required=True)
    ap.add_argument("--prefix", required=True)
    a = ap.parse_args()
    if a.phase == "reset":
        raise SystemExit("reset is not supported (reuse: false)")
    app = a.workspace / "quote-service"
    topo = app / "mockyard.yaml"
    env = Env(a.env, topo)
    podman = shutil.which("podman") or "podman"
    with tempfile.TemporaryDirectory(dir=a.workspace.parent / "tmp") as ctx:
        archive = subprocess.run(["git", "-C", str(app), "archive", "HEAD"], check=True,
                                 capture_output=True).stdout
        subprocess.run(["tar", "-x", "-C", ctx], input=archive, check=True)
        print(run([podman, "build", "--pull=never", "--network=none", "--layers=false",
                   "--label", f"mockyard-eval-run={a.prefix}", "-q",
                   "-t", f"localhost/{a.prefix}-quote-service:dev", ctx]).stdout)
    print(mockyard("up", "--offline", topology=topo).stdout[-1500:])
    env.kubectl("main", "apply", "-f", str(app / "k8s" / "quote.yaml"))
    env.kubectl("main", "rollout", "status", "deployment/quote-service", "-n", "shop",
                "--timeout=180s")
    answer = wait(lambda: env.service_get("main", "shop", "quote-service", 80,
                                          "/quote?sku=A100&qty=25"), timeout=60,
                  what="the service to answer")
    print(f"running the released rule: {answer}")
    assert '"total": 95.0' in answer, answer


if __name__ == "__main__":
    main()
