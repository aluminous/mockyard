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
    credential_files,
    files_secret,
    issue_credentials,
    kubeconfig_secret,
    missing_role,
)
from mockyard.cluster.kubectl import namespace_manifest
from mockyard.cluster.setup import apply_setup, render_files
from mockyard.cluster.status import (
    RECREATE_HINT,
)
from mockyard.cluster.topology import KubeconfigSpec
from mockyard.core import timing
from mockyard.core.errors import MockyardError
from mockyard.core.readiness import wait_until


@dataclass
class WiringReport:
    kubeconfig_secrets: list[str] = field(default_factory=list)
    credential_files: list[str] = field(default_factory=list)
    spinnaker_accounts: list[str] = field(default_factory=list)
    exposes: list[expose.ExposeResult] = field(default_factory=list)
    dns_changed: list[str] = field(default_factory=list)
    target_setup: dict[str, int] = field(default_factory=dict)
    hub_setup: int = 0
    ca_configmaps: dict[str, int] = field(default_factory=dict)
    """Cluster key -> namespaces given ConfigMap `mockyard-ca`."""
    rollouts_restarted: list[str] = field(default_factory=list)
    checks: dict[str, list[probe.ProbeCheck]] = field(default_factory=dict)
    config_rejected: list[str] = field(default_factory=list)
    """Emulator config the emulators refused (they keep the last good one), one line each."""


