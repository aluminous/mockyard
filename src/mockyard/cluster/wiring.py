"""Cross-cluster wiring: CoreDNS, probe pods, kubeconfig Secrets, exposes, target_setup."""

from __future__ import annotations

from dataclasses import dataclass, field

from mockyard.cluster import dns, expose, probe, spinnaker_accounts, spinnaker_x509
from mockyard.cluster.egress_env import EgressMixin
from mockyard.cluster.env_base import VERIFY_TIMEOUT, EnvironmentBase, log
from mockyard.cluster.handle import ClusterHandle
from mockyard.cluster.hub import HubMixin
from mockyard.cluster.kubeconfig import (
    API_PORT,
    ClusterCredentials,
    build_kubeconfig,
    issue_credentials,
    kubeconfig_secret,
)
from mockyard.cluster.kubectl import namespace_manifest
from mockyard.cluster.setup import apply_setup, render_files
from mockyard.cluster.status import (
    RECREATE_HINT,
)
from mockyard.core import timing
from mockyard.core.errors import MockyardError
from mockyard.core.readiness import wait_until


@dataclass
class WiringReport:
    kubeconfig_secrets: list[str] = field(default_factory=list)
    spinnaker_accounts: list[str] = field(default_factory=list)
    exposes: list[expose.ExposeResult] = field(default_factory=list)
    dns_changed: list[str] = field(default_factory=list)
    target_setup: dict[str, int] = field(default_factory=dict)
    hub_setup: int = 0
    rollouts_restarted: list[str] = field(default_factory=list)
    checks: dict[str, list[probe.ProbeCheck]] = field(default_factory=dict)


