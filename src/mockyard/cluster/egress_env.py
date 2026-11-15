"""`Environment` side of egress (cluster/egress.py): apply, collect, publish, report."""

from __future__ import annotations

import json
import time
from typing import Any

from mockyard.cluster import dns
from mockyard.cluster.egress import (
    READ_TABLES,
    RUNTIME_DOMAINS,
    Allowlist,
    Attempt,
    EgressPolicy,
    EgressReport,
    egress_corefile,
    now_iso,
    parse_coredns_log,
    parse_hashlimit,
    pod_ips,
    rules_script,
    search_domains,
)
from mockyard.cluster.emulators import NAMESPACE, control_post
from mockyard.cluster.env_base import EnvironmentBase, log
from mockyard.cluster.handle import ClusterHandle
from mockyard.cluster.hub import HubMixin
from mockyard.core.errors import CommandError, MockyardError

SOURCE = "mockyard"
EVENT_KIND = "cluster.egress"


class EgressMixin(HubMixin, EnvironmentBase):
    _search_domains: dict[str, list[str]] | None = None

    @property
    def egress_mode(self) -> str:
        return self.topology.egress.mode

    def egress_allow(self) -> Allowlist:
        return Allowlist.parse(self.topology.egress.allow)

    def _node_search_domains(self, h: ClusterHandle) -> list[str]:
        if self._search_domains is None:
            self._search_domains = {}
        if h.key not in self._search_domains:
            try:
                text = self.engine.exec(h.node_name, ["cat", "/etc/resolv.conf"]).stdout
            except CommandError:
                text = ""
            self._search_domains[h.key] = search_domains(text)
        return self._search_domains[h.key]

    def egress_policy(self, h: ClusterHandle, *, live: bool = True) -> EgressPolicy:
        """The cluster's policy (the node's search list is read once and memoized); `live`
        also reads the network's subnets (needed to apply the packet rules)."""
        exposed = [n for e in self.topology.expose for n in e.hostnames]
        internal = tuple(dict.fromkeys([*self.alias_hostnames(h), *exposed]))
        cidrs: list[str] = []
        if live:
            sub = self.subnets[h.key]
            cidrs = [str(sub.pod), str(sub.service), *self.engine.network_subnets(self.network)]
        return EgressPolicy(
            mode=self.egress_mode,
            allow=self.egress_allow(),
            internal_names=internal,
            node_names=tuple(c.node_name for c in self.clusters.values()),
            search_domains=tuple(self._node_search_domains(h)),
            runtime_domain=RUNTIME_DOMAINS.get(self.engine.provider, ""),
            internal_cidrs=tuple(cidrs),
        )

    def egress_corefile_transform(self, h: ClusterHandle) -> Any:
        policy = self.egress_policy(h)
        taken = [n for e in self.topology.expose for n in e.hostnames] \
            if h.key in self.topology.dns_clusters() else []
        return lambda text: egress_corefile(text, policy, taken_zones=taken)

    def apply_egress_rules(self, h: ClusterHandle) -> str:
        """Packet rules in the node (idempotent; unchanged rules keep their counters)."""
        policy = self.egress_policy(h)
        script = rules_script(policy.mode, policy.internal_cidrs, policy.allow)
        path = self.egress_path(h.key)
        if path.is_file():  # new rules reset the packet tables: read them first
            self.before_coredns_restart(h)
        try:
            res = self.engine.exec(h.node_name, ["sh", "-c", script], timeout=120)
        except CommandError as e:
            raise MockyardError(f"{h.key}: egress packet rules failed: "
                                f"{e.message.splitlines()[0]}") from None
        state = res.stdout.strip().splitlines()[-1] if res.stdout.strip() else "applied"
        if state == "applied":
            log.info("%s: egress %s (packet rules applied)", h.key, policy.mode)
            if path.is_file():
                report = EgressReport.load(path, h.key, policy.mode)
                report.flows = {}  # the tables start empty again
                report.save(path)
        return state

    def apply_egress(self) -> None:
        """Packet rules in every node (DNS is part of `_apply_dns`); `off` removes them."""
        self._parallel(self.apply_egress_rules, self.clusters.values(), "egress rules")

    def before_coredns_restart(self, h: ClusterHandle) -> None:
        """A CoreDNS restart discards the old pods' query logs: read them first."""
        if self.egress_mode != "off":
            try:
                self.collect_egress(h, publish=False)
            except MockyardError as e:
                log.warning("%s: egress logs not collected before the CoreDNS restart: %s",
                            h.key, e.message)

    # -- collection ----------------------------------------------------------------------------
    def egress_path(self, key: str) -> Any:
        return self.layout.root / "egress" / f"{key}.json"

    def collect_egress(self, h: ClusterHandle, *, publish: bool = True) -> EgressReport:
        """Read the CoreDNS query logs (since the last collection) and the packet tables
        into the cluster's report; project it into the state folder when it changed."""
        report = EgressReport.load(self.egress_path(h.key), h.key, self.egress_mode)
        report.mode = self.egress_mode
        if self.egress_mode == "off":
            return report
        before = json.dumps(report.to_dict(), sort_keys=True)
        policy = self.egress_policy(h, live=False)
        k = h.kubectl
        try:
            pods, host_ips = pod_ips(k.get_json("pods", "--all-namespaces", timeout=60))
        except CommandError as e:
            raise MockyardError(f"{h.key}: cannot list pods for the egress report: "
                                f"{e.message.splitlines()[0]}") from None
        node_ip = self.engine.node_ip(h.node_name, self.network)
        sub = self.subnets[h.key].pod
        node_ips = [*host_ips, *([node_ip] if node_ip else []), str(sub.network_address + 1)]
        dns_pods = k.get_json("pods", "-l", dns.COREDNS_SELECTOR,
                              namespace=dns.COREDNS_NAMESPACE).get("items", [])
        for p in dns_pods:
            name = p["metadata"]["name"]
            args = ["logs", name, "-n", dns.COREDNS_NAMESPACE, "--timestamps"]
            mark = report.watermarks.get(name)
            if mark:
                args.append(f"--since-time={mark.split('.')[0]}Z")
            res = k.run(*args, timeout=60, check=False)
            if res.ok:
                report.add_queries(name, parse_coredns_log(res.stdout), policy, pods, node_ips)
        try:
            tables = self.engine.exec(h.node_name, ["sh", "-c", READ_TABLES]).stdout
        except CommandError:
            tables = ""
        report.add_flows(parse_hashlimit(tables), policy, pods, node_ips, now_iso())
        live = {p["metadata"]["name"] for p in dns_pods}
        report.watermarks = {k_: v for k_, v in report.watermarks.items() if k_ in live}
        report.save(self.egress_path(h.key))
        if publish and json.dumps(report.to_dict(), sort_keys=True) != before:
            self.publish_egress(h.key, report)
        return report

    def publish_egress(self, key: str, report: EgressReport) -> None:
        """`clusters/<key>/egress` through the control journal (when the emulators run)."""
        if not self.emulators_enabled or not self.hub.kubeconfig.is_file():
            return
        attempts = report.to_dict()["attempts"]
        body = {"events": [{
            "source": SOURCE, "kind": EVENT_KIND,
            "data": {"cluster": key, "attempts": len(attempts)},
            "entity": f"clusters/{key}/egress",
            "state": {"cluster": key, "mode": report.mode, "attempts": attempts},
        }]}
        res = control_post(self.hub.kubectl, "/__admin/events", json.dumps(body))
        if "seqs" not in res:
            log.warning("egress report of %s not projected: %s", key, res.get("error", res))

    def egress_attempts(self, key: str) -> list[Attempt]:
        return self.collect_egress(self.cluster(key)).sorted_attempts()

    def collect_all_egress(self) -> dict[str, EgressReport]:
        t0 = time.monotonic()
        out = self._parallel(self.collect_egress, self.clusters.values(), "egress report")
        log.debug("egress collected in %.1fs", time.monotonic() - t0)
        return out


__all__ = ["NAMESPACE", "EgressMixin"]
