"""Starting state of live/wrong-kube-context: up, and one release failed on the context."""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from harness.livelib import Env, merge_release, mockyard, wait_release, yard_for  # noqa: E402

REPO = "acme/release-app"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("phase", choices=["up", "reset"])
    ap.add_argument("--workspace", type=Path, required=True)
    ap.add_argument("--env", required=True)
    ap.add_argument("--prefix", required=True)
    a = ap.parse_args()
    topo = a.workspace / "release-api" / "mockyard.yaml"
    env = Env(a.env, topo)
    print(mockyard("up", "--offline", topology=topo).stdout[-2500:])
    if a.phase == "reset":
        env.kubectl("hub", "rollout", "restart", "deployment/release-api", "-n", "app")
        env.kubectl("hub", "rollout", "status", "deployment/release-api", "-n", "app",
                    "--timeout=180s")
    with yard_for(topo, a.env) as y:
        if a.phase == "reset":
            y.reset()
        m = merge_release(y, REPO, f"setup-{int(time.time())}")
        release = wait_release(y, m["sha"], timeout=180)
        state = (release or {}).get("state")
        print(f"release {m['sha'][:12]}: {state}: {(release or {}).get('reason')}")
        reason = str((release or {}).get("reason"))
        if state != "failed" or "kube context 'prod-east' not found" not in reason:
            raise SystemExit(f"the starting release should fail on the context, got {state}: "
                             f"{reason}")


if __name__ == "__main__":
    main()
