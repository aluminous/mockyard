"""A Mockyard environment: the Kind clusters of one topology, their network and wiring.

Lifecycle: `up()` creates everything (or re-wires a running environment with the same shape),
`wire()` re-applies cross-cluster wiring, `status()` reports health, `down()` deletes. Several
`Environment` objects may coexist in one process; there is no global state.
"""

from __future__ import annotations

import os
import shutil
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from mockyard.cluster import dns
from mockyard.cluster.components import Component, Registry, default_registry, order
from mockyard.cluster.engine import ContainerEngine, NodeContainer
from mockyard.cluster.env_base import DOWN_HINT, EnvironmentBase, log
from mockyard.cluster.handle import ClusterHandle
from mockyard.cluster.health import StatusMixin
from mockyard.cluster.hub import HubMixin
from mockyard.cluster.images import (
    ImageSource,
    RuntimeImageSource,
    ensure_node_image,
)
from mockyard.cluster.inventory import topology_lock_path
from mockyard.cluster.kind import (
    KUBELET_CGROUPFS_PATCH,
    KindTool,
    containerd_cgroupfs_patch,
    kind_config,
    ready_after,
)
from mockyard.cluster.mirror import NODE_CONFIG_VERSION
from mockyard.cluster.mirror_env import ENV_LABEL, ROLE, ROLE_LABEL, WORKSPACE_LABEL, MirrorMixin
from mockyard.cluster.mounts import hub_mounts, prepare_share
from mockyard.cluster.offline import OfflineMixin
from mockyard.cluster.profiles import Profile, load_profile
from mockyard.cluster.provision import ProvisionMixin
from mockyard.cluster.registry import (
    ClusterRecord,
    EnvLayout,
    EnvRecord,
    save_record,
)
from mockyard.cluster.resolve import RunRegistryClient
from mockyard.cluster.status import (
    RECREATE_HINT,
)
from mockyard.cluster.topology import Topology, load_topology, shape_hash
from mockyard.cluster.wiring import WiringMixin, WiringReport
from mockyard.core import naming, timing
from mockyard.core.errors import MockyardError, TopologyError
from mockyard.core.runner import CommandRunner
from mockyard.fetch.cache import Cache, default_cache_dir
from mockyard.fetch.fetcher import Fetcher, offline_from_env
from mockyard.fetch.lock import Lock, load_lock

ClusterHook = Callable[["Environment", ClusterHandle], None]
REAPPLIED = ("emulators", "jenkins")
"""Hub components re-applied by `up` on a running environment (not part of the shape hash)."""


@dataclass
class EnvironmentHooks:
    """Extension points for later milestones; each hook runs once per cluster, in parallel.

    `components` runs after the built-in components (Argo Rollouts, Istio) are ready.
    """

    components: list[ClusterHook] = field(default_factory=list)


@dataclass
class UpResult:
    created: bool
    seconds: float
    wiring: WiringReport
    timings: timing.Run | None = None


@dataclass
class DownResult:
    deleted: list[str]
    network_removed: bool
    purged: bool
    seconds: float
    timings: timing.Run | None = None


