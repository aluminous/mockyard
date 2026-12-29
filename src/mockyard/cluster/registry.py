"""On-disk layout of an environment and its registry file `env.json`.

<workspace>/.mockyard/<env>/
    env.json                  registry (this module)
    kind/<cluster>.yaml       generated Kind configs
    kubeconfig/<cluster>.yaml host-usable admin kubeconfigs (never mounted into a node)
    share/config/             written from outside, read by the emulators
    share/state/              written only by the emulators
    registry/                 the registry proxy's folder (mounted at /registry in it):
      config.json             what it serves (written by `up`)
      requests.jsonl          its records (refused requests, canaries, exports)
      store/                  converted local images
      certs.d/                containerd hosts.toml per registry host (mounted read-only into
                              every node at /etc/containerd/certs.d)
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from mockyard.core.errors import MockyardError

REGISTRY_SCHEMA = 1


@dataclass(frozen=True)
class EnvLayout:
    workspace: Path
    name: str

    @property
    def root(self) -> Path:
        return self.workspace / ".mockyard" / self.name

    @property
    def env_json(self) -> Path:
        return self.root / "env.json"

    @property
    def kind_dir(self) -> Path:
        return self.root / "kind"

    @property
    def kubeconfig_dir(self) -> Path:
        return self.root / "kubeconfig"

    @property
    def share(self) -> Path:
        return self.root / "share"

    @property
    def share_config(self) -> Path:
        return self.share / "config"

    @property
    def share_state(self) -> Path:
        return self.share / "state"

    @property
    def registry_dir(self) -> Path:
        return self.root / "registry"

    @property
    def registry_config(self) -> Path:
        return self.registry_dir / "config.json"

    @property
    def registry_log(self) -> Path:
        return self.registry_dir / "requests.jsonl"

    @property
    def registry_store(self) -> Path:
        return self.registry_dir / "store"

    @property
    def certs_dir(self) -> Path:
        return self.registry_dir / "certs.d"

    @property
    def tools_dir(self) -> Path:
        return self.workspace / ".tools"

    def kubeconfig(self, cluster: str) -> Path:
        return self.kubeconfig_dir / f"{cluster}.yaml"

    def kind_config(self, cluster: str) -> Path:
        return self.kind_dir / f"{cluster}.yaml"


class ClusterRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind_name: str
    node_name: str
    roles: list[str]
    profile: str
    kubeconfig: str
    pod_subnet: str
    service_subnet: str
    node_ip: str | None = None
    kind_version: str
    node_image: str


class EnvRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    schema_version: Literal[1] = Field(default=REGISTRY_SCHEMA, alias="schema")
    name: str
    topology_path: str | None
    topology_hash: str
    provider: str
    network: str
    created_at: datetime
    tool_versions: dict[str, str] = Field(default_factory=dict)
    clusters: dict[str, ClusterRecord]
    derived_images: dict[str, str] = Field(default_factory=dict)
    """recipe -> the derived image tag the environment runs (emulators, jenkins);
    `wire` and `up` compare it with what the current source builds (docs/topology.md)."""
    jenkins_applied: str = ""
    """Hash of the Jenkins manifests last applied (image, init script, users, env, agents);
    `wire` applies them again when the topology renders others. "": not recorded yet."""
    node_config: int = 0
    """Version of the nodes' registry configuration (`cluster/mirror.py`); 0: created before
    the nodes pulled through the registry proxy (must be recreated)."""
    complete: bool = True
    """False from when `up` records the nodes until it has finished (components, wiring): the
    next `up` then runs the remaining steps. Records written before this field count as
    complete."""


def save_record(path: Path, record: EnvRecord) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(record.model_dump(mode="json", by_alias=True), indent=2) + "\n")
    os.replace(tmp, path)


def load_record(path: Path) -> EnvRecord | None:
    if not path.is_file():
        return None
    try:
        return EnvRecord.model_validate_json(path.read_text())
    except (ValidationError, ValueError) as e:
        raise MockyardError(
            f"environment registry {path} is unreadable: {str(e).splitlines()[0]}",
            hint="run `mockyard down --purge` to clean up and start over",
        ) from None
