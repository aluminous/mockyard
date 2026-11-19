"""Shared state and helpers of `Environment` (split across mixins by concern)."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import TypeVar

from mockyard.cluster.components import Component, Registry
from mockyard.cluster.engine import ContainerEngine, NodeContainer
from mockyard.cluster.handle import ClusterHandle
from mockyard.cluster.images import (
    ImageSource,
)
from mockyard.cluster.kind import KindTool
from mockyard.cluster.kubeconfig import (
    ClusterCredentials,
    build_kubeconfig,
    credential_files,
    current_server,
    host_file_name,
    host_files_name,
    read_credentials,
    write_private,
    write_private_files,
)
from mockyard.cluster.profiles import Profile
from mockyard.cluster.registry import (
    EnvLayout,
    EnvRecord,
    load_record,
)
from mockyard.cluster.resolve import RunRegistryClient
from mockyard.cluster.topology import KubeconfigSpec, Topology
from mockyard.core import timing
from mockyard.core.errors import CommandError, MockyardError
from mockyard.core.runner import CommandRunner
from mockyard.fetch.fetcher import Fetcher
from mockyard.fetch.lock import Lock

log = logging.getLogger("mockyard")
T = TypeVar("T")

VERIFY_TIMEOUT = 120.0
DOWN_HINT = "run `mockyard down` to remove what was created, then `mockyard up` again"


class EnvironmentBase:
    """Attributes set by `Environment.__init__`, accessors and the parallel helper."""

    topology: Topology
    name: str
    workspace: Path
    runner: CommandRunner
    layout: EnvLayout
    engine: ContainerEngine
    network: str
    registry: Registry
    components: dict[str, list[Component]]
    topology_hash: str
    image_source: ImageSource
    clusters: dict[str, ClusterHandle]
    profiles: dict[str, Profile]
    _fetcher: Fetcher
    client: RunRegistryClient
    cache_dir: Path
    offline: bool
    bundle: Path | None
    lock: Lock | None
    lock_path: Path | None
    _node_platform: str | None = None
    last_timings: timing.Run | None = None
    """The last `up`/`wire`/`down` of this object, with its span tree (docs/performance.md)."""

    # -- accessors ---------------------------------------------------------------------------
    @property
    def hub(self) -> ClusterHandle:
        return self.clusters[self.topology.hub_key]

    def cluster(self, key: str) -> ClusterHandle:
        try:
            return self.clusters[key]
        except KeyError:
            raise MockyardError(
                f"no cluster {key!r} in environment {self.name!r}",
                hint=f"clusters: {', '.join(self.clusters)}",
            ) from None

    def kubeconfig_entry(self, ref: str | None = None) -> KubeconfigSpec:
        """The `kubeconfigs` entry `<namespace>/<secret>`; without `ref`, the only one."""
        specs = self.topology.kubeconfigs
        names = [f"{s.namespace}/{s.secret}" for s in specs]
        if not specs:
            raise MockyardError(
                f"the topology of {self.name!r} has no kubeconfigs entries",
                hint="per cluster: `mockyard kubeconfig <cluster>` "
                f"(clusters: {', '.join(self.clusters)})",
            )
        if ref is None:
            if len(specs) == 1:
                return specs[0]
            raise MockyardError(
                f"the topology has {len(specs)} kubeconfigs entries: name one",
                hint=f"`--secret <namespace>/<secret>`; entries: {', '.join(names)}",
            )
        if ref in names:
            return specs[names.index(ref)]
        files = [f"{s.namespace}/{s.files}" for s in specs]
        if ref in files:
            return specs[files.index(ref)]
        raise MockyardError(f"no kubeconfigs entry {ref!r}", hint=f"entries: {', '.join(names)}")

    def host_kubeconfig(self, ref: str | None = None) -> Path:
        """Write the kubeconfig of a `kubeconfigs` entry for use on this machine, from its
        current topology and the clusters' service-account tokens (docs/topology.md,
        "Kubeconfigs for the hub"); returns its path."""
        spec = self.kubeconfig_entry(ref)
        if self.record() is None:
            raise MockyardError(f"environment {self.name!r} is not running",
                                hint="run `mockyard up`")
        path = self.layout.kubeconfig_dir / host_file_name(spec)
        write_private(path, build_kubeconfig(spec, self._host_credentials(spec)))
        return path

    def host_credential_files(self, ref: str | None = None) -> Path:
        """Write the token, CA and server files of a `kubeconfigs` entry (the keys of its
        `files` Secret, with the host's server URLs) into a folder; returns the folder."""
        spec = self.kubeconfig_entry(ref)
        if self.record() is None:
            raise MockyardError(f"environment {self.name!r} is not running",
                                hint="run `mockyard up`")
        folder = self.layout.kubeconfig_dir / host_files_name(spec)
        write_private_files(folder, credential_files(spec, self._host_credentials(spec)))
        return folder

    def _host_credentials(self, spec: KubeconfigSpec) -> dict[str, ClusterCredentials]:
        creds = {}
        for key in dict.fromkeys(spec.contexts.values()):
            h = self.cluster(key)
            if not h.kubeconfig.is_file():
                raise MockyardError(f"no kubeconfig for {key} yet", hint="run `mockyard up`")
            cred = read_credentials(h.kubectl, current_server(h.kubeconfig),
                                    spec.service_account)
            if cred is None:
                raise MockyardError(f"no service-account token in cluster {key} yet",
                                    hint="run `mockyard wire`")
            creds[key] = cred
        return creds

    def refresh_host_credentials(self, spec: KubeconfigSpec) -> list[Path]:
        """Rewrite the host files of `spec` that exist (after a token rotation)."""
        out = []
        kc = self.layout.kubeconfig_dir / host_file_name(spec)
        folder = self.layout.kubeconfig_dir / host_files_name(spec)
        if kc.is_file():
            out.append(self.host_kubeconfig(f"{spec.namespace}/{spec.secret}"))
        if folder.is_dir():
            out.append(self.host_credential_files(f"{spec.namespace}/{spec.secret}"))
        return out

    def kind_tool(self, profile: Profile) -> KindTool:
        return KindTool(profile.kind, self.layout.tools_dir, self.runner, fetcher=self._fetcher)

    @property
    def fetcher(self) -> Fetcher:
        """The one way out to the network (`mockyard.fetch`); offline it refuses everything."""
        return self._fetcher

    def node_platform(self) -> str:
        """`linux/<arch>` of the container runtime (what the Kind nodes run)."""
        cached = getattr(self, "_node_platform", None)
        if cached is None:
            from mockyard.cluster.images import node_platform

            cached = node_platform(self.engine)
            self._node_platform = cached
        return cached

    def pinned_ref(self, ref: str) -> str:
        """`ref` with the lock's digest when the lock pins its tag (else unchanged)."""
        from mockyard.cluster.images import parse_ref

        if self.lock is None:
            return ref
        r = parse_ref(ref)
        if r.digest:
            return ref
        locked = self.lock.image(f"{r.name}:{r.tag}")
        return locked.pinned_ref if locked is not None and locked.digest else ref

    def record(self) -> EnvRecord | None:
        return load_record(self.layout.env_json)

    # -- timings -----------------------------------------------------------------------------
    @property
    def timings_dir(self) -> Path:
        return self.layout.root / "timings"

    @contextmanager
    def _timed(self, command: str, *, persist: bool = True) -> Iterator[timing.Span]:
        """The root span of one lifecycle command (or a span in the caller's recorder);
        afterwards `last_timings` holds it and, with `persist`, it is written to
        `.mockyard/<env>/timings/<command>-<timestamp>.json` (plus `-latest` copies)."""
        held: list[tuple[timing.Recorder, timing.Span]] = []
        try:
            with timing.recording(command, env=self.name) as (rec, root):
                held.append((rec, root))
                yield root
        finally:
            if held:
                rec, root = held[0]
                run = timing.Run(command, rec, root)
                if persist and root.detail.get("persist", True):
                    root.detail.pop("persist", None)
                    run.path = timing.persist(run.to_dict(env=self.name), self.timings_dir,
                                              command)
                root.detail.pop("persist", None)
                self.last_timings = run

    # -- helpers -----------------------------------------------------------------------------
    def _nodes(self) -> dict[str, NodeContainer]:
        try:
            return {n.name: n for n in self.engine.kind_nodes()}
        except CommandError as e:
            raise MockyardError(
                f"cannot list containers with {self.engine.binary}: {e.message.splitlines()[0]}",
                hint=f"is the {self.engine.provider} service running? try `mockyard doctor`",
            ) from None

    def _parallel(
        self,
        fn: Callable[[ClusterHandle], T],
        handles: Iterable[ClusterHandle],
        what: str,
        *,
        hint: str | None = None,
        span: str | None = None,
    ) -> dict[str, T]:
        """Run `fn` for every cluster at once; `what` names the step in errors, `span` (default
        `what`) in the timings (one parallel span, one child per cluster)."""
        name = span or what
        items: Sequence[ClusterHandle] = list(handles)
        if not items:
            return {}

        def one(h: ClusterHandle) -> T:
            with timing.span(name, cluster=h.key):
                return fn(h)

        with timing.span(name, parallel=True), ThreadPoolExecutor(max_workers=len(items)) as ex:
            futures = {h.key: ex.submit(timing.wrap(one), h) for h in items}
        results: dict[str, T] = {}
        errors: dict[str, MockyardError] = {}
        for key, fut in futures.items():
            try:
                results[key] = fut.result()
            except MockyardError as e:
                errors[key] = e
        if errors:
            if len(errors) == 1:
                key, err = next(iter(errors.items()))
                raise MockyardError(f"{what} failed in {key}: {err.message}", err.hint or hint)
            detail = "\n".join(f"  {k}: {e.message}" for k, e in errors.items())
            first_hint = next((e.hint for e in errors.values() if e.hint), None)
            raise MockyardError(
                f"{what} failed in {len(errors)} clusters:\n{detail}", first_hint or hint
            )
        return results
