"""The docs/testing.md worked example on the cluster backend, environment `m2-yard`.

The project (config, mocks, the sample test) is copied to a temporary folder and run by an
inner `python -m pytest` (as pytester's subprocess mode would).

One hub cluster with the emulators, every image (node image included) through the `curl-oci`
source. The inner session is run with `--mockyard-keep` so this test can check the environment
afterwards (no undeclared image), then removes it.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from live_support import REPO, leftovers, undeclared_by_cluster

from mockyard.cluster import Environment
from mockyard.cluster.images import local_node_image
from mockyard.cluster.profiles import load_profile

pytestmark = [pytest.mark.live, pytest.mark.timeout(1500)]

PROJECT = REPO / "tests" / "testing" / "project"
TOPOLOGY = """\
schema: 1
name: m2-yard
clusters:
  hub: {profile: modern, roles: [hub]}
images:
  source: curl-oci
  refs: [docker.io/library/python:3.12-alpine]
mounts: {mocks: mocks}
emulators: {config: config}
"""


def test_worked_example_on_the_cluster_backend(tmp_path: Path) -> None:
    root = tmp_path
    shutil.copytree(PROJECT / "config", root / "config")
    shutil.copytree(PROJECT / "mocks", root / "mocks")
    shutil.copy(PROJECT / "sample_worked_example.py", root / "test_worked_example.py")
    (root / "mockyard.yaml").write_text(TOPOLOGY)
    (root / "pytest.ini").write_text("[pytest]\n")  # rootdir = this folder
    env = Environment.load(root / "mockyard.yaml", workspace=REPO)
    env.down(purge=True)
    # Make the curl-oci source load the node image itself instead of finding a runtime pull.
    subprocess.run(
        ["podman", "untag", local_node_image(load_profile("modern", REPO).node_image)],
        capture_output=True,
    )
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-p",
                "no:cacheprovider",
                "-rA",
                "--mockyard-backend",
                "cluster",
                "--mockyard-topology",
                "mockyard.yaml",
                "--mockyard-workspace",
                str(REPO),
                "--mockyard-keep",
                "test_worked_example.py",
            ],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=1200,
        )
        print(result.stdout[-3000:], result.stderr[-2000:])
        assert result.returncode == 0 and " 1 passed" in result.stdout
        st = env.status()
        assert st.healthy, st.problems()
        assert undeclared_by_cluster(env) == {k: [] for k in env.clusters}
        assert type(env.image_source).__name__ == "CurlOciImageSource"
        # The inner run's PR state file was read on the host through the mount.
        assert any((env.layout.share_state / "ghes" / "repos" / "acme").glob("demo-*/pulls/*"))
    finally:
        env.down(purge=True)
    containers, network = leftovers("my-m2-yard-", "mockyard-m2-yard")
    assert containers == [] and not network
