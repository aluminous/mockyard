"""The container engine CLI (Podman or Docker): networks, Kind node containers, VM probes.

Kind node containers are discovered through their labels (`io.x-k8s.kind.cluster`), never
through `kind get clusters`, which fails under Podman server 5.8
(docs/poc-findings/multicluster.md).
Output is parsed from JSON, not Go templates, for the same reason.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from mockyard.core.errors import CommandError, MockyardError
from mockyard.core.runner import CommandResult, CommandRunner

KIND_CLUSTER_LABEL = "io.x-k8s.kind.cluster"
Provider = Literal["podman", "docker"]


@dataclass(frozen=True)
class NodeContainer:
    name: str
    cluster: str
    running: bool
    networks: tuple[str, ...]
    paused: bool = False


class ContainerEngine:
    def __init__(self, provider: Provider, runner: CommandRunner) -> None:
        self.provider = provider
        self.runner = runner

    @property
    def binary(self) -> str:
        return self.provider

    def kind_env(self, network: str) -> dict[str, str]:
        """Environment for `kind` so it uses this engine and the pre-created network."""
        return {
            "KIND_EXPERIMENTAL_PROVIDER": self.provider,
            f"KIND_EXPERIMENTAL_{self.provider.upper()}_NETWORK": network,
        }

    # -- engine ------------------------------------------------------------------------------
    def version(self) -> dict[str, str]:
        res = self.runner.run([self.binary, "version", "--format", "json"], timeout=30)
        data = res.json()
        client = data.get("Client") or {}
        server = data.get("Server") or {}
        return {"client": str(client.get("Version", "")), "server": str(server.get("Version", ""))}

    # -- networks ----------------------------------------------------------------------------
    def network_exists(self, name: str) -> bool:
        res = self.runner.run([self.binary, "network", "inspect", name], check=False, timeout=30)
        return res.ok

    def ensure_network(self, name: str) -> bool:
        """Create the network if missing. Returns True if it was created."""
        if self.network_exists(name):
            return False
        res = self.runner.run([self.binary, "network", "create", name], check=False, timeout=60)
        if res.ok:
            return True
        if "already" in (res.stderr + res.stdout).lower():
            return False
        raise CommandError(res.args, returncode=res.returncode, stderr_tail=res.stderr.strip())

    def network_subnets(self, name: str) -> list[str]:
        """CIDRs of a network (Podman `subnets`, Docker `IPAM.Config`)."""
        res = self.runner.run([self.binary, "network", "inspect", name], timeout=30,
                              check=False)
        if not res.ok:
            return []
        try:
            data = res.json()
        except Exception:  # noqa: BLE001 - CommandError or ValueError on bad output
            return []
        entry = data[0] if isinstance(data, list) and data else {}
        subnets = [s.get("subnet") for s in entry.get("subnets") or []]
        subnets += [c.get("Subnet") for c in (entry.get("IPAM") or {}).get("Config") or []]
        return [s for s in subnets if s]

    def remove_network(self, name: str) -> bool:
        """Remove the network if present. Returns True if it was removed."""
        if not self.network_exists(name):
            return False
        self.runner.run([self.binary, "network", "rm", name], timeout=60)
        return True

    # -- containers --------------------------------------------------------------------------
    def kind_nodes(self) -> list[NodeContainer]:
        """All Kind node containers known to the engine (any environment, any state)."""
        res = self.runner.run(
            [
                self.binary,
                "ps",
                "-a",
                "--filter",
                f"label={KIND_CLUSTER_LABEL}",
                "--format",
                "json",
            ],
            timeout=30,
        )
        return [_node_from_ps(e) for e in parse_ps_json(res.stdout)]

    def inspect(self, container: str) -> dict[str, Any] | None:
        res = self.runner.run([self.binary, "inspect", container], check=False, timeout=30)
        if not res.ok:
            return None
        data = json.loads(res.stdout or "[]")
        return data[0] if data else None

    def node_ip(self, container: str, network: str) -> str | None:
        info = self.inspect(container)
        if not info:
            return None
        nets = (info.get("NetworkSettings") or {}).get("Networks") or {}
        ip = (nets.get(network) or {}).get("IPAddress")
        return ip or None

    def container_state(self, container: str) -> tuple[str, dict[str, str], str] | None:
        """(state, labels, image) of a container, or None when there is no such container."""
        info = self.inspect(container)
        if not info:
            return None
        state = str((info.get("State") or {}).get("Status", "")).lower()
        labels = (info.get("Config") or {}).get("Labels") or {}
        image = str((info.get("Config") or {}).get("Image") or info.get("ImageName") or "")
        return state, {str(k): str(v) for k, v in labels.items()}, image

    def run_detached(self, name: str, image: str, command: list[str], *, network: str,
                     labels: dict[str, str], volumes: list[str],
                     options: list[str] | None = None) -> None:
        """`run -d` of a long-lived helper container (never pulls)."""
        args = [self.binary, "run", "-d", "--name", name, "--network", network]
        if self.provider == "podman":
            args.append("--pull=never")
        for k, v in labels.items():
            args += ["--label", f"{k}={v}"]
        for vol in volumes:
            args += ["-v", vol]
        args += [*(options or []), image, *command]
        self.runner.run(args, timeout=120)

    def image_id(self, ref: str) -> str | None:
        """The image ID (`sha256:<config digest>`) of a local image, or None."""
        res = self.runner.run([self.binary, "image", "inspect", ref], check=False, timeout=30)
        if not res.ok:
            return None
        data = json.loads(res.stdout or "[]")
        if not data:
            return None
        iid = str(data[0].get("Id", ""))
        return iid if iid.startswith("sha256:") else f"sha256:{iid}" if iid else None

    def image_exists(self, ref: str) -> bool:
        res = self.runner.run([self.binary, "image", "inspect", ref], check=False, timeout=30)
        return res.ok

    def runtime_socket(self) -> str:
        """The runtime API socket where the containers run (inside the Podman machine on
        macOS), for mounting into a container."""
        if self.provider == "docker":
            return "/var/run/docker.sock"
        try:
            info = self.runner.run(["podman", "info", "--format", "json"], timeout=30).json()
        except MockyardError:
            return "/run/podman/podman.sock"
        path = str(((info.get("host") or {}).get("remoteSocket") or {}).get("path") or "")
        return path.removeprefix("unix://") or "/run/podman/podman.sock"

    def remove_container(self, container: str) -> None:
        self.runner.run([self.binary, "rm", "-f", "-v", container], check=False, timeout=120)

    def remove_node(self, container: str) -> list[str]:
        """Remove a Kind node container at once, with the volumes Kind made for it; returns the
        volumes removed.

        What `kind delete cluster` does, without its wait: Kind's Podman provider runs
        `podman rm -f -v`, which first stops the node with its 10 s stop timeout (systemd in the
        node never finishes in time), then removes the volumes labelled `<node>=true` (its
        `/var`). Here the container is killed right away (`-t 0`; Docker's `rm -f` kills
        already) and the same volumes are removed. Kind keeps no other state: the kubeconfig
        is a per-environment file and the network is Mockyard's own."""
        kill = ["-t", "0"] if self.provider == "podman" else []
        self.runner.run([self.binary, "rm", "-f", "-v", *kill, container], check=False,
                        timeout=120)
        volumes = self.node_volumes(container)
        if volumes:
            self.runner.run([self.binary, "volume", "rm", "-f", *volumes], check=False,
                            timeout=120)
        return volumes

    def node_volumes(self, container: str) -> list[str]:
        """Volumes Kind labelled for this node (`<node>=true`) that still exist."""
        res = self.runner.run(
            [self.binary, "volume", "ls", "--filter", f"label={container}", "--format",
             "{{.Name}}"], check=False, timeout=60)
        return [v.strip() for v in res.stdout.splitlines() if v.strip()] if res.ok else []

    def exec(self, container: str, command: list[str], *, timeout: float = 60) -> CommandResult:
        return self.runner.run([self.binary, "exec", container, *command], timeout=timeout)

    # -- images ------------------------------------------------------------------------------
    def arch(self) -> str:
        """CPU architecture of the engine host (amd64/arm64), i.e. of the Kind nodes."""
        if self.provider == "podman":
            info = self.runner.run(["podman", "info", "--format", "json"], timeout=30).json()
            arch = str((info.get("host") or {}).get("arch", ""))
        else:
            info = self.runner.run(["docker", "info", "--format", "json"], timeout=30).json()
            arch = str(info.get("Architecture", ""))
        return {"x86_64": "amd64", "aarch64": "arm64"}.get(arch, arch)

    def pull(self, ref: str, *, platform: str) -> None:
        self.runner.run([self.binary, "pull", "--platform", platform, ref], timeout=900)

    def load(self, archive: Path) -> list[str]:
        """`load -i`; returns the loaded names."""
        res = self.runner.run([self.binary, "load", "-i", str(archive)], timeout=1800)
        return [
            line.split(":", 1)[1].strip()
            for line in res.stdout.splitlines()
            if line.startswith("Loaded image")
        ]

    def tag(self, source: str, target: str) -> None:
        self.runner.run([self.binary, "tag", source, target], timeout=60)

    def repo_digests(self, ref: str) -> set[str]:
        """Digests (`sha256:...`) recorded for a local image; empty if it is absent."""
        res = self.runner.run([self.binary, "image", "inspect", ref], check=False, timeout=30)
        if not res.ok:
            return set()
        data = json.loads(res.stdout or "[]")
        out: set[str] = set()
        for img in data:
            for d in img.get("RepoDigests") or []:
                out.add(d.rsplit("@", 1)[-1])
            if img.get("Digest"):
                out.add(img["Digest"])
        return out

    # -- host / VM ---------------------------------------------------------------------------
    def host_command(self, script: str) -> str | None:
        """Run a shell snippet where the containers actually run: inside the Podman machine on
        macOS, locally on Linux. Returns None where that is not possible (Docker Desktop)."""
        if sys.platform == "darwin":
            if self.provider != "podman":
                return None
            args = ["podman", "machine", "ssh", script]
        elif sys.platform.startswith("linux"):
            args = ["sh", "-c", script]
        else:
            return None
        try:
            res = self.runner.run(args, check=False, timeout=60)
        except MockyardError:
            return None
        return res.stdout if res.ok else None


def parse_ps_json(text: str) -> list[dict[str, Any]]:
    """`ps --format json` is one array (Podman) or one object per line (Docker)."""
    text = text.strip()
    if not text:
        return []
    if text.startswith("["):
        return list(json.loads(text))
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _labels(entry: dict[str, Any]) -> dict[str, str]:
    labels = entry.get("Labels") or {}
    if isinstance(labels, str):  # Docker: "k=v,k=v"
        return dict(p.split("=", 1) for p in labels.split(",") if "=" in p)
    return dict(labels)


def _node_from_ps(entry: dict[str, Any]) -> NodeContainer:
    names = entry.get("Names") or []
    name = names[0] if isinstance(names, list) and names else str(names)
    state = str(entry.get("State", "")).lower()
    nets = entry.get("Networks") or []
    if isinstance(nets, str):
        nets = [n for n in nets.split(",") if n]
    return NodeContainer(
        name=name,
        cluster=_labels(entry).get(KIND_CLUSTER_LABEL, ""),
        running=state == "running",
        networks=tuple(nets),
        paused=state == "paused",
    )
