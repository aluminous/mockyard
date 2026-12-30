"""The pinned Kind binary and Kind cluster configs.

The binary lives at `<workspace>/.tools/bin/kind-v<version>`. When it is missing it is copied
out of the fetch cache, downloaded into the cache first through the `mockyard.fetch` Fetcher
(curl, checksum-verified against the profile's pin, offline mode enforced there).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mockyard.cluster.network import Subnets
from mockyard.cluster.profiles import KindPin, platform_key
from mockyard.core.download import sha256_file
from mockyard.core.errors import MockyardError
from mockyard.core.runner import CommandRunner

if TYPE_CHECKING:
    from mockyard.fetch.fetcher import Fetcher

KIND_RELEASE_URL = (
    "https://github.com/kubernetes-sigs/kind/releases/download/v{version}/kind-{platform}"
)
CREATE_WAIT = "240s"


def kind_url(version: str, platform: str) -> str:
    """Release asset of the Kind CLI for a host platform (`darwin-arm64`)."""
    return KIND_RELEASE_URL.format(version=version, platform=platform)


@dataclass(frozen=True)
class ExtraMount:
    host_path: Path
    container_path: str
    read_only: bool = False

    def to_kind(self) -> dict[str, Any]:
        m: dict[str, Any] = {"hostPath": str(self.host_path), "containerPath": self.container_path}
        if self.read_only:
            m["readOnly"] = True
        return m


def kind_config(
    *, node_image: str, subnets: Subnets, mounts: Sequence[ExtraMount] = (),
    containerd_patches: Sequence[str] = (), containerd_json_patches: Sequence[str] = (),
    kubeadm_patches: Sequence[str] = (),
) -> dict[str, Any]:
    """Kind `Cluster` config: one control-plane node, explicit subnets, optional extraMounts,
    containerd config patches (merge patches; RFC 6902 patches) and kubeadm config patches."""
    node: dict[str, Any] = {"role": "control-plane", "image": node_image}
    if mounts:
        node["extraMounts"] = [m.to_kind() for m in mounts]
    cfg: dict[str, Any] = {
        "kind": "Cluster",
        "apiVersion": "kind.x-k8s.io/v1alpha4",
        "networking": {"podSubnet": str(subnets.pod), "serviceSubnet": str(subnets.service)},
        "nodes": [node],
    }
    if containerd_patches:
        cfg["containerdConfigPatches"] = list(containerd_patches)
    if containerd_json_patches:
        cfg["containerdConfigPatchesJSON6902"] = list(containerd_json_patches)
    if kubeadm_patches:
        cfg["kubeadmConfigPatches"] = list(kubeadm_patches)
    return cfg


KUBELET_CGROUPFS_PATCH = "kind: KubeletConfiguration\ncgroupDriver: cgroupfs\n"
"""Merged by Kind into the KubeletConfiguration it generates for every Kubernetes version."""


def containerd_cgroupfs_patch() -> str:
    """containerd's half of `runtime.cgroup_driver: cgroupfs`: runc without systemd cgroups.

    The tables are the ones Kind's own node config sets `SystemdCgroup = true` in (`runc` and
    its copy `test-handler`), in every Kind version: a version 2 config with the
    `io.containerd.grpc.v1.cri` plugin, which containerd 2 migrates. A patch for containerd
    2's own `io.containerd.cri.v1.runtime` table also starts the cluster, but containerd then
    skips Kind's runtimes section, losing `base_runtime_spec` and `test-handler` (seen on a
    Kind 0.31 node, containerd 2.2)."""
    return "".join(
        f'[plugins."io.containerd.grpc.v1.cri".containerd.runtimes.{name}.options]\n'
        "  SystemdCgroup = false\n" for name in ("runc", "test-handler"))


class KindTool:
    def __init__(
        self,
        pin: KindPin,
        tools_dir: Path,
        runner: CommandRunner,
        *,
        fetcher: Fetcher | None = None,
        platform: str | None = None,
    ) -> None:
        self.pin = pin
        self.tools_dir = tools_dir
        self.runner = runner
        self.fetcher = fetcher
        self.platform = platform or platform_key()

    @property
    def path(self) -> Path:
        return self.tools_dir / "bin" / f"kind-v{self.pin.version}"

    @property
    def expected_sha256(self) -> str:
        try:
            return self.pin.sha256[self.platform]
        except KeyError:
            raise MockyardError(
                f"profile pins no Kind {self.pin.version} binary for platform {self.platform}",
                hint=f"add kind.sha256.{self.platform} to the profile",
            ) from None

    def verify(self) -> str:
        """'ok', 'missing' or 'mismatch'."""
        if not self.path.is_file():
            return "missing"
        return "ok" if sha256_file(self.path) == self.expected_sha256 else "mismatch"

    @property
    def url(self) -> str:
        return kind_url(self.pin.version, self.platform)

    def ensure(self) -> Path:
        """A verified binary at `path`: kept if it matches, else copied from the fetch cache
        (downloaded into it first, unless offline). A mismatching file is never replaced
        silently."""
        state = self.verify()
        if state == "ok":
            return self.path
        if state == "mismatch":
            raise MockyardError(
                f"{self.path} does not match its pinned sha256 {self.expected_sha256}",
                hint="delete the file to fetch it again",
            )
        if self.fetcher is None:
            from mockyard.fetch.cache import Cache, default_cache_dir
            from mockyard.fetch.fetcher import Fetcher

            self.fetcher = Fetcher(Cache(default_cache_dir(self.tools_dir.parent)))
        return self.fetcher.download(
            self.url, sha256=self.expected_sha256, dest=self.path, mode=0o755,
            what=f"kind {self.pin.version} binary ({self.platform})",
        )

    # -- cluster operations ------------------------------------------------------------------
    def create_cluster(
        self, name: str, *, config: Path, kubeconfig: Path, env: Mapping[str, str]
    ) -> str:
        """Create the cluster; returns Kind's progress output (it reports on stderr)."""
        res = self.runner.run(
            [
                self.path,
                "create",
                "cluster",
                "--name",
                name,
                "--config",
                config,
                "--kubeconfig",
                kubeconfig,
                "--wait",
                CREATE_WAIT,
            ],
            env=env,
            timeout=900,
        )
        return res.stderr

    def delete_cluster(self, name: str, *, kubeconfig: Path, env: Mapping[str, str]) -> bool:
        res = self.runner.run(
            [self.path, "delete", "cluster", "--name", name, "--kubeconfig", kubeconfig],
            env=env,
            timeout=300,
            check=False,
        )
        return res.ok

    def version(self) -> str:
        return self.runner.run([self.path, "version"], timeout=30).stdout.strip()


def ready_after(output: str) -> float | None:
    """Seconds Kind waited for the control plane to be Ready (`• Ready after 9s`), if shown."""
    import re

    m = re.search(r"Ready after (?:(\d+)m)?([\d.]+)(m?s)", output)
    if not m:
        return None
    minutes = int(m.group(1) or 0)
    value = float(m.group(2)) / (1000 if m.group(3) == "ms" else 1)
    return minutes * 60 + value


__all__ = ["ExtraMount", "KindTool", "containerd_cgroupfs_patch", "kind_config", "kind_url",
           "ready_after", "sha256_file"]
