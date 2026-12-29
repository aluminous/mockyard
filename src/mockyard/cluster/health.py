"""`Environment.status()`: per-cluster health, in-cluster probes, wiring checks."""

from __future__ import annotations

from mockyard.cluster import disk, dns, expose, probe
from mockyard.cluster.devbridge_env import DevMixin
from mockyard.cluster.egress_env import EgressMixin
from mockyard.cluster.emulators import mock_hostnames
from mockyard.cluster.engine import NodeContainer
from mockyard.cluster.env_base import DOWN_HINT, EnvironmentBase
from mockyard.cluster.handle import ClusterHandle
from mockyard.cluster.hub import HubMixin
from mockyard.cluster.mirror_env import MirrorMixin
from mockyard.cluster.registry import (
    EnvRecord,
)
from mockyard.cluster.status import (
    DISK_HINT,
    Check,
    ClusterStatus,
    EnvironmentStatus,
    disk_failed,
    mark_not_wired,
    status_hint,
)
from mockyard.core.errors import CommandError, MockyardError


class StatusMixin(DevMixin, EgressMixin, MirrorMixin, HubMixin, EnvironmentBase):
    # -- status ------------------------------------------------------------------------------
    def status(self, *, probes: bool = True) -> EnvironmentStatus:
        record = self.record()
        nodes = self._nodes()
        exists = record is not None or any(h.node_name in nodes for h in self.clusters.values())
        st = EnvironmentStatus(
            name=self.name,
            exists=exists,
            network=self.network,
            network_exists=self.engine.network_exists(self.network) if exists else False,
            complete=record is None or record.complete,
        )
        if not exists:
            st.hint = "run `mockyard up`"
            return st
        if probes:
            st.host = disk.host_checks([("the environment folder", self.layout.root),
                                        ("the fetch cache", self.cache_dir)])
        self._prepare_status()
        st.clusters = list(
            self._parallel(
                lambda h: self._cluster_status(h, nodes, record, probes),
                self.clusters.values(),
                "status",
            ).values()
        )
        hub = next(c for c in st.clusters if c.key == self.hub.key)
        if probes and hub.api_ready:
            st.wiring = self._wiring_checks()
        self._status_records = None
        if disk_failed(st):  # first: a full disk is the likely cause of whatever else fails
            st.hint = DISK_HINT
        elif any(c.container == "missing" for c in st.clusters) or record is None:
            st.hint = DOWN_HINT
        elif not st.complete:
            st.hint = "run `mockyard up` again: it finishes the steps the last one did not reach"
        elif not st.healthy:
            st.hint = status_hint(st)
        return st

    def _cluster_status(
        self,
        h: ClusterHandle,
        nodes: dict[str, NodeContainer],
        record: EnvRecord | None,
        probes: bool,
    ) -> ClusterStatus:
        node = nodes.get(h.node_name)
        state = "missing" if node is None else (
            "running" if node.running else "paused" if node.paused else "stopped")
        cs = ClusterStatus(h.key, h.name, h.node_name, list(h.roles), state)  # type: ignore[arg-type]
        if node is None or not node.running:
            return cs
        cs.node_ip = self.engine.node_ip(h.node_name, self.network)
        rec = record.clusters.get(h.key) if record else None
        if rec and rec.node_ip and cs.node_ip != rec.node_ip:
            cs.checks.append(
                Check("node-ip", "fail", f"changed from {rec.node_ip} to {cs.node_ip} since up")
            )
        jenkins = h.key == self.hub.key and self.jenkins_enabled
        if not h.kubeconfig.is_file():
            cs.checks.append(Check("kubeconfig", "fail", f"{h.kubeconfig} is missing"))
            if probes:
                cs.checks.append(disk.node_check(self.engine, h.node_name, jenkins=jenkins))
            return cs
        pressure = False
        try:
            ready = h.kubectl.run("get", "--raw", "/readyz", timeout=15, check=False)
            cs.api_ready = ready.ok and ready.stdout.strip() == "ok"
            if cs.api_ready:
                items = h.kubectl.get_json("nodes", timeout=15).get("items", [])
                cs.node_ready = bool(items) and all(_node_ready(n) for n in items)
                pressure = any(_condition(n, "DiskPressure") for n in items)
        except CommandError as e:
            cs.checks.append(Check("api", "fail", e.message.splitlines()[0]))
        if probes:  # also without an API server: a full disk is a reason it does not answer
            cs.checks.append(disk.node_check(self.engine, h.node_name, jenkins=jenkins,
                                             pressure=pressure))
        if probes and cs.api_ready:
            probes_ = [Check(c.spec, "ok" if c.ok else "fail", c.detail)
                       for c in probe.run_checks(h.kubectl, self.expected_checks(h),
                                                     ca=self.probe_ca())]
            cs.checks += self._mark_not_wired(h, probes_)
            cs.checks.append(self.registry_check(h, record))
            cs.checks.append(self.images_check(h))
            cs.checks.append(self._egress_check(h, cs))
            try:
                cs.checks += self.dev_checks(h)
            except (MockyardError, CommandError) as e:
                cs.checks.append(Check("dev", "warn", e.message.splitlines()[0]))
        istio = self._istio_check(h)
        if istio is not None:
            cs.checks.append(istio)
        return cs

    def _mark_not_wired(self, h: ClusterHandle, checks: list[Check]) -> list[Check]:
        """Tell "not wired yet" from "wired but broken" for failing name checks, by whether the
        live Corefile holds the name (`wire` writes it there; nothing else does)."""
        if all(c.ok for c in checks):
            return checks
        try:
            cm = h.kubectl.get_json("configmap", "coredns", namespace=dns.COREDNS_NAMESPACE,
                                    timeout=15)
            corefile = (cm.get("data") or {}).get("Corefile")
        except (MockyardError, CommandError, ValueError):
            corefile = None
        present = None if corefile is None else [
            *(a.hostname for a in dns.managed_aliases(corefile)),
            *(r.hostname for r in dns.managed_rules(corefile))]
        return mark_not_wired(checks, self.wire_dns_names(h), present,
                              mock_hostnames(self.topology.mounts.mocks))

    def _istio_check(self, h: ClusterHandle) -> Check | None:
        """A loud note where Istio runs substituted parts (1.10 on arm64: docs/legacy.md)."""
        comp = next((c for c in self.components.get(h.key, []) if c.name == "istio"), None)
        plan_fn = getattr(comp, "plan", None)
        if plan_fn is None:
            return None
        try:
            p = plan_fn(h.profile, self.node_platform())
        except MockyardError as e:
            return Check("istio", "fail", e.message.splitlines()[0])
        if p.note:
            return Check("istio", "warn", f"{p.describe()}: {p.note}")
        return None

    def _egress_check(self, h: ClusterHandle, cs: ClusterStatus) -> Check:
        mode = self.egress_mode
        if mode == "off":
            return Check("egress", "ok", "off (not observed)")
        try:
            attempts = self.collect_egress(h).sorted_attempts()
        except (MockyardError, CommandError) as e:
            return Check("egress", "warn", f"report unavailable: {e.message.splitlines()[0]}")
        cs.egress = [a.to_dict() for a in attempts]
        if not attempts:
            return Check("egress", "ok", f"{mode}: no attempts to outside the environment")
        shown = "; ".join(str(a) for a in attempts[:4])
        more = f"; and {len(attempts) - 4} more" if len(attempts) > 4 else ""
        return Check("egress", "warn", f"{mode}: {len(attempts)} attempt(s): {shown}{more} "
                     f"({self.egress_path(h.key)})")

    def _wiring_checks(self) -> list[Check]:
        hub = self.hub.kubectl
        checks: list[Check] = []
        for spec in self.topology.kubeconfigs:
            ident = f"{spec.namespace}/{spec.secret}"
            obj = hub.get_optional("secret", spec.secret, namespace=spec.namespace)
            ok = obj is not None and spec.key in (obj.get("data") or {})
            checks.append(
                Check(
                    f"kubeconfig-secret {ident}",
                    "ok" if ok else "fail",
                    "present" if ok else "missing; run `mockyard wire`",
                )
            )
            if spec.files is not None:
                obj = hub.get_optional("secret", spec.files, namespace=spec.namespace)
                want = {f"{c}.{x}" for c in spec.contexts for x in ("token", "ca.crt", "server")}
                ok = obj is not None and want <= set(obj.get("data") or {})
                checks.append(Check(f"credential-files {spec.namespace}/{spec.files}",
                                    "ok" if ok else "fail",
                                    "present" if ok else "missing; run `mockyard wire`"))
        checks += self.emulator_checks()
        checks += self.jenkins_checks()
        for spec in self.effective_exposes():
            r = expose.expose_state(hub, spec)
            level = "ok" if r.state == "ready" else "warn"
            checks.append(Check(f"expose {spec.namespace}/{spec.name}", level, r.detail))
        return checks


def _node_ready(node: dict[str, object]) -> bool:
    return _condition(node, "Ready")


def _condition(node: dict[str, object], kind: str) -> bool:
    conditions = (node.get("status") or {}).get("conditions") or []  # type: ignore[union-attr]
    return any(c.get("type") == kind and c.get("status") == "True" for c in conditions)
