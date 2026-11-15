"""Cluster profiles: version pins for Kind, the node image and (later) cluster components.

A profile is referenced by name (`modern`, packaged in `mockyard/profiles/`) or by a path to a
YAML file, resolved against the topology file's directory.
"""

from __future__ import annotations

import platform
import re
import sys
from importlib import resources
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from mockyard.core.errors import TopologyError

_SHA256_HEX = r"^[0-9a-f]{64}$"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)


class KindPin(_Strict):
    version: str = Field(pattern=r"^\d+\.\d+\.\d+$")
    sha256: dict[str, str] = Field(min_length=1, description="platform (e.g. darwin-arm64) -> hex")

    @field_validator("sha256")
    @classmethod
    def _hex(cls, v: dict[str, str]) -> dict[str, str]:
        for plat, digest in v.items():
            if not re.match(_SHA256_HEX, digest):
                raise ValueError(f"sha256 for {plat!r} is not a 64-character lowercase hex digest")
        return v


class Artifact(_Strict):
    """A file fetched from `url` and verified against `sha256` (manifest, Helm chart, ...)."""

    url: str = Field(pattern=r"^https://")
    sha256: str = Field(pattern=_SHA256_HEX)

    @property
    def filename(self) -> str:
        return self.url.rstrip("/").rsplit("/", 1)[-1]


class ComponentPin(_Strict):
    """Version block for a cluster component: pinned artifacts and the images it runs."""

    version: str
    artifacts: dict[str, Artifact] = Field(default_factory=dict)
    images: list[str] = Field(default_factory=list)


_PINNED_IMAGE = r"^[^\s@]+:[^\s@]+@sha256:[0-9a-f]{64}$"


class PublishedImage(_Strict):
    """A published image: `name:tag@sha256:<index digest>`, plus the platform manifest digests
    it must resolve to (checked when it is fetched)."""

    ref: str = Field(pattern=_PINNED_IMAGE)
    platforms: dict[str, str] = Field(default_factory=dict)
    """node platform -> `sha256:<manifest digest>`."""

    @field_validator("platforms")
    @classmethod
    def _plats(cls, v: dict[str, str]) -> dict[str, str]:
        for plat, digest in v.items():
            if not re.match(r"^linux/(arm64|amd64)$", plat):
                raise ValueError(f"platform {plat!r} must be linux/arm64 or linux/amd64")
            if not re.match(r"^sha256:[0-9a-f]{64}$", digest):
                raise ValueError(f"digest for {plat!r} must be sha256:<64 hex>")
        return v

    @property
    def tagged(self) -> str:
        return self.ref.split("@", 1)[0]


class NativePilotPin(_Strict):
    """The Istio pilot for nodes the official images do not support (Istio 1.10 on arm64;
    docs/legacy.md): a published image built for those platforms."""

    image: PublishedImage


class IstioPin(ComponentPin):
    native_pilot: NativePilotPin | None = None


class Profile(_Strict):
    schema_version: Literal[1] = Field(alias="schema")
    name: str
    kind: KindPin
    node_image: str = Field(pattern=r"^[^\s]+:[^\s]+$")
    argo_rollouts: ComponentPin | None = None
    istio: IstioPin | None = None
    jenkins: ComponentPin | None = None
    """Jenkins version (the image itself comes from the fetch recipe `jenkins`)."""


def platform_key() -> str:
    """`<os>-<arch>` as used in Kind release asset names, e.g. `darwin-arm64`."""
    os_name = {"darwin": "darwin", "linux": "linux"}.get(sys.platform, sys.platform)
    machine = platform.machine().lower()
    arch = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(
        machine, machine
    )
    return f"{os_name}-{arch}"


def packaged_profiles() -> list[str]:
    root = resources.files("mockyard.profiles")
    return sorted(p.name.removesuffix(".yaml") for p in root.iterdir() if p.name.endswith(".yaml"))


def is_profile_path(ref: str) -> bool:
    return "/" in ref or ref.endswith((".yaml", ".yml"))


def load_profile(ref: str, base_dir: Path) -> Profile:
    """Load a packaged profile by name, or a profile file by path (relative to `base_dir`)."""
    if is_profile_path(ref):
        path = (base_dir / ref).resolve()
        if not path.is_file():
            raise TopologyError(f"profile {ref!r}", [f"file not found: {path}"])
        text, source = path.read_text(), f"profile file {path}"
    else:
        res = resources.files("mockyard.profiles") / f"{ref}.yaml"
        if not res.is_file():
            raise TopologyError(
                f"profile {ref!r}",
                [f"no packaged profile named {ref!r}; available: {', '.join(packaged_profiles())}"],
                hint="use a packaged profile name or a path to a profile YAML file",
            )
        text, source = res.read_text(), f"packaged profile {ref!r}"
    return parse_profile(text, source)


def parse_profile(text: str, source: str) -> Profile:
    from mockyard.cluster.topology import format_validation_error

    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise TopologyError(source, [f"not valid YAML: {e}"]) from None
    if not isinstance(data, dict):
        raise TopologyError(source, ["expected a mapping at the top level"])
    try:
        return Profile.model_validate(data)
    except ValidationError as e:
        raise TopologyError(source, format_validation_error(e)) from None
