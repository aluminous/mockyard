"""Rollouts in tests against the real controller (docs/testing.md, "Rollouts in tests"):
recorder, promote/abort/retry/undo, forced analysis verdicts (web and Prometheus providers),
unready canary pods, and the time scale on a canary with a 5-minute pause.

One cluster (hub and target, Argo Rollouts only), environment `rollouts-live`. The project
(topology, the analysis-verdict mock written by `mockyard rollouts verdict-mock`, the inner
test module `rollouts_tools_project.py`) is written to a temporary folder and run by an inner
`python -m pytest` on the cluster backend, as tests/live/test_live_yard_cluster.py does. The
recorded timelines are copied to `$ROLLOUT_TIMELINES_KEEP` when set.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from live_support import REPO, leftovers

from mockyard.cluster import Environment
from mockyard.cluster.rollout_verdict import write_verdict_mock

pytestmark = [pytest.mark.live, pytest.mark.timeout(2400)]

HERE = Path(__file__).parent
TOPOLOGY = """\
schema: 1
name: {name}
clusters:
  main: {{profile: {profile}, roles: [hub, target], components: [argo-rollouts]}}
images: [docker.io/library/python:3.12-alpine]
mounts: {{mocks: mocks}}
emulators: {{config: config}}
"""


@pytest.mark.parametrize("profile", ["modern", "legacy"])
def test_rollouts_tools(tmp_path: Path, profile: str) -> None:
    name = "rollouts-live" if profile == "modern" else f"rollouts-{profile}"
    root = tmp_path
    (root / "config").mkdir()
    write_verdict_mock(root / "mocks")
    shutil.copy(HERE / "rollouts_tools_project.py", root / "test_rollouts_project.py")
    (root / "mockyard.yaml").write_text(TOPOLOGY.format(name=name, profile=profile))
    (root / "pytest.ini").write_text("[pytest]\n")
    env = Environment.load(root / "mockyard.yaml", workspace=REPO)
    env.down(purge=True)
    timelines = root / "timelines"
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-rA", "-s",
             "--mockyard-backend", "cluster", "--mockyard-topology", "mockyard.yaml",
             "--mockyard-workspace", str(REPO), "--mockyard-keep",
             *os.environ.get("ROLLOUTS_LIVE_ARGS", "").split(), "test_rollouts_project.py"],
            cwd=root, capture_output=True, text=True, timeout=2200,
            env={**os.environ, "ROLLOUT_TIMELINES": str(timelines),
                 "ROLLOUTS_CONTROLLER": {"modern": "1.8.3", "legacy": "1.4.1"}[profile]})
        print(result.stdout[-12000:], result.stderr[-3000:])
        keep = os.environ.get("ROLLOUT_TIMELINES_KEEP")
        if keep and timelines.is_dir():
            shutil.copytree(timelines, Path(keep) / profile, dirs_exist_ok=True)
        assert result.returncode == 0, "inner run failed"
    finally:
        env.down(purge=True)
    containers, network = leftovers(f"my-{name}-", f"mockyard-{name}")
    assert containers == [] and not network