class Environment(
    OfflineMixin, ProvisionMixin, WiringMixin, StatusMixin, MirrorMixin, HubMixin,
    EnvironmentBase
):
    def __init__(
        self,
        topology: Topology,
        *,
        workspace: Path | None = None,
        runner: CommandRunner | None = None,
        fetcher: Fetcher | None = None,
        hooks: EnvironmentHooks | None = None,
        image_source: ImageSource | RuntimeImageSource | None = None,
        registry: Registry | None = None,
        offline: bool | None = None,
        bundle: Path | None = None,
        cache_dir: Path | None = None,
        lock: Lock | None = None,
        lock_path: Path | None = None,
        lenient: bool = False,
    ) -> None:
        """`fetcher` (a `mockyard.fetch.Fetcher`) is the only way out to the network; by
        default one on `cache_dir` (`$MOCKYARD_CACHE`, else `<workspace>/.tools/cache`).
        `offline` (default `$MOCKYARD_OFFLINE`, forced by `bundle`) refuses every network
        request and fails `up` before anything is created if an artifact is missing. `lock`
        (default: `<topology>.lock.yaml` next to the topology file, when present) pins image
        tags and records the derived images' digests. `lenient` (`down`, which needs only the
        names, the network and `env.json`): no lock is read, and a profile file or component
        that cannot be loaded does not stop it."""
        self.topology = topology
        self.name = topology.name
        self.workspace = (workspace or topology.base_dir).resolve()
        self.runner = runner or CommandRunner()
        self.layout = EnvLayout(self.workspace, topology.name)
        self.engine = ContainerEngine(topology.runtime.provider, self.runner)
        self.network = naming.network_name(topology.name)
        self.hooks = hooks or EnvironmentHooks()
        self.bundle = bundle
        if offline is None:
            offline = fetcher.offline if fetcher is not None else offline_from_env()
        self.offline = bool(bundle) or offline
        if fetcher is not None and self.offline and not fetcher.offline:
            raise MockyardError("an offline environment needs an offline fetcher")
        self.cache_dir = (fetcher.cache.root if fetcher is not None else
                          cache_dir or default_cache_dir(self.workspace))
        self._fetcher = fetcher or Fetcher(Cache(self.cache_dir), offline=self.offline)
        self.client = RunRegistryClient(self._fetcher)
        src = topology.source
        self.lock_path = lock_path or (topology_lock_path(src) if src else None)
        self.lock = lock
        if (self.lock is None and not lenient and self.lock_path is not None
                and self.lock_path.is_file()):
            self.lock = load_lock(self.lock_path)
        by_ref: dict[str, Profile] = {}
        for c in topology.clusters.values():
            if c.profile not in by_ref:
                try:
                    by_ref[c.profile] = load_profile(c.profile, topology.base_dir)
                except TopologyError:
                    if not lenient:
                        raise
                    by_ref[c.profile] = load_profile("modern", topology.base_dir)  # names only
        self.profiles = {k: by_ref[c.profile] for k, c in topology.clusters.items()}
        self.subnets = topology.subnets()
        self.registry = registry or default_registry()
        self.components: dict[str, list[Component]] = {}
        for key, spec in topology.clusters.items():
            try:
                self.components[key] = self.registry.resolve(spec.roles, spec.components)
            except MockyardError as e:
                if lenient:
                    self.components[key] = []
                    continue
                raise TopologyError(
                    str(topology.source or "topology"), [f"clusters.{key}.components: {e}"]
                ) from None
        hub = self.components[topology.hub_key]
        for name, spec in (("emulators", topology.emulators), ("jenkins", topology.jenkins)):
            if spec is not None and spec.enabled and not any(c.name == name for c in hub):
                hub.append(self.registry.get(name))
        self.components[topology.hub_key] = order(hub)
        names = {k: [c.name for c in v] for k, v in self.components.items()}
        # The emulator Pod and Jenkins are (re)applied by every `up`: no forced recreation.
        shape = {k: [n for n in v if n not in REAPPLIED] for k, v in names.items()}
        self.topology_hash = shape_hash(topology, self.profiles, shape)
        self.image_source: ImageSource | RuntimeImageSource = (
            image_source or self._default_image_source())
        self.clusters: dict[str, ClusterHandle] = {}
        for key, spec in topology.clusters.items():
            kind_name = naming.kind_cluster_name(topology.name, key)
            self.clusters[key] = ClusterHandle(
                key=key,
                name=kind_name,
                roles=tuple(spec.roles),
                node_name=naming.node_name(kind_name),
                kubeconfig=self.layout.kubeconfig(key),
                profile=self.profiles[key],
                runner=self.runner,
                components=tuple(names[key]),
                egress_source=lambda key=key: self.egress_attempts(key),
                images_source=lambda key=key, since=None: self.undeclared_images(
                    key, since=since),
                node_engine=lambda: self.engine,
                node_exec=lambda cmd, kind_name=kind_name: self.engine.exec(
                    naming.node_name(kind_name), cmd),
            )

    @property
    def image_source_name(self) -> str:
        """`curl-oci` or `runtime`: the topology's choice; by default `curl-oci` when the
        system curl exists, and always `curl-oci` offline (the cache is the only store)."""
        chosen = self.topology.images.source
        if self.offline:
            return "curl-oci"
        if chosen is None:
            return "curl-oci" if shutil.which(os.environ.get("MOCKYARD_CURL", "curl")) else (
                "runtime")
        return chosen

    def _default_image_source(self) -> ImageSource | RuntimeImageSource:
        if self.image_source_name == "curl-oci":
            from mockyard.fetch.sources import CurlOciImageSource

            return CurlOciImageSource(self.client)
        return RuntimeImageSource(self.engine)

    @classmethod
    def load(cls, path: Path, *, name: str | None = None, lenient: bool = False,
             **kwargs: object) -> Environment:
        """Load a topology file; `name` overrides the environment name (tests). `lenient`
        (what `down` uses): folders and files the topology names need not exist, and no lock
        is read."""
        topology = load_topology(path, strict=not lenient)
        if name is not None:
            topology = topology.renamed(name)
        return cls(topology, lenient=lenient, **kwargs)  # type: ignore[arg-type]

    # -- up ----------------------------------------------------------------------------------
    def up(self) -> UpResult:
        # Each image reference is resolved at most once per `up` (docs/performance.md).
        with self._timed("up") as root, self.client.remembering():
            result = self._up()
            root.detail["created"] = result.created
        result.timings = self.last_timings
        return result

    def wire(self) -> WiringReport:
        if self.record() is None:  # before the config sync or an image build
            raise MockyardError(f"environment {self.name!r} is not up", hint="run `mockyard up`")
        with self._timed("wire"):
            record = self.record()
            if record is not None and not self.node_config_current(record):
                raise self.old_environment_error()
            if record is not None:
                with timing.span("dev takeovers"):
                    self.dev_restore_stale()
            # Before the Jenkins manifests are compared: they carry the hostnames of this config.
            with timing.span("config sync"):
                self.sync_emulator_config()
            changes = self.derived_changes()
            if record is not None:
                self.ensure_registry()  # the proxy serves a new derived image before it rolls
            if changes:
                self.refresh_derived(changes)
            if record is not None and "jenkins" not in changes:
                self.refresh_jenkins_settings(record)
            report = self._wire()
            if record is not None:
                self.dev_reassert()
            self._record_derived()
            return report

    # -- derived images (emulators, Jenkins) ---------------------------------------------------
    def derived_images(self) -> dict[str, str]:
        """recipe -> the image tag the current inputs build (built from the cache if needed).
        The emulator tag hashes Mockyard's own source, so a code change gives a new tag."""
        out: dict[str, str] = {}
        if self.emulators_enabled:
            out["emulators"] = self.emulator_build().name
        if self.jenkins_enabled:
            out["jenkins"] = self.jenkins_build().name
        return out

    def derived_changes(self) -> dict[str, tuple[str, str]]:
        """recipe -> (recorded tag, current tag) for every derived image whose tag differs from
        the one `env.json` recorded (an environment recorded before tags were kept counts as
        changed: the refresh is idempotent). Empty when the environment is not recorded."""
        record = self.record()
        if record is None:
            return {}
        with timing.span("derived images check"):
            current = self.derived_images()
        return {r: (record.derived_images.get(r, ""), tag) for r, tag in current.items()
                if record.derived_images.get(r) != tag}

    def refresh_derived(self, changes: dict[str, tuple[str, str]]) -> None:
        """Bring the running environment onto new derived images: re-apply the hub components
        that run them with the new tag, which rolls their Pods; the nodes pull the new image
        through the registry proxy (`ensure_registry`, called before, serves it from the
        cache). `hub_setup` (re-applied by the wiring that follows) picks up the new
        `${emulators.image}`. Old images stay in the nodes."""
        with timing.span("derived images refresh",
                         changed=", ".join(f"{r}: {new}" for r, (_, new) in changes.items())):
            for r, (old, new) in changes.items():
                log.info("%s image changed%s: %s; rolling its workloads", r,
                         f" from {old}" if old else "", new)
            reapply = [n for n in REAPPLIED if n in changes and n in self.hub.components]
            if "emulators" in reapply:
                self.wire_spinnaker_accounts()
            if reapply:
                self.install_components(only=reapply)

    def refresh_jenkins_settings(self, record: EnvRecord) -> None:
        """`wire`: apply the Jenkins manifests again when the topology renders others than the
        recorded ones (`jenkins.security`, `executors`, `labels`, `env`, `hostnames`, `agents`,
        the first CasC file or secrets folder), and wait for Jenkins. A changed init script,
        user list or container environment restarts the Jenkins pod, which is then a clean
        Jenkins configured from code (build history is gone), exactly as `up` does it."""
        current = self.jenkins_manifests_hash()
        if not current or current == record.jenkins_applied:
            return
        with timing.span("jenkins settings refresh"):
            log.info("jenkins settings changed in the topology: applying them (the Jenkins "
                     "pod restarts, as a clean Jenkins, if its init script, users or "
                     "environment changed)")
            self.install_components(only=["jenkins"])

    def _record_derived(self) -> None:
        record = self.record()
        if record is None:
            return
        update = {"derived_images": self.derived_images(),
                  "jenkins_applied": self.jenkins_manifests_hash()}
        if any(getattr(record, k) != v for k, v in update.items()):
            save_record(self.layout.env_json, record.model_copy(update=update))

    def push_config(self, *, reconcile: bool = True) -> dict[str, Any]:
        with self._timed("config-push"):
            return super().push_config(reconcile=reconcile)

    def _up(self) -> UpResult:
        start = time.monotonic()
        if self.bundle is not None:  # first: the config sync reads git sources from it
            with timing.span("bundle import", bundle=str(self.bundle)):
                self.import_bundle(self.bundle)
        with timing.span("config sync"):
            prepare_share(self.layout)
            self.sync_emulator_config()
            self._jenkins_config_changed = self.sync_jenkins_config()
        with timing.span("existing state"):
            self.check_components()
            state = self._existing_state()  # refuses a changed or broken environment first
        # Every outside artifact, before anything is created: fetched into the cache, or
        # (offline) checked to be there, naming what is missing.
        self.prefetch()
        with timing.span("check wiring"):
            self.check_wiring()
        with timing.span("local images"):
            self.check_local_images()
        if state == "running":
            record = self.record()
            resume = record is not None and not record.complete
            if resume:
                log.warning("the previous `up` of environment %s did not finish; running its "
                            "remaining steps", self.name)
            else:
                log.info("environment %s is already running; re-applying wiring", self.name)
            with timing.span("dev takeovers"):
                self.dev_restore_stale()
            self.ensure_registry()
            self.canary()
            dns_changed: list[str] = []
            if resume:  # what creation runs after the record (installs are idempotent)
                dns_changed = self._finish_up()
            else:
                # A new emulator image (code change) rolls the pod; Jenkins is (re)applied too.
                reapply = [n for n in REAPPLIED if n in self.hub.components]
                if reapply:
                    self.wire_spinnaker_accounts()
                    self.install_components(only=reapply)
            with timing.span("wire"):
                report = self._wire()
            if resume:
                report.dns_changed = dns_changed
            self.dev_reassert()
            self._record_derived()
            if resume:
                self._mark_complete()
            return UpResult(False, time.monotonic() - start, report)

        log.info("creating environment %s (%d clusters)", self.name, len(self.clusters))
        tools = {h.key: self.kind_tool(h.profile) for h in self.clusters.values()}
        with timing.span("kind binary"):
            for tool in {t.path: t for t in tools.values()}.values():
                tool.ensure()
        node_images_local = {}
        for ref in dict.fromkeys(h.profile.node_image for h in self.clusters.values()):
            with timing.span("node image", ref=ref) as s:
                node_images_local[ref] = ensure_node_image(
                    self.engine, self.pinned_ref(ref), self.image_source)
                s.detail["local"] = node_images_local[ref]
        self._write_configs(node_images_local)
        with timing.span("network") as s:
            s.detail["created"] = self.engine.ensure_network(self.network)
            if s.detail["created"]:
                log.info("created network %s", self.network)
        self.ensure_registry()  # nodes pull through it from their first pull on

        def create(h: ClusterHandle) -> None:
            t0 = time.monotonic()
            output = tools[h.key].create_cluster(
                h.name,
                config=self.layout.kind_config(h.key),
                kubeconfig=h.kubeconfig,
                env=self.engine.kind_env(self.network),
            )
            h.kubeconfig.chmod(0o600)
            waited = ready_after(output or "")
            if waited is not None:  # the rest is node start, kubeadm, CNI, StorageClass
                timing.annotate(kind_ready_wait_s=round(waited, 1))
            log.info("cluster %s created in %.1fs", h.name, time.monotonic() - t0)

        self._parallel(create, self.clusters.values(), "creating clusters", hint=DOWN_HINT,
                       span="kind create")
        self._parallel(self._wait_ready, self.clusters.values(), "waiting for clusters",
                       span="wait ready")
        with timing.span("registry"):
            self._write_record(tools)  # complete=False until the end of this `up`
        self.write_proxy_config()  # now with the node names
        self.canary()
        dns_changed = self._finish_up()
        with timing.span("wire"):
            report = self._wire()
        report.dns_changed = dns_changed
        self._record_derived()
        self._mark_complete()
        seconds = time.monotonic() - start
        log.info("environment %s is up in %.1fs", self.name, seconds)
        return UpResult(True, seconds, report)

    def _finish_up(self) -> list[str]:
        """The steps of `up` after the nodes are recorded (also run by an `up` that finds the
        record of one that did not finish); returns what `_apply_dns` changed."""
        # CoreDNS first, before any hook starts a workload that could cache a negative answer.
        dns_changed = self._apply_dns()
        self.apply_egress()  # packet rules before any workload starts
        self.prune_node_image_blobs()
        # Before the emulator Pod starts: the Spinnaker container mounts this Secret.
        self.wire_spinnaker_accounts()
        self.install_components()
        for hook in self.hooks.components:
            self._parallel(lambda h, hook=hook: hook(self, h), self.clusters.values(), "components")
        return dns_changed

    def _mark_complete(self) -> None:
        record = self.record()
        if record is not None and not record.complete:
            save_record(self.layout.env_json, record.model_copy(update={"complete": True}))

    def foreign_workspace(self) -> str | None:
        """The workspace named on this environment's registry proxy when it is not this one
        (another checkout of the same topology has the same container names); None when the
        proxy is absent or carries no workspace label (started by an older Mockyard)."""
        state = self.proxy_state()
        if state is None:
            return None
        labels = state[1]
        if labels.get(ENV_LABEL) != self.name or labels.get(ROLE_LABEL) != ROLE:
            return None
        owner = labels.get(WORKSPACE_LABEL)
        return owner if owner and owner != str(self.workspace) else None

    def _existing_state(self) -> str:
        """'absent' (create it) or 'running' (healthy, same shape). Raises otherwise."""
        record = self.record()
        if record is None and (owner := self.foreign_workspace()):
            raise MockyardError(
                f"environment {self.name!r} belongs to the workspace {owner}",
                hint="run `mockyard down` there (or `mockyard down --force` here if that "
                "workspace is gone), or give this checkout another environment name")
        nodes = self._nodes()
        present = [h for h in self.clusters.values() if h.node_name in nodes]
        foreign = [h for h in present if self.network not in nodes[h.node_name].networks]
        if foreign:
            names = ", ".join(h.node_name for h in foreign)
            raise MockyardError(
                f"container(s) {names} exist but are not on network {self.network}; another "
                "environment or tool uses these names",
                hint="rename the environment or delete those containers",
            )
        on_network = [n for n in nodes.values() if self.network in n.networks]
        if not present and not on_network:
            if record is not None:
                log.info("removing stale state file (env.json) %s", self.layout.env_json)
                self.layout.env_json.unlink(missing_ok=True)
            return "absent"
        if record is not None and not self.node_config_current(record):
            raise self.old_environment_error()
        if record is not None and record.topology_hash != self.topology_hash:
            raise MockyardError(
                f"environment {self.name!r} exists with a different topology (clusters, "
                "profiles, subnets, runtime or mounts changed)",
                hint="environments are recreate-only: run `mockyard down` then `mockyard up`",
            )
        if record is None or len(present) != len(self.clusters) or len(on_network) != len(present):
            raise MockyardError(
                f"environment {self.name!r} is incomplete ({len(present)} of "
                f"{len(self.clusters)} clusters present, state file (env.json) "
                f"{'found' if record else 'missing'})",
                hint=DOWN_HINT,
            )
        status = self.status(probes=False)
        if not all(c.infra_healthy for c in status.clusters):
            problems = "; ".join(status.problems()) or "unknown problem"
            raise MockyardError(
                f"environment {self.name!r} exists but is not healthy: {problems}",
                hint=RECREATE_HINT,
            )
        return "running"

    def _write_configs(self, node_images_local: dict[str, str] | None = None) -> None:
        self.layout.kind_dir.mkdir(parents=True, exist_ok=True)
        self.layout.kubeconfig_dir.mkdir(parents=True, exist_ok=True)
        self.layout.kubeconfig_dir.chmod(0o700)
        prepare_share(self.layout)
        self.write_node_registry_config()
        for h in self.clusters.values():
            mounts = hub_mounts(self.layout, self.topology.mounts.mocks) if h.is_hub else []
            mounts.append(self.certs_mount())
            image = (node_images_local or {}).get(h.profile.node_image, h.profile.node_image)
            patches, json_patches = self.containerd_patches(h)
            kubeadm_patches = []
            if self.topology.runtime.cgroup_driver == "cgroupfs":
                patches = [*patches, containerd_cgroupfs_patch()]
                kubeadm_patches = [KUBELET_CGROUPFS_PATCH]
            cfg = kind_config(node_image=image, subnets=self.subnets[h.key], mounts=mounts,
                              containerd_patches=patches, containerd_json_patches=json_patches,
                              kubeadm_patches=kubeadm_patches)
            self.layout.kind_config(h.key).write_text(yaml.safe_dump(cfg, sort_keys=False))

    def _wait_ready(self, h: ClusterHandle) -> None:
        with timing.span("node Ready", cluster=h.key):
            h.kubectl.run(
                "wait", "nodes", "--all", "--for=condition=Ready", "--timeout=180s", timeout=200
            )
        with timing.span("coredns rollout", cluster=h.key):
            h.kubectl.rollout_status("deployment/coredns", namespace=dns.COREDNS_NAMESPACE)

    def _write_record(self, tools: dict[str, KindTool]) -> None:
        versions = {f"kind-{t.pin.version}": t.version() for t in tools.values()}
        try:
            engine = self.engine.version()
            versions[f"{self.engine.provider}-client"] = engine["client"]
            versions[f"{self.engine.provider}-server"] = engine["server"]
        except MockyardError:
            pass
        clusters = {
            h.key: ClusterRecord(
                kind_name=h.name,
                node_name=h.node_name,
                roles=list(h.roles),
                profile=self.topology.clusters[h.key].profile,
                kubeconfig=str(h.kubeconfig),
                pod_subnet=str(self.subnets[h.key].pod),
                service_subnet=str(self.subnets[h.key].service),
                node_ip=self.engine.node_ip(h.node_name, self.network),
                kind_version=h.profile.kind.version,
                node_image=h.profile.node_image,
            )
            for h in self.clusters.values()
        }
        record = EnvRecord(
            name=self.name,
            topology_path=str(self.topology.source) if self.topology.source else None,
            topology_hash=self.topology_hash,
            provider=self.engine.provider,
            network=self.network,
            created_at=datetime.now(UTC),
            tool_versions=versions,
            clusters=clusters,
            node_config=NODE_CONFIG_VERSION,
            complete=False,
        )
        save_record(self.layout.env_json, record)

    # -- down --------------------------------------------------------------------------------
    def down(self, *, purge: bool = False, force: bool = False) -> DownResult:
        """`force`: also when the registry proxy names another workspace as the owner (that
        workspace is gone)."""
        # A purge deletes .mockyard/<env>/ (timings included): nothing is written then.
        with self._timed("down", persist=not purge):
            result = self._down(purge=purge, force=force)
        result.timings = self.last_timings
        return result

    def _down(self, *, purge: bool = False, force: bool = False) -> DownResult:
        start = time.monotonic()
        record = self.record()
        if record is None and not force and (owner := self.foreign_workspace()):
            raise MockyardError(
                f"environment {self.name!r} belongs to the workspace {owner}",
                hint="run `mockyard down` there, or pass --force (when that workspace is gone)")
        with timing.span("list nodes"):
            nodes = self._nodes()
        names = {h.name: h.kubeconfig for h in self.clusters.values()}
        recorded = set()
        if record:
            for c in record.clusters.values():
                names.setdefault(c.kind_name, Path(c.kubeconfig))
                recorded.add(c.node_name)
        for n in nodes.values():
            if self.network in n.networks and n.cluster:
                names.setdefault(n.cluster, self.layout.kubeconfig_dir / f"{n.cluster}.yaml")
        present = {
            n.cluster or n.name.removesuffix(naming.NODE_SUFFIX): n
            for n in nodes.values()
            if (n.cluster or n.name.removesuffix(naming.NODE_SUFFIX)) in names
            # a same-named container elsewhere is not ours (`up` refuses it too)
            and (self.network in n.networks or n.name in recorded)
        }
        def delete(item: tuple[str, NodeContainer]) -> str:
            cluster, node = item
            log.info("deleting cluster %s", cluster)
            # Not `kind delete cluster`: it waits out the node's 10 s stop timeout
            # (docs/performance.md); this removes the same container and volumes at once.
            with timing.span("remove node", cluster=cluster) as s:
                s.detail["volumes"] = len(self.engine.remove_node(node.name))
            return cluster

        deleted = []
        if present:
            with timing.span("delete clusters", parallel=True), \
                    ThreadPoolExecutor(max_workers=len(present)) as ex:
                deleted = list(ex.map(timing.wrap(delete), present.items()))
        leftovers = [n.name for n in self._nodes().values() if self.network in n.networks]
        leftovers += [f"volume {v}" for item in present.values()
                      for v in self.engine.node_volumes(item.name)]
        if leftovers:
            raise MockyardError(
                f"could not remove node container(s) or volume(s): {', '.join(leftovers)}",
                hint=f"remove them with `{self.engine.binary} rm -f <name>` (`volume rm` for "
                "volumes) and retry",
            )
        with timing.span("registry proxy removal"):
            self.remove_registry()
        with timing.span("network removal"):
            network_removed = self.engine.remove_network(self.network)
        for p in (self.layout.env_json,):
            p.unlink(missing_ok=True)
        for d in (self.layout.kubeconfig_dir, self.layout.kind_dir):
            shutil.rmtree(d, ignore_errors=True)
        if purge:
            shutil.rmtree(self.layout.root, ignore_errors=True)
        seconds = time.monotonic() - start
        log.info("environment %s removed in %.1fs", self.name, seconds)
        return DownResult(sorted(deleted), network_removed, purge, seconds)
