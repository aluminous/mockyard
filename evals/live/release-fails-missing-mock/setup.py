"""Starting state of live/release-fails-missing-mock: the environment up and one release
failed at the catalog check (phase `up`); `reset` returns a reused environment to it."""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from harness.livelib import Env, merge_release, mockyard, wait, wait_release, yard_for  # noqa: E402

REPO = "acme/release-app"


def failing_release(topo: Path, env_name: str, tag: str) -> None:
    with yard_for(topo, env_name) as y:
        m = merge_release(y, REPO, tag)
        release = wait_release(y, m["sha"], timeout=180)
        state = (release or {}).get("state")
        print(f"release {m['sha'][:12]}: {state}: {(release or {}).get('reason')}")
        if state != "failed":
            raise SystemExit(f"the starting release should fail, got {state}")
    log = Env(env_name, topo).kubectl("main", "logs", "deployment/release-api", "-n", "app",
                                      "--tail=200").stdout
    if "release blocked by the catalog check" not in log:
        raise SystemExit("the starting release failed, but not at the catalog check:\n"
                         + log[-1500:])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("phase", choices=["up", "reset"])
    ap.add_argument("--workspace", type=Path, required=True)
    ap.add_argument("--env", required=True)
    ap.add_argument("--prefix", required=True)
    a = ap.parse_args()
    topo = a.workspace / "release-api" / "mockyard.yaml"
    env = Env(a.env, topo)
    if a.phase == "up":
        print(mockyard("up", "--offline", topology=topo).stdout[-2500:])
    else:
        # the workspace files are back; drop the mock's DNS aliases and any applied change
        print(mockyard("up", "--offline", topology=topo).stdout[-800:])
        env.kubectl("main", "rollout", "restart", "deployment/release-api", "-n", "app")
        env.kubectl("main", "rollout", "status", "deployment/release-api", "-n", "app",
                    "--timeout=180s")
        with yard_for(topo, a.env) as y:
            y.reset()
            wait(lambda: not [m for m in y.mocks.mocks() if m.get("name") != "_unclaimed"],
                 timeout=60, what="the mocks host to drop the mocks of the last variant")
    failing_release(topo, a.env, f"setup-{int(time.time())}")


if __name__ == "__main__":
    main()
