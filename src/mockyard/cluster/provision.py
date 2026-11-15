"""Checks before creation, the images each cluster runs, and component installation."""

from __future__ import annotations

import time
from typing import Any

from mockyard.cluster import probe
from mockyard.cluster.components import ComponentContext, argo_rollouts, istio
from mockyard.cluster.components.base import component_images
from mockyard.cluster.env_base import EnvironmentBase, log
from mockyard.cluster.handle import ClusterHandle
from mockyard.cluster.hub import HubMixin
from mockyard.cluster.images import discard_layer_blobs, parse_ref
from mockyard.cluster.setup import render_files, render_hub_setup
from mockyard.core import timing
from mockyard.core.errors import MockyardError, TopologyError


class ProvisionMixin(HubMixin, EnvironmentBase):
    # -- checks, images, components -----------------------------------------------------------
    def check(self) -> None:
        """Fail fast, before anything is created: components supported by each cluster's
        profile, and target_setup files rendering for every target."""
        self.check_components()
        self.check_wiring()

    def check_components(self) -> None:
        problems = []
        for key, comps in self.components.items():
            for c in comps:
                try:
                    c.check(self.profiles[key])
                except MockyardError as e:
                    problems.append(f"clusters.{key}.components: {e.message}")
        if problems:
            raise TopologyError(
                str(self.topology.source or "topology"),
                problems,
                hint="leave unsupported components out with `components: [...]` on the cluster",
            )

    def check_wiring(self) -> None:
        if self.emulators_enabled:
            exposed = self.exposed_to_targets()  # raises on unknown names
            taken = {h for e in self.topology.expose for h in e.hostnames}
            clash = sorted(
                taken & {h for _, hs in exposed.values() for h in hs}
                | taken & set(self.alias_hostnames(self.hub))
            )
            if clash:
                raise TopologyError(
                    str(self.topology.source or "topology"),
                    [f"expose hostnames also used by the emulators: {', '.join(clash)}"],
                )
        for h in self.targets():
            render_files(self.topology.target_setup, self.setup_variables(h))
        if self.topology.hub_setup:
            render_hub_setup(self.topology.hub_setup, self.setup_variables(self.hub))

    def targets(self) -> list[ClusterHandle]:
        return [h for h in self.clusters.values() if h.is_target]

    def required_images(self, h: ClusterHandle, platform: str | None = None) -> list[str]:
        """Tagged references this cluster's pods run on node `platform` (None: what does not
        depend on it, i.e. the official images): the probe, its components, `images:`. The
        registry proxy serves each one to the nodes of the clusters that list it."""
        refs = [probe.PROBE_IMAGE]
        for c in self.components[h.key]:
            refs += component_images(c, h.profile, platform)
        for img in self.topology.pinned_images:  # local images come from the runtime's store
            if h.key in self.topology.image_clusters(img):
                refs.append(img.ref)
        return list(dict.fromkeys(str(parse_ref(r)) for r in refs))

    def prune_node_image_blobs(self) -> None:
        """Discard the layer blobs of the images baked into each node image (once, at
        creation; images pulled later keep none)."""
        def prune(h: ClusterHandle) -> int:
            freed = discard_layer_blobs(self.engine, h.node_name)
            log.info("%s: discarded %.0f MB of the node image's layer blobs", h.key, freed / 1e6)
            return freed

        self._parallel(prune, self.clusters.values(), "pruning node image blobs",
                       span="node image blobs")

    def component_context(self, only: list[str] | None = None) -> ComponentContext:
        options: dict[str, Any] = {}
        if only is None or "argo-rollouts" in only:
            options[argo_rollouts.SETUP_OPTION] = self.rollouts_setup()
        options[istio.TUNING_OPTION] = self.topology.istio.harness_tuning
        if self.emulators_enabled:
            options["emulators"] = self.emulator_plan()
        if self.jenkins_enabled:
            options["jenkins"] = self.jenkins_plan()
        return ComponentContext(
            self.runner, self.cache_dir, self._fetcher, options=options,
            platform=self.node_platform() if any(
                c.name == "istio" for comps in self.components.values() for c in comps) else "",
        )

    def install_components(self, only: list[str] | None = None) -> None:
        def install(h: ClusterHandle) -> None:
            for c in self.components[h.key]:
                if only is not None and c.name not in only:
                    continue
                t0 = time.monotonic()
                with timing.span(c.name, cluster=h.key):
                    with timing.span("install", cluster=h.key):
                        c.install(h, ctx)
                    with timing.span("wait ready", cluster=h.key):
                        c.wait_ready(h, ctx)
                log.info("%s: %s ready in %.1fs", h.key, c.name, time.monotonic() - t0)

        with timing.span("component context"):
            ctx = self.component_context(only)
        self._parallel(install, self.clusters.values(), "installing components",
                       span="components")

    def rollouts_setup(self) -> dict[str, list[dict[str, Any]]]:
        """Per target with Argo Rollouts: the rendered `target_setup` objects that are its
        notification ConfigMap/Secret, which the component applies before the controller
        first starts (so `target_setup` does not have to restart it; docs/performance.md)."""
        if not self.topology.target_setup:
            return {}
        out: dict[str, list[dict[str, Any]]] = {}
        for h in self.targets():
            if not any(c.name == argo_rollouts.NAME for c in self.components[h.key]):
                continue
            objs = argo_rollouts.notification_objects(
                render_files(self.topology.target_setup, self.setup_variables(h)))
            if objs:
                out[h.key] = objs
        return out

    def setup_variables(self, h: ClusterHandle) -> dict[str, str]:
        hub = self.hub
        v = {
            "cluster": h.key,
            "cluster_name": h.name,
            "node": h.node_name,
            "hub_cluster": hub.key,
            "hub_node": hub.node_name,
        }
        for e in self.topology.expose:
            host = e.hostnames[0] if e.hostnames else hub.node_name
            v[f"expose.{e.name}.host"] = host
            v[f"expose.{e.name}.port"] = str(e.node_port)
            v[f"expose.{e.name}.url"] = f"http://{host}:{e.node_port}"
        v.update(self.emulator_variables())
        return v
