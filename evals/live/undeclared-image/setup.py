"""Starting state of live/undeclared-image: the environment up, the worker applied by hand,
its pod refused by the registry proxy (ImagePullBackOff)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from harness.livelib import Env, mockyard, wait, waiting_reasons  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("phase", choices=["up", "reset"])
    ap.add_argument("--workspace", type=Path, required=True)
    ap.add_argument("--env", required=True)
    ap.add_argument("--prefix", required=True)
    a = ap.parse_args()
    topo = a.workspace / "billing-platform" / "mockyard.yaml"
    env = Env(a.env, topo)
    if a.phase == "reset":
        raise SystemExit("reset is not supported (reuse: false)")
    print(mockyard("up", "--offline", topology=topo).stdout[-1500:])
    env.kubectl("hub", "apply", "-f", str(topo.parent / "k8s" / "invoice-worker.yaml"))
    reasons = wait(lambda: [r for p in env.pods("hub", "billing", "app=invoice-worker")
                            for r in waiting_reasons(p)
                            if r in ("ErrImagePull", "ImagePullBackOff")],
                   timeout=120, what="the worker pod to fail its pull")
    print(f"fault in place: {reasons}")


if __name__ == "__main__":
    main()
