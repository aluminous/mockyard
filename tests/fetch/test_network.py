"""Real downloads. Opt in with MOCKYARD_NETWORK=1 (the Jenkins start also needs
MOCKYARD_JENKINS=1). Podman checks load images only under names this module owns
(`localhost/mockyard/emulators`, `localhost/mockyard/jenkins`, `localhost/mockyard-test/...`)
and remove them afterwards. Timings are printed (run with `-s` to see them).

`MOCKYARD_TEST_SEED_CACHE=<dir>` hard-links blobs from an existing cache (for example the
PoC's `pocs/fetch/out/cache`) into the build cache so large bases are not downloaded again;
the seed is only read.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from mockyard.fetch.cache import Cache
from mockyard.fetch.fetcher import Fetcher
from mockyard.fetch.lock import packaged_lock
from mockyard.fetch.oci import RegistryClient
from mockyard.fetch.recipes import BuildContext, build_jenkins, load_archive
from mockyard.fetch.sources import CurlOciImageSource

from .fakeregistry import env_flag

pytestmark = [
    pytest.mark.network,
    pytest.mark.skipif(not env_flag("MOCKYARD_NETWORK"), reason="set MOCKYARD_NETWORK=1"),
    pytest.mark.timeout(1800),
]

IMAGES = [
    "docker.io/library/nginx:1.27.5-alpine"
    "@sha256:65645c7bb6a0661892a8b03b89d0743208a18dd2f3f17a54ef4b76fb8e2f2a10",
    "ghcr.io/astral-sh/uv:0.5.11"
    "@sha256:0ac957607303916420297a4c9c213bb33fbd3c888f9cd7f4f7273596ebf42b85",
    "quay.io/argoproj/argo-rollouts:v1.8.3"
    "@sha256:2b7be18bd6a3ce627ce0ed63d49e9166720c0b3409404266bbadabd15474d28a",
]


def host_platform() -> str:
    from mockyard.fetch.cli import host_platform as hp

    return hp()


def _seeded_cache(root: Path) -> Cache:
    cache = Cache(root)
    seed = os.environ.get("MOCKYARD_TEST_SEED_CACHE")
    if seed:
        src = Path(seed) / "blobs" / "sha256"
        for f in src.iterdir():
            dst = cache.blobs_dir / f.name
            if not dst.exists():
                try:
                    os.link(f, dst)
                except OSError:
                    shutil.copyfile(f, dst)
    return cache


def _podman() -> str:
    exe = shutil.which("podman")
    if not exe:
        pytest.skip("podman not available")
    return exe


@pytest.mark.parametrize("ref", IMAGES, ids=["dockerhub", "ghcr", "quay"])
def test_real_pull_cold_and_warm(ref: str, tmp_path: Path):
    client = RegistryClient(Fetcher(Cache(tmp_path / "cache")))
    source = CurlOciImageSource(client)
    t0 = time.monotonic()
    cold = source.fetch(ref, platform=host_platform())
    t_cold = time.monotonic() - t0
    n_requests, n_bytes = client.fetcher.stats.snapshot()
    t1 = time.monotonic()
    warm = source.fetch(ref, platform=host_platform())
    t_warm = time.monotonic() - t1
    assert warm == cold
    assert client.fetcher.stats.snapshot() == (n_requests, n_bytes)  # warm: no request at all
    print(f"\n{ref.split('@')[0]}: cold {t_cold:.1f}s {n_bytes / 2**20:.1f} MiB "
          f"{n_requests} requests; warm {t_warm:.3f}s; "
          f"CDN {sorted(client.fetcher.stats.redirect_hosts)}")
    assert client.fetcher.stats.redirect_hosts  # blobs came from a CDN host


# The emulator image's in-container checks: tests/fetch/test_emulator_image.py


@pytest.mark.jenkins
@pytest.mark.skipif(not env_flag("MOCKYARD_JENKINS"), reason="set MOCKYARD_JENKINS=1 (slow)")
def test_jenkins_image_starts_with_all_plugins_active(tmp_path: Path):
    podman = _podman()
    client = RegistryClient(Fetcher(_seeded_cache(tmp_path / "cache")))
    built = build_jenkins(BuildContext(client=client, lock=packaged_lock()), host_platform())
    load_archive(built.archive, "podman")
    name = "mockyard-test-jenkins"
    subprocess.run([podman, "rm", "-f", name], capture_output=True)
    try:
        subprocess.run([podman, "run", "-d", "--name", name, "--memory", "2g", "-e",
                        "JAVA_OPTS=-Djenkins.install.runSetupWizard=false -Xmx768m",
                        built.name], check=True, capture_output=True)
        t0 = time.monotonic()
        logs = ""
        while time.monotonic() - t0 < 240:
            logs = subprocess.run([podman, "logs", name], capture_output=True, text=True).stderr
            logs += subprocess.run([podman, "logs", name], capture_output=True, text=True).stdout
            if "fully up and running" in logs:
                break
            time.sleep(3)
        assert "fully up and running" in logs
        assert "Failed Loading plugin" not in logs
        api = subprocess.run(
            [podman, "exec", name, "curl", "-sg",
             "http://localhost:8080/pluginManager/api/json?depth=1&tree=plugins[shortName,active]"],
            capture_output=True, text=True, check=True)
        plugins = json.loads(api.stdout)["plugins"]
        print(f"\njenkins up in {time.monotonic() - t0:.0f}s; {len(plugins)} plugins, "
              f"{sum(p['active'] for p in plugins)} active")
        assert len(plugins) >= 36 and all(p["active"] for p in plugins)
    finally:
        subprocess.run([podman, "rm", "-f", name], capture_output=True)
        subprocess.run([podman, "rmi", built.name], capture_output=True)
