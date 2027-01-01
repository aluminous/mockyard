"""Hub-side extras of `Environment`: the emulator Pod, its names, config sync and hub_setup."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from mockyard.cluster import dns, env_ca, ghes_sources, spinnaker_accounts
from mockyard.cluster.components import jenkins as jenkins_component
from mockyard.cluster.emulators import (
    GENERATION_FILE,
    NAMESPACE,
    TLS_NODE_PORT_OFFSET,
    EmulatorPlan,
    control_health,
    control_post,
    emulator_variables,
    mock_hostnames,
    plan,
    rejected_config,
    service_fqdn,
    sync_config,
    target_alias,
    unsynced,
)
from mockyard.cluster.env_base import EnvironmentBase, log
from mockyard.cluster.handle import ClusterHandle
from mockyard.cluster.setup import apply_setup, render_hub_setup, wait_workloads
from mockyard.cluster.status import Check
from mockyard.cluster.topology import ExposeSpec, JenkinsSpec
from mockyard.core import timing
from mockyard.core.ca import CA
from mockyard.core.errors import MockyardError
from mockyard.core.naming import CA_NAME
from mockyard.jenkins.manifests import JenkinsPlan
from mockyard.jenkins.manifests import manifests as jenkins_manifests

CONTROL_PORT = 7300


class HubMixin(EnvironmentBase):
    _emulator_built: Any = None
    _emulator_plan: EmulatorPlan | None = None
    _emulator_ca: CA | None = None
    _jenkins_built: Any = None
    _jenkins_config_changed: bool = False

    @property
    def emulators_enabled(self) -> bool:
        e = self.topology.emulators
        return bool(e and e.enabled)

    # -- image and plan ----------------------------------------------------------------------
    def emulator_build(self) -> Any:
        """The emulator image for the node platform (built from the fetch cache; memoized)."""
        if self._emulator_built is None:
            self._emulator_built = self._recipe_build("emulators")
        return self._emulator_built

    def _recipe_build(self, recipe: str) -> Any:
        """Build a derived image from cached inputs through the environment's fetcher (so
        offline mode holds) and check it against the digest the lock recorded."""
        from mockyard.fetch.lock import packaged_lock
        from mockyard.fetch.recipes import BuildContext, build

        lock = self.lock if self.lock is not None else packaged_lock()
        if recipe == "jenkins":  # the effective plugin set (default + project additions)
            lock = jenkins_component.effective_lock(self)
        platform = self.node_platform()
        ctx = BuildContext(client=self.client, lock=lock)
        with timing.span("derived image", recipe=recipe, platform=platform) as s:
            built = build(ctx, recipe, platform)
            s.detail.update(image=built.name, bytes=built.size)
        log.info("%s image %s (%.1fs)", recipe, built.name, built.seconds)
        recorded = self.lock.derived_for(recipe, platform) if self.lock is not None else None
        if recorded is not None:
            if recorded.name == built.name and recorded.manifest_digest != built.manifest_digest:
                raise MockyardError(
                    f"{recipe} image {built.name} ({platform}) has digest "
                    f"{built.manifest_digest}, but the lock recorded "
                    f"{recorded.manifest_digest} for the same inputs",
                    hint="the build is not reproducible here (another zlib/Python build?); "
                    "re-run `mockyard lock update` on this machine",
                )
            if recorded.name != built.name:
                log.warning("%s: the lock recorded %s, building %s (its inputs changed since "
                            "`mockyard lock update`)", recipe, recorded.name, built.name)
            else:
                log.info("%s image digest %s matches the lock", recipe, built.manifest_digest)
        return built

    # -- the published Istio 1.10 pilot (arm64 nodes) -------------------------------------------
    def published_pilot_clusters(self) -> dict[str, str]:
        """Cluster key -> the published pilot image it runs (Istio 1.10 on a platform its
        official images do not support); empty when no cluster does."""
        out: dict[str, str] = {}
        for h in self.clusters.values():
            if h.profile.istio is None or h.profile.istio.native_pilot is None:
                continue
            for c in self.components[h.key]:
                plan_fn = getattr(c, "plan", None)
                if plan_fn is not None:
                    p = plan_fn(h.profile, self.node_platform())
                    if p.pilot == "published" and p.pilot_image:
                        out[h.key] = p.pilot_image
        return out

    # -- Jenkins (docs/jenkins.md) -------------------------------------------------------------
    @property
    def jenkins_enabled(self) -> bool:
        return "jenkins" in self.hub.components

    def jenkins_build(self) -> Any:
        """The Jenkins image (stock LTS + pinned plugins) for the node platform (memoized)."""
        if self._jenkins_built is None:
            self._jenkins_built = self._recipe_build("jenkins")
        return self._jenkins_built

    def jenkins_plan(self, *, image: bool = True) -> JenkinsPlan:
        """What the Jenkins manifests depend on; `image=False` skips the recipe build (for
        health checks and URLs)."""
        spec = self.topology.jenkins or JenkinsSpec()
        own = {"jenkins", *spec.hostnames}
        # Not the isolation names the emulator only refuses (ghes/isolation.py): they are in
        # the same Corefile change as the hostname, and each name costs the init container
        # three seconds.
        from mockyard_emulators.ghes.isolation import REFUSED

        ghes = self.emulator_plan().component("ghes") if self.emulators_enabled else None
        main = ghes.hostnames[1] if ghes is not None and len(ghes.hostnames) > 1 else ""
        own |= {f"{label}.{main}" for label in REFUSED}
        needed = [r.hostname for r in self._emulator_aliases() if r.hostname not in own]
        effective = jenkins_component.effective_lock(self, strict=image)
        base = JenkinsPlan(
            image=self.jenkins_build().name if image else "",
            hostnames=("jenkins", *spec.hostnames),
            wait_for=tuple(dict.fromkeys(needed)),
            executors=spec.executors,
            heap=spec.heap,
            memory_limit=spec.memory_limit,
            plugins=tuple(sorted(f.name for f in effective.files_for("jenkins-plugin"))),
            added=tuple(effective.jenkins.added) if effective.jenkins else (),
            labels=tuple(spec.labels),
        )
        return jenkins_component.complete_plan(self, base, spec)

    def jenkins_manifests_hash(self) -> str:
        """Hash of the Jenkins manifests the topology renders now ("": no Jenkins). It covers
        what is not a file of the Jenkins folder: `jenkins.security`, `executors`, `labels`,
        `env`, `hostnames`, `agents`, and whether there is CasC or a secrets folder."""
        if not self.jenkins_enabled or "jenkins" not in self.hub.components:
            return ""
        text = json.dumps(jenkins_manifests(self.jenkins_plan()), sort_keys=True)
        return hashlib.sha256(text.encode()).hexdigest()[:16]

    def jenkins_variables(self) -> dict[str, str]:
        """`${jenkins.url}`, `${jenkins.users.<name>.password|token}` (hub_setup and the
        Jenkins container's environment)."""
        if not self.jenkins_enabled:
            return {}
        return jenkins_component.variables(self)

    def sync_jenkins_config(self) -> bool:
        """Mirror the project's Jenkins folder (and secrets) into `share/jenkins`."""
        if not self.jenkins_enabled:
            return False
        return jenkins_component.sync_project_config(self)

    def reapply_jenkins(self) -> dict[str, Any] | None:
        """Re-apply Configuration as Code, Mockyard's settings and the Job DSL seeds in the
        running Jenkins (after `wire` / `config push` changed the project's Jenkins folder)."""
        if not self.jenkins_enabled or not self.hub.kubeconfig.is_file():
            return None
        return jenkins_component.reapply(self.hub.kubectl, self.jenkins_plan(image=False))

    def jenkins_checks(self) -> list[Check]:
        if not self.jenkins_enabled:
            return []
        return jenkins_component.checks(self.hub.kubectl, self.jenkins_plan(image=False))

    def emulator_plan(self) -> EmulatorPlan:
        if self._emulator_plan is None:
            options: dict[str, Any] = {}
            if self.topology.spinnaker is not None:
                options[spinnaker_accounts.SECRET_OPTION] = self.topology.spinnaker.secret
            self._emulator_plan = plan(
                self.emulator_build().name,
                self.layout.share_config,
                self.topology.mounts.mocks,
                options,
            )
            for name, why in self._emulator_plan.skipped.items():
                log.info("emulators: %s not deployed (%s)", name, why)
        return self._emulator_plan

    def emulator_ca(self, *, create: bool = True) -> CA | None:
        """The environment CA (docs/tls.md): the topology's `tls.ca`, else the one in
        `share/ca`, created when missing (`create=False`: None then). Memoized."""
        if self._emulator_ca is None:
            self._emulator_ca = env_ca.environment_ca(self.layout.share, self.topology.tls.ca,
                                                      create=create)
        return self._emulator_ca

    def probe_ca(self) -> str:
        """The CA the probe's `tls:` checks verify with ("" when there is none yet)."""
        ca = self.emulator_ca(create=False) if self.emulators_enabled else None
        return ca.pem() if ca is not None else ""

    def ca_check(self) -> Check:
        """`status`: which CA, its fingerprint, the ConfigMap, and whether the emulators serve
        it."""
        try:
            ca = self.emulator_ca(create=False)
        except MockyardError as e:
            return Check("tls ca", "fail", e.message.splitlines()[0])
        if ca is None:
            return Check("tls ca", "warn", "no environment CA yet: run `mockyard wire`")
        origin = (f"provided ({self.topology.tls.ca.cert})" if self.topology.tls.ca
                  else f"generated ({env_ca.ca_file(self.layout.share)})")
        detail = (f"{origin}, SHA-256 {ca.fingerprint}; ConfigMap {CA_NAME} (ca.pem, "
                  "ca-bundle.pem) in every namespace")
        corp, found = env_ca.corp_cas(self.workspace)
        if found:
            detail += f"; ca-bundle.pem includes {len(found)} CA(s) from {corp}"
        deployed = env_ca.deployed_fingerprint(self.hub.kubectl)
        if deployed != ca.fingerprint:
            return Check("tls ca", "warn", f"{detail}; the emulators serve "
                         f"{deployed or 'no CA'}: run `mockyard wire`")
        return Check("tls ca", "ok", detail)

    def roll_on_ca_change(self) -> bool:
        """Re-apply the emulators (and Jenkins, which trusts the CA) when the hub's Secret carries
        another CA than the environment's (`tls.ca` changed or `share/ca` was
        deleted): that rolls their Pods."""
        if not self.emulators_enabled or "emulators" not in self.hub.components:
            return False
        ca = self.emulator_ca()
        assert ca is not None
        if env_ca.deployed_fingerprint(self.hub.kubectl) in (None, ca.fingerprint):
            return False
        log.info("environment CA changed (%s); rolling the emulators%s", ca.fingerprint,
                 " and Jenkins" if self.jenkins_enabled else "")
        self.install_components(only=["emulators", *(["jenkins"] * self.jenkins_enabled)])
        return True

    def publish_ca(self, clusters: list[ClusterHandle] | None = None) -> dict[str, list[str]]:
        """ConfigMap `mockyard-ca` in every namespace of `clusters` (default: all). Returns
        cluster key -> namespaces."""
        if not self.emulators_enabled:
            return {}
        ca = self.emulator_ca()
        assert ca is not None
        with timing.span("ca configmaps"):
            return self._parallel(lambda h: env_ca.publish(h.kubectl, ca, self.workspace),
                                  clusters or list(self.clusters.values()), "CA ConfigMaps")

    GENERATED = (spinnaker_accounts.ACCOUNTS_FILE, ghes_sources.BUNDLES_DIR)
    """What `generated_config` writes (files, and folders ending in "/"): never in the consumer's
    folder, so `unpushed_config` does not miss them there."""

    def generated_config(self, *, fetch_sources: bool = True) -> dict[str, str | Path]:
        """Files Mockyard adds to the emulator config: Spinnaker's accounts, and the bundle of
        every GHES `source:` repository (from the cache, fetched when missing)."""
        generated: dict[str, str | Path] = dict(
            spinnaker_accounts.generated_files(self.topology.spinnaker))
        if self.emulators_enabled:
            with timing.span("ghes sources"):
                generated.update(ghes_sources.generated_files(self, fetch=fetch_sources))
        assert all(f.startswith(self.GENERATED) for f in generated), "add it to GENERATED"
        return generated

    def sync_emulator_config(self, *, fetch_sources: bool = True) -> bool:
        """Mirror `emulators.config` into `share/config` (the pod polls it). `fetch_sources`
        False (topology check): never fetch a git source, use only what the cache holds."""
        e = self.topology.emulators
        if not self.emulators_enabled or e is None:
            return False
        generated = self.generated_config(fetch_sources=fetch_sources)
        if e.config is None and not generated:
            return False
        with timing.span("sync emulator config") as s:
            changed = sync_config(e.config, self.layout.share_config, generated)
            s.detail["changed"] = changed
        if changed:
            self._emulator_plan = None  # hostnames may have changed
            log.info("config synced from %s", e.config or "the topology")
        return changed

    def unpushed_config(self) -> list[str]:
        """Files of the emulator and Jenkins config folders that changed since `up`, `wire` or
        `config push` last mirrored them, so what runs does not have them (`unsynced`)."""
        e = self.topology.emulators
        out: list[str] = []
        if self.emulators_enabled and e is not None and e.config is not None:
            out += [f for f in unsynced(e.config, self.layout.share_config)
                    if not f.startswith(self.GENERATED)]
        if self.jenkins_enabled:
            out += [f"jenkins: {f}" for f in jenkins_component.unpushed_config(self)]
        return out

    def reconcile_emulator_config(self) -> list[str]:
        """`wire` / `up`: ask control to reconcile the mirrored config now (not left to the
        pod's poll) and return what the emulators rejected (`rejected_config`); they keep
        their last good config. Empty without emulators or a mirrored config."""
        if not self.emulators_enabled or not self.layout.share_config.is_dir() \
                or not self.hub.kubeconfig.is_file():
            return []
        with timing.span("reconcile"):
            answer = control_post(self.hub.kubectl, "/__admin/reconcile")
        if answer.get("error") or answer.get("failed"):
            log.warning("could not confirm that the emulators applied the config: %s",
                        answer.get("error") or answer.get("failed"))
        rejected = rejected_config(answer)
        for line in rejected:
            log.warning("emulator config rejected, the last good one stays: %s", line)
        return rejected

    def push_config(self, *, reconcile: bool = True) -> dict[str, Any]:
        """`mockyard config push`: sync now and, if the pod runs, reconcile at once (instead
        of waiting for its poll)."""
        e = self.topology.emulators
        j = self.topology.jenkins if self.jenkins_enabled else None
        jenkins_config = j is not None and (j.config is not None or j.secrets is not None)
        emulators = self.emulators_enabled and e is not None and (
            e.config is not None or self.topology.spinnaker is not None)
        if not emulators and not jenkins_config:
            raise MockyardError(
                "nothing to push: the topology sets no emulators.config folder (nor a "
                "jenkins.config)",
                hint="add `emulators: {config: <folder>}` to the topology",
            )
        result: dict[str, Any] = {"changed": False}
        if emulators:
            assert e is not None
            result.update(changed=self.sync_emulator_config(), source=str(e.config),
                          dest=str(self.layout.share_config))
            if reconcile and self.hub.kubeconfig.is_file():
                with timing.span("reconcile"):
                    result["reconcile"] = control_post(self.hub.kubectl, "/__admin/reconcile")
                result["rejected"] = rejected_config(result["reconcile"])
        if jenkins_config:
            changed = self.sync_jenkins_config()
            result["jenkins"] = {"changed": changed}
            result["changed"] = result["changed"] or changed
            if changed and reconcile:
                with timing.span("jenkins reapply"):
                    result["jenkins"]["reapplied"] = self.reapply_jenkins()
        return result

    def export_config(self, dest: Path) -> dict[str, Any]:
        """`mockyard config export`: write what `share/config` would hold (the config folder
        plus the GHES `source:` bundles) into `dest`, for `mockyard serve` and the local test
        backend. Spinnaker's generated accounts are left out (they name the hub's clusters)."""
        e = self.topology.emulators
        if not self.emulators_enabled or e is None or e.config is None:
            raise MockyardError(
                "nothing to export: the topology sets no emulators.config folder",
                hint="add `emulators: {config: <folder>}` to the topology",
            )
        dest = dest.resolve()
        if dest.exists() and (not dest.is_dir() or (
                any(dest.iterdir()) and not (dest / GENERATION_FILE).is_file())):
            raise MockyardError(
                f"{dest} exists and was not written by `mockyard config export`",
                hint="name a new or empty folder (export mirrors the config into it and "
                "deletes files the config does not have)",
            )
        generated: dict[str, str | Path] = {}
        with timing.span("ghes sources"):
            generated.update(ghes_sources.generated_files(self))
        changed = sync_config(e.config, dest, generated)
        return {"changed": changed, "source": str(e.config), "dest": str(dest),
                "generated": sorted(generated)}

    # -- names -------------------------------------------------------------------------------
    def exposed_to_targets(self) -> dict[str, tuple[int, list[str]]]:
        """Component -> (hub NodePort, hostnames targets resolve to it)."""
        e = self.topology.emulators
        if not self.emulators_enabled or e is None or not e.expose_to_targets:
            return {}
        p = self.emulator_plan()
        mocks = mock_hostnames(self.topology.mounts.mocks)
        out: dict[str, tuple[int, list[str]]] = {}
        for entry in e.expose_to_targets:
            comp = p.component(entry)
            if comp is not None and entry != "mocks":
                out[entry] = (e.node_port_base + comp.port - CONTROL_PORT, list(comp.hostnames))
                continue
            mc = p.component("mocks")
            if mc is None:
                raise MockyardError(f"emulators.expose_to_targets: {entry!r}: mocks not deployed")
            if entry == "mocks":
                hosts = list(mc.hostnames)
            elif entry in mocks:
                hosts = mocks[entry]
            else:
                known = ", ".join([*p.names, *mocks]) or "none"
                raise MockyardError(
                    f"emulators.expose_to_targets: unknown component or mock {entry!r} "
                    f"(known: {known})"
                )
            port = e.node_port_base + mc.port - CONTROL_PORT
            prev = out.get("mocks", (port, []))[1]
            out["mocks"] = (port, list(dict.fromkeys(prev + hosts)))
        return out

    def effective_exposes(self) -> list[ExposeSpec]:
        """`expose:` plus a NodePort alias for every emulator Service reachable from targets."""
        extra = [
            ExposeSpec(name=f"{name}{suffix}", namespace=NAMESPACE, service=name, port=svc,
                       node_port=port + offset)
            for name, (port, _) in self.exposed_to_targets().items()
            for suffix, svc, offset in (("", 80, 0), ("-https", 443, TLS_NODE_PORT_OFFSET))
        ]
        return [*self.topology.expose, *extra]

    def _emulator_aliases(self) -> list[dns.AliasRule]:
        if not self.emulators_enabled:
            return []
        return [
            dns.AliasRule(h, service_fqdn(c.name))
            for c in self.emulator_plan().components
            for h in c.hostnames
        ]

    def aliases(self) -> dict[str, list[dns.AliasRule]]:
        """CoreDNS aliases per cluster: hub hostnames -> emulator Services (and Jenkins);
        target hostnames -> the local alias Services that forward to the hub."""
        hub_rules = self._emulator_aliases()
        if self.jenkins_enabled:
            hub_rules += jenkins_component.aliases(self.jenkins_plan(image=False))
        if not hub_rules:
            return {}
        out: dict[str, list[dns.AliasRule]] = {self.hub.key: hub_rules}
        if not self.emulators_enabled:
            return out
        exposed = self.exposed_to_targets()
        for h in self.clusters.values():
            if h.is_hub:
                continue
            out[h.key] = [
                dns.AliasRule(host, service_fqdn(name))
                for name, (_, hosts) in exposed.items()
                for host in hosts
            ]
        return out

    def alias_hostnames(self, h: ClusterHandle) -> list[str]:
        return [r.hostname for r in self.aliases().get(h.key, [])]

    def tls_hostnames(self, h: ClusterHandle) -> list[str]:
        """The emulator names that answer HTTPS on 443 in this cluster (Jenkins does not)."""
        if not self.emulators_enabled:
            return []
        if h.is_hub:
            return list(dict.fromkeys(r.hostname for r in self._emulator_aliases()))
        return self.alias_hostnames(h)

    def emulator_variables(self) -> dict[str, str]:
        if not self.emulators_enabled:
            return self.jenkins_variables()
        return {**emulator_variables(self.emulator_plan(),
                                     mock_hostnames(self.topology.mounts.mocks)),
                **self.jenkins_variables()}

    # -- applying ----------------------------------------------------------------------------
    def apply_target_aliases(self) -> None:
        exposed = self.exposed_to_targets()
        if not exposed:
            return
        with timing.span("hub node ip"):
            hub_ip = self.engine.node_ip(self.hub.node_name, self.network)
        if not hub_ip:
            raise MockyardError(f"cannot find the IP of {self.hub.node_name} on {self.network}")
        plan_ = self.emulator_plan()
        objs = []
        for name, (port, _) in exposed.items():
            comp = plan_.component(name)
            objs += target_alias(name, hub_ip, port, comp.ports if comp else (),
                                 comp.tls_ports if comp else ())
        self._parallel(
            lambda h: h.kubectl.apply(objs, server_side=True),
            [h for h in self.clusters.values() if not h.is_hub],
            "target aliases",
        )

    def apply_hub_setup(self) -> int:
        """Render and apply `hub_setup` in the hub, then wait for its workloads."""
        if not self.topology.hub_setup:
            return 0
        with timing.span("hub_setup") as s:
            objs = render_hub_setup(self.topology.hub_setup, self.setup_variables(self.hub))
            s.detail["objects"] = len(objs)
            with timing.span("apply"):
                apply_setup(self.hub.kubectl, objs)
            # Before waiting: a workload that mounts ConfigMap `mockyard-ca` in a namespace
            # hub_setup just created starts once it is there.
            self.publish_ca([self.hub])
            wait_workloads(self.hub.kubectl, objs)
        return len(objs)

    def emulator_checks(self) -> list[Check]:
        if not self.emulators_enabled:
            return []
        health = control_health(self.hub.kubectl)
        checks = [
            self.ca_check(),
            Check(
                "emulators",
                "ok" if health.get("ok") else "fail",
                "healthy"
                if health.get("ok")
                else f"missing: {health.get('missing') or []} {health.get('error', '')}",
            )
        ]
        for name, comp in sorted((health.get("components") or {}).items()):
            ok = bool(comp.get("ok"))
            detail = "healthy" if ok else str(comp)[:200]
            own = comp.get(name)
            never = (own.get("events_never_sent") if isinstance(own, dict) else None) or {}
            if ok and never:  # GHES: App events accepted from the config, never delivered
                detail += "; declared, never sent: " + "; ".join(
                    f"app {slug}: {', '.join(events)}" for slug, events in sorted(never.items()))
            checks.append(Check(f"emulator {name}", "ok" if ok else "fail", detail))
        spin = self.topology.spinnaker
        if spin is not None and self.emulator_plan().component("spinnaker") is not None:
            servers = {k: f"https://{self.clusters[k].node_name}:6443" for k in self.clusters}
            checks += spinnaker_accounts.account_checks(self.hub.kubectl, spin, servers)
        return checks
