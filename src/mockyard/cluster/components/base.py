"""The component model: what gets installed into a cluster after it is Ready.

A component has a name, ordering constraints (`after`), the images it runs (declared to the
registry proxy for the clusters that run the component), a profile check, `install` and
`wait_ready`. Which components a cluster gets is decided by its roles, unless the topology lists
them per cluster (`components: [...]`).
Adding a component (the emulator pod, Jenkins) means writing one class and registering it.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from mockyard.cluster.profiles import Artifact, Profile
from mockyard.core.download import sha256_file
from mockyard.core.errors import MockyardError
from mockyard.core.runner import CommandRunner

if TYPE_CHECKING:
    from mockyard.cluster.environment import ClusterHandle
    from mockyard.fetch.fetcher import Fetcher

ROLE_DEFAULTS: Mapping[str, tuple[str, ...]] = {
    "hub": (),
    "target": ("argo-rollouts", "istio"),
}


@dataclass
class ComponentContext:
    """What a component may use besides the cluster: the runner, caches, downloads, tools."""

    runner: CommandRunner
    cache_dir: Path
    fetcher: Fetcher | None = None
    helm: str = "helm"
    env: dict[str, str] = field(default_factory=dict)
    options: dict[str, Any] = field(default_factory=dict)
    """Per-component inputs the environment computes (e.g. the emulator plan)."""
    platform: str = ""
    """The node platform (`linux/arm64`); components whose images differ per platform
    (Istio 1.10) decide with it."""

    def artifact(self, art: Artifact, what: str | None = None) -> Path:
        """A verified copy of a pinned artifact under `<cache>/artifacts/` (Helm wants the
        chart's file name), placed from the fetch cache, which the Fetcher fills (or refuses
        to, offline)."""
        dest = self.cache_dir / "artifacts" / f"{art.sha256[:12]}-{art.filename}"
        if dest.is_file() and sha256_file(dest) == art.sha256:
            return dest  # placed already (clusters install in parallel)
        if self.fetcher is None:
            from mockyard.fetch.cache import Cache
            from mockyard.fetch.fetcher import Fetcher

            self.fetcher = Fetcher(Cache(self.cache_dir))
        return self.fetcher.download(art.url, sha256=art.sha256, dest=dest,
                                     what=what or art.filename)

    def helm_env(self) -> dict[str, str]:
        """Keep Helm's state inside the workspace cache, away from the user's Helm config."""
        base = self.cache_dir / "helm"
        return {
            "HELM_CACHE_HOME": str(base / "cache"),
            "HELM_CONFIG_HOME": str(base / "config"),
            "HELM_DATA_HOME": str(base / "data"),
            **self.env,
        }


class Component(Protocol):
    name: str
    after: tuple[str, ...]

    def check(self, profile: Profile) -> None:
        """Raise MockyardError if this component cannot be installed with `profile`."""

    def images(self, profile: Profile) -> list[str]: ...

    def artifacts(self, profile: Profile) -> dict[str, Artifact]:
        """Pinned files `install` fetches (manifests, charts), by key. The inventory that
        `mockyard lock` and offline `up` check is built from this, so `install` must only use
        artifacts listed here."""
        ...

    def install(self, cluster: ClusterHandle, ctx: ComponentContext) -> None: ...

    def wait_ready(self, cluster: ClusterHandle, ctx: ComponentContext) -> None: ...


class Registry:
    def __init__(self, components: Iterable[Component] = ()) -> None:
        self._by_name: dict[str, Component] = {}
        for c in components:
            self.register(c)

    def register(self, component: Component) -> None:
        self._by_name[component.name] = component

    @property
    def names(self) -> list[str]:
        return sorted(self._by_name)

    def get(self, name: str) -> Component:
        try:
            return self._by_name[name]
        except KeyError:
            raise MockyardError(
                f"unknown component {name!r} (known: {', '.join(self.names)})"
            ) from None

    def resolve(self, roles: Sequence[str], override: Sequence[str] | None) -> list[Component]:
        """Components for a cluster in install order."""
        names: list[str] = list(override) if override is not None else []
        if override is None:
            for role in roles:
                names += [n for n in ROLE_DEFAULTS.get(role, ()) if n not in names]
        return order([self.get(n) for n in dict.fromkeys(names)])


def _takes_platform(fn: Any) -> bool:
    import inspect

    try:
        return "platform" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def component_artifacts(component: Component, profile: Profile,
                        platform: str | None = None) -> dict[str, Artifact]:
    """`component.artifacts(profile)`, or none for a component without that method.
    Components whose method takes `platform` get it."""
    fn = getattr(component, "artifacts", None)
    if fn is None:
        return {}
    return dict(fn(profile, platform=platform) if _takes_platform(fn) else fn(profile))


def component_images(component: Component, profile: Profile,
                     platform: str | None = None) -> list[str]:
    """`component.images(profile)`, with `platform` for components that depend on it."""
    fn = component.images
    return list(fn(profile, platform=platform) if _takes_platform(fn) else fn(profile))


def component_image_platforms(component: Component, profile: Profile
                              ) -> dict[str, dict[str, str]]:
    """Tagged image -> platform manifest digests a component's profile pins for it (the
    published Istio pilot); the lock carries them and every fetch checks them."""
    fn = getattr(component, "image_platforms", None)
    return dict(fn(profile)) if fn is not None else {}


def order(components: Sequence[Component]) -> list[Component]:
    """Topological order by `after` (constraints on absent components are ignored)."""
    present = {c.name: c for c in components}
    done: list[Component] = []
    visiting: set[str] = set()

    def visit(c: Component) -> None:
        if c in done:
            return
        if c.name in visiting:
            raise MockyardError(f"component ordering cycle involving {c.name!r}")
        visiting.add(c.name)
        for dep in c.after:
            if dep in present:
                visit(present[dep])
        visiting.discard(c.name)
        done.append(c)

    for c in components:
        visit(c)
    return done
