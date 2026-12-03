"""The reference examples' lock files are current (docs/performance.md, docs/offline.md).

`up` reads `<topology>.lock.yaml` next to a topology: image tags come with their digests and no
registry is asked (a no-op `up` takes about 3.7 s instead of about 12 s). A lock goes stale when
the topology or a profile changes what it needs (a new image, another Istio or Rollouts pin, a
new wheel); this test then fails and names what is missing. Regenerate with

    uv run mockyard lock update -f examples/reference/<topology>.yaml \\
        --platform linux/arm64 --platform linux/amd64 \\
        --host-platform darwin-arm64,darwin-amd64,linux-amd64,linux-arm64

(with ``-f`` the node platforms default to this machine's only, which drops the other one).

Derived images (the emulator image) are recorded too but are informational:
their names change with Mockyard's own source, and `up` rebuilds them from the locked inputs.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fakes import REPO, FakeRunner

from mockyard.cluster.environment import Environment
from mockyard.cluster.inventory import blocking, drift, topology_lock_path
from mockyard.fetch.lock import load_lock

REFERENCE = REPO / "examples" / "reference"
TOPOLOGIES = sorted(p for p in REFERENCE.glob("*.yaml") if not p.name.endswith(".lock.yaml"))
PLATFORMS = ["linux/amd64", "linux/arm64"]
HOSTS = ["darwin-arm64", "darwin-amd64", "linux-amd64", "linux-arm64"]


def test_every_reference_topology_has_a_lock() -> None:
    assert TOPOLOGIES
    missing = [p.name for p in TOPOLOGIES if not topology_lock_path(p).is_file()]
    assert not missing, f"no lock for {missing}; see this module's docstring"


@pytest.mark.parametrize("topology", TOPOLOGIES, ids=lambda p: p.stem)
def test_reference_lock_is_current(topology: Path, tmp_path: Path) -> None:
    path = topology_lock_path(topology)
    if not path.is_file():
        pytest.skip("no lock (reported by test_every_reference_topology_has_a_lock)")
    runner = FakeRunner()
    runner.on("podman", "info", stdout={"host": {"arch": "arm64"}})
    env = Environment.load(topology, workspace=tmp_path, runner=runner)
    assert env.lock_path == path and env.lock is not None  # `up` uses it
    lock = load_lock(path)
    inv = env.inventory(platforms=PLATFORMS, hosts=HOSTS)
    problems = blocking(drift(inv, lock))
    assert not problems, (f"{path.name} is stale:\n" + "\n".join(map(str, problems))
                          + "\nregenerate it (see this module's docstring)")
    unpinned = [i.ref for i in lock.images if not i.digest]
    assert not unpinned, f"{path.name} has unpinned tags: {unpinned}"


def test_the_guard_notices_a_stale_lock(tmp_path: Path) -> None:
    """A lock missing what the topology needs (as after a profile bump) is reported."""
    topology = REFERENCE / "mockyard-single.yaml"
    path = topology_lock_path(topology)
    if not path.is_file():
        pytest.skip("no lock")
    runner = FakeRunner()
    runner.on("podman", "info", stdout={"host": {"arch": "arm64"}})
    env = Environment.load(topology, workspace=tmp_path, runner=runner)
    lock = load_lock(path)
    stale = lock.model_copy(update={
        "images": [i for i in lock.images if "argo-rollouts" not in i.ref],
        "files": [f.model_copy(update={"sha256": "0" * 64}) if f.name == "istio:base" else f
                  for f in lock.files]})
    problems = blocking(drift(env.inventory(platforms=PLATFORMS, hosts=HOSTS), stale))
    text = "\n".join(map(str, problems))
    assert "argo-rollouts" in text and "istio:base" in text