class WiringMixin(EgressMixin, HubMixin, EnvironmentBase):
    # -- wiring ------------------------------------------------------------------------------
    def _wire(self) -> WiringReport:
        """Apply cross-cluster wiring and verify it from inside every cluster.

        Order: emulator config sync, CoreDNS (so no pod caches an early NXDOMAIN), probe pods,
        kubeconfig Secrets, hub_setup (the application under test), exposed Services, target
        aliases of emulator Services, target_setup, and a bounded verification loop.
        """
        report = WiringReport()
        with timing.span("config sync"):
            self.sync_emulator_config()
        report.dns_changed = self._apply_dns()
        self.apply_egress()
        self._parallel(lambda h: probe.deploy(h.kubectl), self.clusters.values(), "probe pods")
        with timing.span("kubeconfig secrets"):
            report.kubeconfig_secrets = self._wire_kubeconfigs()
        report.spinnaker_accounts = self.wire_spinnaker_accounts()
        report.hub_setup = self.apply_hub_setup()
        with timing.span("expose"):
            report.exposes = expose.reconcile(self.hub.kubectl, self.effective_exposes())
        self.apply_target_aliases()
        for e in report.exposes:
            if e.state != "ready":
                log.warning("expose %s/%s pending: %s", e.namespace, e.name, e.detail)
        if self.topology.target_setup:
            setups = self._parallel(
                lambda h: render_files(self.topology.target_setup, self.setup_variables(h)),
                self.targets(),
                "rendering target_setup",
            )
            restarted = self._parallel(
                lambda h: apply_setup(h.kubectl, setups[h.key]), self.targets(), "target_setup"
            )
            report.target_setup = {k: len(v) for k, v in setups.items()}
            report.rollouts_restarted = [k for k, v in restarted.items() if v]
        report.checks = self._verify()
        return report

    def _apply_dns(self) -> list[str]:
        """Patch CoreDNS everywhere; returns the clusters whose Corefile changed."""
        rules = self._rewrite_rules()
        aliases = self.aliases()
        changed: dict[str, bool] = self._parallel(
            lambda h: dns.apply_rewrites(
                h.kubectl, rules.get(h.key, []), aliases=aliases.get(h.key, []),
                transform=self.egress_corefile_transform(h),
                before_restart=lambda: self.before_coredns_restart(h),
            ),
            self.clusters.values(),
            "updating CoreDNS",
            span="coredns",
        )
        return [k for k, v in changed.items() if v]

    def _rewrite_rules(self) -> dict[str, list[dns.RewriteRule]]:
        hostnames = [h for e in self.topology.expose for h in e.hostnames]
        target = self.hub.node_name
        return {
            key: [dns.RewriteRule(h, target) for h in hostnames]
            for key in self.topology.dns_clusters()
        }

    def _credentials(self, keys: list[str]) -> dict[str, ClusterCredentials]:
        return self._parallel(
            lambda h: issue_credentials(h.kubectl, h.node_name),
            [self.clusters[k] for k in dict.fromkeys(keys)],
            "issuing service-account tokens",
            span="service-account tokens",
        )

    def wire_spinnaker_accounts(self) -> list[str]:
        """Secret `mockyard-system/<spinnaker.secret>`: the Spinnaker emulator's accounts
        kubeconfig (context = account name). Applied before the emulator Pod starts (`up`)
        and again on every `wire`; returns the account names."""
        spec = self.topology.spinnaker
        if spec is None or not self.emulators_enabled:
            return []
        with timing.span("spinnaker accounts"):
            kc = spinnaker_accounts.kubeconfig_spec(spec)
            creds = self._credentials(list(spec.accounts.values()))
            hub = self.hub.kubectl
            hub.apply([namespace_manifest(kc.namespace)])
            hub.apply(kubeconfig_secret(kc, build_kubeconfig(kc, creds)), server_side=True)
            certs = spinnaker_x509.client_cert_secrets(
                spec, self.topology.emulators.config if self.topology.emulators else None,
                self.layout.kubeconfig_dir / "spinnaker-x509")
            if certs:
                namespaces = sorted({c["metadata"]["namespace"] for c in certs})
                hub.apply([namespace_manifest(ns) for ns in namespaces])
                hub.apply(certs, server_side=True)
                log.info("spinnaker x509 client certificate Secrets: %s", ", ".join(
                    f"{c['metadata']['namespace']}/{c['metadata']['name']}" for c in certs))
        log.info(
            "spinnaker accounts Secret %s/%s (%s)",
            kc.namespace,
            kc.secret,
            ", ".join(f"{a} -> {c}" for a, c in spec.accounts.items()),
        )
        return list(spec.accounts)

    def _wire_kubeconfigs(self) -> list[str]:
        specs = self.topology.kubeconfigs
        if not specs:
            return []
        creds = self._credentials([k for s in specs for k in s.contexts.values()])
        hub = self.hub.kubectl
        hub.apply([namespace_manifest(ns) for ns in sorted({s.namespace for s in specs})])
        names = []
        for spec in specs:
            secret = kubeconfig_secret(spec, build_kubeconfig(spec, creds))
            # Server-side apply: no last-applied annotation carrying the token.
            hub.apply(secret, server_side=True)
            names.append(f"{spec.namespace}/{spec.secret}")
            log.info("kubeconfig Secret %s (contexts: %s)", names[-1], ", ".join(spec.contexts))
        return names

    def expected_checks(self, h: ClusterHandle) -> list[str]:
        """Probe checks for one cluster: the hub reaches every API server its kubeconfigs name;
        DNS clusters resolve the hub node and every exposed hostname."""
        specs: list[str] = []
        if h.is_hub:
            keys = [k for s in self.topology.kubeconfigs for k in s.contexts.values()]
            if self.topology.spinnaker is not None:
                keys += list(self.topology.spinnaker.accounts.values())
            keys += [k for k, c in self.clusters.items() if not c.is_hub]
            for k in dict.fromkeys(keys):
                specs.append(probe.tcp(self.clusters[k].node_name, API_PORT))
        if h.key in self.topology.dns_clusters():
            specs.append(probe.dns(self.hub.node_name))
            specs += [probe.dns(n) for e in self.topology.expose for n in e.hostnames]
        # Emulator names: resolve and connect on port 80 (hub: the Services; targets: the
        # local alias Services forwarding to the hub's NodePorts).
        specs += [probe.tcp(n, 80) for n in self.alias_hostnames(h)]
        return specs

    def wire_dns_names(self, h: ClusterHandle) -> list[str]:
        """The hostnames `wire` writes into this cluster's CoreDNS (aliases and rewrites)."""
        rewrites = self._rewrite_rules().get(h.key, [])
        return [*self.alias_hostnames(h), *(r.hostname for r in rewrites)]

    def _verify(self) -> dict[str, list[probe.ProbeCheck]]:
        def verify(h: ClusterHandle) -> list[probe.ProbeCheck]:
            specs = self.expected_checks(h)
            last: list[probe.ProbeCheck] = []
            attempts = 0

            def attempt() -> list[probe.ProbeCheck] | None:
                nonlocal last, attempts
                attempts += 1
                with timing.span("probe attempt", cluster=h.key, checks=len(specs)):
                    last = probe.run_checks(h.kubectl, specs)
                return last if all(c.ok for c in last) else None

            if not specs:
                return []
            try:
                return wait_until(attempt, timeout=VERIFY_TIMEOUT, interval=2.0, what="wiring")
            except MockyardError:
                failed = "; ".join(f"{c.spec}: {c.detail}" for c in last if not c.ok)
                raise MockyardError(
                    f"cross-cluster checks failed in {h.key} after {VERIFY_TIMEOUT:.0f}s: {failed}",
                    hint=RECREATE_HINT,
                ) from None

        return self._parallel(verify, self.clusters.values(), "verifying wiring",
                              span="verify")