class WiringMixin(EgressMixin, HubMixin, EnvironmentBase):
    # -- wiring ------------------------------------------------------------------------------
    def _wire(self) -> WiringReport:
        """Apply cross-cluster wiring and verify it from inside every cluster.

        Order: emulator config sync, CoreDNS (so no pod caches an early NXDOMAIN), probe pods,
        kubeconfig Secrets, the emulators again if the environment CA changed, hub_setup (the
        application under test; ConfigMap `mockyard-ca` before its workloads are waited for),
        exposed Services, target aliases of emulator Services, target_setup, ConfigMap
        `mockyard-ca` in every namespace of every cluster, and a bounded verification loop.
        """
        report = WiringReport()
        with timing.span("config sync"):
            self.sync_emulator_config()
            report.config_rejected = self.reconcile_emulator_config()
            jenkins_changed = self.sync_jenkins_config() or self._jenkins_config_changed
        report.dns_changed = self._apply_dns()
        if jenkins_changed:  # edited CasC / seeds / secrets: applied without a restart
            with timing.span("jenkins reapply"):
                log.info("jenkins: re-applied %s", self.reapply_jenkins())
            self._jenkins_config_changed = False
        self.apply_egress()
        self._parallel(lambda h: probe.deploy(h.kubectl), self.clusters.values(), "probe pods")
        with timing.span("kubeconfig secrets"):
            report.kubeconfig_secrets = self._wire_kubeconfigs(report)
        report.spinnaker_accounts = self.wire_spinnaker_accounts()
        self.roll_on_ca_change()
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
        report.ca_configmaps = {k: len(v) for k, v in self.publish_ca().items()}
        self._check_roles()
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

    def _credentials(self, keys: list[str],
                     spec: KubeconfigSpec | None = None) -> dict[str, ClusterCredentials]:
        """Per cluster key: the token and CA of `spec`'s service account (none or no `spec`:
        Mockyard's cluster-admin one), created there first if needed."""
        sa, rbac = (spec.service_account, spec.rbac) if spec is not None else (None, None)
        return self._parallel(
            lambda h: issue_credentials(h.kubectl, h.node_name, sa=sa, rbac=rbac),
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

    def _wire_kubeconfigs(self, report: WiringReport | None = None) -> list[str]:
        """The `kubeconfigs` entries' Secrets in the hub: the kubeconfig and, with `files`,
        the token/CA/server files; returns the kubeconfig Secrets (`namespace/name`)."""
        specs = self.topology.kubeconfigs
        if not specs:
            return []
        admin = [k for s in specs if s.service_account is None for k in s.contexts.values()]
        creds: dict[object, dict[str, ClusterCredentials]] = {}
        if admin:
            creds[None] = self._credentials(admin)
        for spec in specs:
            if spec.service_account is not None:
                creds[spec.service_account] = {**creds.get(spec.service_account, {}),
                                               **self._credentials(list(spec.contexts.values()),
                                                                   spec)}
        hub = self.hub.kubectl
        hub.apply([namespace_manifest(ns) for ns in sorted({s.namespace for s in specs})])
        names = []
        for spec in specs:
            cred = creds[spec.service_account]
            secret = kubeconfig_secret(spec, build_kubeconfig(spec, cred))
            # Server-side apply: no last-applied annotation carrying the token.
            hub.apply(secret, server_side=True)
            names.append(f"{spec.namespace}/{spec.secret}")
            who = (f"service account {spec.service_account.namespace}/"
                   f"{spec.service_account.name}" if spec.service_account else "cluster-admin")
            log.info("kubeconfig Secret %s (contexts: %s; %s)", names[-1],
                     ", ".join(spec.contexts), who)
            if spec.files is not None:
                hub.apply(files_secret(spec, credential_files(spec, cred)), server_side=True)
                log.info("credential files Secret %s/%s", spec.namespace, spec.files)
                if report is not None:
                    report.credential_files.append(f"{spec.namespace}/{spec.files}")
        return names

    def rotate_credentials(self, ref: str | None = None, *,
                           revoke: bool = False) -> dict[str, object]:
        """A new token for a `kubeconfigs` entry's service account in each of its clusters:
        the old one stops working within ~10 s; the hub Secrets of every entry using that account
        and the host files written for them are rewritten. `revoke`: only delete the token
        (calls get 401 until the next rotation or `wire`); nothing is rewritten."""
        from mockyard.cluster.kubeconfig import revoke_token, rotate_credentials

        spec = self.kubeconfig_entry(ref)
        sa = spec.service_account
        if sa is None:
            raise MockyardError(
                f"kubeconfigs entry {spec.namespace}/{spec.secret} uses Mockyard's own "
                "cluster-admin account, which the emulators share: it is not rotated",
                hint="give the entry its own `service_account:` (docs/topology.md, "
                "\"Kubeconfigs for the hub\")")
        clusters = [self.clusters[k] for k in dict.fromkeys(spec.contexts.values())]
        if revoke:
            self._parallel(lambda h: revoke_token(h.kubectl, sa), clusters, "revoking tokens")
            return {"entry": f"{spec.namespace}/{spec.secret}", "revoked": [h.key for h in
                                                                          clusters]}
        self._parallel(lambda h: rotate_credentials(h.kubectl, h.node_name, sa, spec.rbac),
                       clusters, "rotating tokens", span="rotate tokens")
        secrets = self._wire_kubeconfigs()
        files = [str(p) for s in self.topology.kubeconfigs if s.service_account == sa
                 for p in self.refresh_host_credentials(s)]
        return {"entry": f"{spec.namespace}/{spec.secret}", "rotated": [h.key for h in clusters],
                "secrets": secrets, "host_files": files}

    def can_i(self, ref: str | None = None, *, context: str | None = None,
              namespace: str = "default") -> dict[str, str]:
        """Per context of a `kubeconfigs` entry: what its service account may do in
        `namespace` (`kubectl auth can-i --list --as=system:serviceaccount:...`)."""
        from mockyard.cluster.kubeconfig import can_i

        spec = self.kubeconfig_entry(ref)
        if context is not None and context not in spec.contexts:
            raise MockyardError(f"no context {context!r} in kubeconfigs entry "
                                f"{spec.namespace}/{spec.secret}",
                                hint=f"contexts: {', '.join(spec.contexts)}")
        ctxs = [context] if context else list(spec.contexts)
        return {c: can_i(self.clusters[spec.contexts[c]].kubectl, spec.service_account,
                         namespace) for c in ctxs}

    def _check_roles(self, timeout: float = 30.0) -> None:
        """After hub_setup and target_setup: every `rbac.role` an entry binds exists in each
        of its clusters (a binding to a missing role grants nothing: every call would be a
        403). Waits briefly, then fails naming the entry and where to define the role."""
        todo = [(i, s, k) for i, s in enumerate(self.topology.kubeconfigs)
                for k in dict.fromkeys(s.contexts.values())
                if s.rbac is not None and s.rbac.role is not None]
        if not todo:
            return
        last: list[str] = []

        def gone() -> bool | None:
            last[:] = [f"kubeconfigs[{i}].rbac.role: {m} not found in cluster {k}"
                       for i, s, k in todo
                       if (m := missing_role(self.clusters[k].kubectl, s.rbac))]
            return True if not last else None

        try:
            wait_until(gone, timeout=timeout, interval=2.0, what="roles")
        except MockyardError:
            where = ("target_setup (targets) or hub_setup (the hub); both are applied before "
                     "this check")
            raise MockyardError("; ".join(last), hint=f"define the role in {where}, fix its "
                                "name, or give inline `rules:` instead") from None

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
        # local alias Services forwarding to the hub's NodePorts), and on 443 complete a TLS
        # handshake verified with the environment CA.
        specs += [probe.tcp(n, 80) for n in self.alias_hostnames(h)]
        if self.probe_ca():  # none before the first `up`/`wire` that has the CA
            specs += [probe.tls(n, 443) for n in self.tls_hostnames(h)]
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
                    last = probe.run_checks(h.kubectl, specs, ca=self.probe_ca())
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
