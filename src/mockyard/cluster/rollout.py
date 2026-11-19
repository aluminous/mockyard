"""Observing and steering an Argo Rollout from tests (no kubectl-argo-rollouts plugin needed).

`promote`, `abort`, `retry` and `undo` send the patches `kubectl argo rollouts` sends
(pkg/kubectl-argo-rollouts/cmd/{promote,abort,retry,undo}/*.go in argoproj/argo-rollouts, read
at v1.8.3 and v1.4.1); `set_pods_ready` is a test lever with no plugin equivalent
(docs/testing.md, "Rollouts in tests").
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from mockyard.cluster.kubectl import Kubectl
from mockyard.core import timing
from mockyard.core.errors import CommandError, MockyardError, WaitTimeout
from mockyard.core.readiness import wait_until
from mockyard.core.runner import CommandResult

# Rollouts 1.8 writes the unqualified name; older versions the qualified one. Accept both.
SCALE_DOWN_ANNOTATIONS = ("scale-down-deadline", "argo-rollouts.argoproj.io/scale-down-deadline")
HASH_LABEL = "rollouts-pod-template-hash"


@dataclass(frozen=True)
class ReplicaSetInfo:
    name: str
    hash: str
    role: str  # stable | canary | old
    replicas: int
    ready: int
    scale_down_deadline: str | None = None


@dataclass(frozen=True)
class RolloutState:
    name: str
    phase: str
    paused: bool
    message: str
    stable_hash: str
    current_hash: str
    replica_sets: list[ReplicaSetInfo] = field(default_factory=list)
    weights: dict[str, dict[str, int]] = field(default_factory=dict)
    """`<virtualservice>/<route>` -> {"stable"|"canary"|<host>: weight}."""
    step: int | None = None
    """`status.currentStepIndex` (None: no canary steps)."""
    steps: int = 0
    aborted: bool = False
    generation: int = 0
    observed_generation: str = ""
    """`status.observedGeneration` (a string on Rollouts 1.x)."""

    @property
    def current(self) -> bool:
        """The status describes the current spec (observedGeneration == generation): right
        after a spec change the old status, even `Healthy`, is still reported for a moment."""
        return self.observed_generation == str(self.generation)

    def _role(self, role: str) -> list[ReplicaSetInfo]:
        return [r for r in self.replica_sets if r.role == role]

    @property
    def stable(self) -> ReplicaSetInfo | None:
        return next(iter(self._role("stable")), None)

    @property
    def canary(self) -> ReplicaSetInfo | None:
        return next(iter(self._role("canary")), None)

    @property
    def old(self) -> list[ReplicaSetInfo]:
        return self._role("old")


def _host_role(host: str, namespace: str, stable: str | None, canary: str | None) -> str:
    short = host.split(".", 1)[0]
    same_ns = host == short or host.split(".")[1:2] == [namespace]
    for role, svc in (("stable", stable), ("canary", canary)):
        if svc and short == svc and same_ns:
            return role
    return host


def virtualservice_weights(
    vs: dict[str, Any], routes: list[str], namespace: str, stable: str | None, canary: str | None
) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    name = vs["metadata"]["name"]
    for http in (vs.get("spec") or {}).get("http") or []:
        rname = http.get("name", "")
        if routes and rname not in routes:
            continue
        dests = http.get("route") or []
        weights: dict[str, int] = {}
        for d in dests:
            host = (d.get("destination") or {}).get("host", "")
            default = 100 if len(dests) == 1 else 0
            weights[_host_role(host, namespace, stable, canary)] = int(d.get("weight", default))
        out[f"{name}/{rname}"] = weights
    return out


def canary_step_index(ro: dict[str, Any]) -> int | None:
    """`replicasetutil.GetCurrentCanaryStep`'s index: None without canary steps, else
    `status.currentStepIndex` (0 when unset)."""
    steps = ((ro.get("spec") or {}).get("strategy") or {}).get("canary", {}) or {}
    if not steps.get("steps"):
        return None
    return int((ro.get("status") or {}).get("currentStepIndex") or 0)


def promote_patches(ro: dict[str, Any], *, full: bool = False, skip_current_step: bool = False,
                    skip_all_steps: bool = False, inconclusive_branch: bool = True
                    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None,
                               dict[str, Any] | None]:
    """`(spec_patch, status_patch, unified_patch)` exactly as `getPatches` in
    pkg/kubectl-argo-rollouts/cmd/promote/promote.go (v1.8.3; `inconclusive_branch=False` is
    v1.4.1, which has no `isInconclusive` case). All three are merge patches; the status patch
    goes to the `status` subresource, the unified one replaces the spec patch when that
    subresource is not found (pre-0.10 controllers)."""
    spec, status = ro.get("spec") or {}, ro.get("status") or {}
    canary = (spec.get("strategy") or {}).get("canary")
    steps = len((canary or {}).get("steps") or [])
    index = canary_step_index(ro)
    spec_p: dict[str, Any] | None = None
    status_p: dict[str, Any] | None = None
    unified: dict[str, Any] | None = None

    def next_index() -> int:
        assert index is not None
        return index + 1 if index < steps else index

    if skip_current_step:
        if index is not None:
            status_p = unified = {"status": {"currentStepIndex": next_index()}}
    elif skip_all_steps:
        status_p = unified = {"status": {"currentStepIndex": steps}}
    elif full:
        if status.get("currentPodHash") != status.get("stableRS"):
            status_p = {"status": {"promoteFull": True}}
    else:
        unified = {"spec": {"paused": False}, "status": {"pauseConditions": None}}
        if spec.get("paused"):
            spec_p = {"spec": {"paused": False}}
        analysis = ((status.get("canary") or {}).get("currentStepAnalysisRunStatus") or {})
        inconclusive = (canary is not None and analysis.get("status") == "Inconclusive")
        if (inconclusive_branch and inconclusive and status.get("pauseConditions")
                and status.get("controllerPause")):
            if index is not None:
                status_p = {"status": {"pauseConditions": None, "controllerPause": False,
                                       "currentStepIndex": next_index()}}
        elif status.get("pauseConditions"):
            status_p = {"status": {"pauseConditions": None}}
        elif canary is not None and index is not None:
            # promote in the middle of an analysis/experiment step: next step
            status_p = {"status": {"pauseConditions": None, "currentStepIndex": next_index()}}
            unified = {"spec": {"paused": False},
                       "status": {"pauseConditions": None, "currentStepIndex": next_index()}}
    return spec_p, status_p, unified


REVISION_ANNOTATION = "rollout.argoproj.io/revision"


def _template_without_hash(tmpl: dict[str, Any]) -> dict[str, Any]:
    out = json.loads(json.dumps(tmpl))
    labels = (out.get("metadata") or {}).get("labels")
    if isinstance(labels, dict):
        labels.pop(HASH_LABEL, None)
    return out


def undo_template(ro: dict[str, Any], replica_sets: Sequence[dict[str, Any]],
                  to_revision: int = 0) -> tuple[int, dict[str, Any]]:
    """The revision and pod template `kubectl argo rollouts undo` rolls back to
    (cmd/undo/undo.go `rolloutRevision`): the previous revision by default, else `to_revision`;
    the template without the `rollouts-pod-template-hash` label."""
    uid = (ro.get("metadata") or {}).get("uid")
    owned: list[tuple[int, dict[str, Any]]] = []
    for rs in replica_sets:
        meta = rs.get("metadata") or {}
        owners = meta.get("ownerReferences") or []
        if not any(o.get("kind") == "Rollout" and o.get("name") == ro["metadata"].get("name")
                   and (uid is None or o.get("uid") in (None, uid)) for o in owners):
            continue
        rev = (meta.get("annotations") or {}).get(REVISION_ANNOTATION)
        if rev is not None and str(rev).isdigit():
            owned.append((int(rev), rs))
    name = (ro.get("metadata") or {}).get("name")
    if to_revision:
        found = [rs for rev, rs in owned if rev == to_revision]
        if not found:
            raise MockyardError(f"unable to find specified revision {to_revision} in history",
                                hint=f"revisions of {name}: {sorted(r for r, _ in owned)}")
        chosen = (to_revision, found[0])
    else:
        revs = sorted(owned, key=lambda x: x[0])
        if len(revs) < 2:
            raise MockyardError(f"no revision found for rollout {name!r}",
                                hint="undo needs a previous revision (a second ReplicaSet)")
        chosen = revs[-2]
    tmpl = _template_without_hash((chosen[1].get("spec") or {}).get("template") or {})
    current = _template_without_hash((ro.get("spec") or {}).get("template") or {})
    if tmpl == current:
        raise MockyardError(f"skipped rollback (current template already matches revision "
                            f"{chosen[0]})")
    return chosen[0], tmpl


@dataclass(frozen=True)
class ProbeTarget:
    """What the kubelet's readiness probe of a container connects to."""

    pod: str
    ip: str
    port: int
    container: str


def readiness_targets(pod: dict[str, Any]) -> list[ProbeTarget]:
    """The TCP port each container's readiness probe uses (httpGet, tcpSocket, grpc; a named
    port resolved through the container's ports). An exec probe or no probe raises."""
    meta, spec = pod.get("metadata") or {}, pod.get("spec") or {}
    name, ip = meta.get("name", ""), (pod.get("status") or {}).get("podIP")
    if not ip:
        raise MockyardError(f"pod {name} has no IP yet")
    out: list[ProbeTarget] = []
    for c in spec.get("containers") or []:
        probe = c.get("readinessProbe")
        if not probe:
            continue
        handler = probe.get("httpGet") or probe.get("tcpSocket") or probe.get("grpc")
        if handler is None:
            raise MockyardError(
                f"pod {name} container {c.get('name')}: the readiness probe is not a network "
                "probe (exec), which set_pods_ready cannot fail",
                hint="docs/testing.md, \"Pod readiness\"")
        port = handler.get("port")
        if isinstance(port, str) and not port.isdigit():
            named = [p.get("containerPort") for p in c.get("ports") or []
                     if p.get("name") == port]
            if not named:
                raise MockyardError(f"pod {name}: named probe port {port!r} not found")
            port = named[0]
        out.append(ProbeTarget(name, ip, int(port), str(c.get("name", ""))))
    if not out:
        raise MockyardError(
            f"pod {name} has no readiness probe, so it is Ready whenever it runs: there is "
            "nothing to fail", hint="docs/testing.md, \"Pod readiness\"")
    return out


UNREADY_COMMENT = "mockyard-unready"


def unready_script(targets: Sequence[ProbeTarget], namespace: str) -> str:
    """Node shell script: reject the node's own connections (the kubelet's probes) to each
    target, idempotently, tagged so `ready_script` removes exactly these rules."""
    lines = []
    for t in targets:
        rule = (f"OUTPUT -d {t.ip}/32 -p tcp --dport {t.port} -m comment --comment "
                f"'{UNREADY_COMMENT} {namespace}/{t.pod}' -j REJECT --reject-with tcp-reset")
        lines.append(f"iptables -C {rule} 2>/dev/null || iptables -I {rule}")
    return "set -e\n" + "\n".join(lines) + "\n"


def ready_script(namespace: str, pods: Sequence[str] | None) -> str:
    """Node shell script: delete the rules `unready_script` added (for `pods`, or every pod of
    `namespace`)."""
    match = (" -e ".join(f"'{UNREADY_COMMENT} {namespace}/{p}\"'" for p in pods) if pods
             else f"'{UNREADY_COMMENT} {namespace}/'")
    return ("iptables -S OUTPUT | grep -F -e " + match
            + " | sed 's/^-A /-D /' | while read -r rule; do eval iptables $rule; done\n")


NodeExec = Callable[[list[str]], CommandResult]


class RolloutProbe:
    def __init__(self, kubectl: Kubectl, name: str, namespace: str, *,
                 controller_version: str | None = None, node_exec: NodeExec | None = None,
                 watch_opener: Any = None, cluster: str = "") -> None:
        self.kubectl = kubectl
        self.name = name
        self.namespace = namespace
        self.controller_version = controller_version
        """The cluster's Rollouts version (`1.8.3`): picks the plugin version's promote."""
        self.node_exec = node_exec
        self.watch_opener = watch_opener
        self.cluster = cluster

    def raw(self) -> dict[str, Any]:
        return self.kubectl.get_json("rollouts.argoproj.io", self.name, namespace=self.namespace)

    def state(self) -> RolloutState:
        return self.state_from(self.raw())

    def state_from(self, ro: dict[str, Any], *, related: bool = True) -> RolloutState:
        """The state of the Rollout object `ro`; with `related`, its ReplicaSets and
        VirtualService weights are read too."""
        spec, status = ro.get("spec") or {}, ro.get("status") or {}
        stable_hash = status.get("stableRS", "")
        current_hash = status.get("currentPodHash", "")
        rss = []
        items = (self.kubectl.get_json("replicasets", namespace=self.namespace).get("items", [])
                 if related else [])
        for rs in items:
            meta = rs["metadata"]
            owners = meta.get("ownerReferences") or []
            if not any(o.get("kind") == "Rollout" and o.get("name") == self.name for o in owners):
                continue
            h = (meta.get("labels") or {}).get(HASH_LABEL, "")
            role = "stable" if h == stable_hash else "canary" if h == current_hash else "old"
            ann = meta.get("annotations") or {}
            deadline = next((ann[a] for a in SCALE_DOWN_ANNOTATIONS if a in ann), None)
            rss.append(
                ReplicaSetInfo(
                    name=meta["name"],
                    hash=h,
                    role=role,
                    replicas=int((rs.get("spec") or {}).get("replicas", 0)),
                    ready=int((rs.get("status") or {}).get("readyReplicas", 0) or 0),
                    scale_down_deadline=deadline,
                )
            )
        canary = (spec.get("strategy") or {}).get("canary") or {}
        istio = (canary.get("trafficRouting") or {}).get("istio") or {}
        services = istio.get("virtualServices") or (
            [istio["virtualService"]] if istio.get("virtualService") else []
        )
        weights: dict[str, dict[str, int]] = {}
        for vs_ref in services if related else []:
            vs = self.kubectl.get_json(
                "virtualservices.networking.istio.io", vs_ref["name"], namespace=self.namespace
            )
            weights.update(
                virtualservice_weights(
                    vs,
                    list(vs_ref.get("routes") or []),
                    self.namespace,
                    canary.get("stableService"),
                    canary.get("canaryService"),
                )
            )
        return RolloutState(
            name=self.name,
            phase=str(status.get("phase", "")),
            paused=bool(status.get("pauseConditions")) or bool(spec.get("paused")),
            message=str(status.get("message", "")),
            stable_hash=stable_hash,
            current_hash=current_hash,
            replica_sets=sorted(rss, key=lambda r: r.name),
            weights=weights,
            step=canary_step_index(ro),
            steps=len(canary.get("steps") or []),
            aborted=bool(status.get("abort")),
            generation=int((ro.get("metadata") or {}).get("generation") or 0),
            observed_generation=str(status.get("observedGeneration", "")),
        )

    # -- waiting -----------------------------------------------------------------------------
    @timing.timed_wait
    def wait(
        self, predicate: Callable[[RolloutState], bool], *, what: str, timeout: float = 300
    ) -> RolloutState:
        """Poll every 2 s until `predicate(state)` (use `wait_for` not to miss short states)."""
        def check() -> RolloutState | None:
            s = self.state()
            return s if predicate(s) else None

        return wait_until(check, timeout=timeout, interval=2.0, what=f"rollout {self.name}: {what}")

    def wait_phase(self, phase: str, *, timeout: float = 300) -> RolloutState:
        return self.wait(lambda s: s.phase == phase, what=f"phase {phase}", timeout=timeout)

    def wait_paused(self, *, timeout: float = 300) -> RolloutState:
        return self.wait(lambda s: s.paused and s.phase == "Paused", what="paused", timeout=timeout)

    @timing.timed_wait
    def wait_for(self, phase: str | None = None, *, step: int | None = None,
                 paused: bool | None = None, aborted: bool | None = None,
                 predicate: Callable[[RolloutState], bool] | None = None,
                 current: bool = True, timeout: float = 300) -> RolloutState:
        """Watch the Rollout (every write, nothing missed) until its status matches: `phase`,
        canary `step` (`status.currentStepIndex`), `paused`, `aborted`, and `predicate` on the
        full state (ReplicaSets, weights; read only when the rest matches). `current` (default)
        also requires `observedGeneration == generation`, so the stale `Healthy` reported just
        after a spec change does not count. Returns the matching state."""
        from mockyard.cluster.rollout_watch import Feed, WatchSpec

        want = {k: v for k, v in (("phase", phase), ("step", step), ("paused", paused),
                                   ("aborted", aborted)) if v is not None}
        what = ", ".join(f"{k}={v}" for k, v in want.items()) or "predicate"
        spec = WatchSpec(self.cluster, self.kubectl, "rollouts.argoproj.io",
                         namespace=self.namespace, field_selector=f"metadata.name={self.name}")
        deadline = time.monotonic() + timeout
        last: RolloutState | None = None
        with Feed([spec], opener=self.watch_opener) as feed:
            while True:
                ev = feed.get(deadline - time.monotonic())
                if ev is None:
                    seen = (f"last seen: phase={last.phase} step={last.step} paused="
                            f"{last.paused} aborted={last.aborted} message={last.message!r}"
                            if last else "the Rollout was not seen")
                    raise WaitTimeout(f"timed out after {timeout:.0f}s waiting for rollout "
                                      f"{self.namespace}/{self.name}: {what} ({seen})")
                if ev.type == "DELETED":
                    continue
                s = self.state_from(ev.object, related=False)
                last = s
                if current and not s.current:
                    continue
                if any(getattr(s, k) != v for k, v in want.items()):
                    continue
                if predicate is None:
                    return s
                full = self.state_from(ev.object)
                if predicate(full):
                    return full

    # -- what `kubectl argo rollouts` does ---------------------------------------------------
    def _patch(self, patch: Any, *, subresource: str | None = None,
               kind: str = "merge") -> None:
        sub = ["--subresource", subresource] if subresource else []
        self.kubectl.run("patch", "rollouts.argoproj.io", self.name, "-n", self.namespace,
                         "--type", kind, *sub, "-p", json.dumps(patch, separators=(",", ":")))

    def _patch_status(self, patch: dict[str, Any]) -> None:
        self._patch({"status": patch}, subresource="status")

    def _status_or_main(self, status_patch: dict[str, Any],
                        fallback: dict[str, Any] | None) -> bool:
        """The plugin's pattern: the status subresource first; on NotFound (no status
        subresource) `fallback` on the main resource. Returns whether the fallback ran."""
        try:
            self._patch(status_patch, subresource="status")
            return False
        except CommandError as e:
            if "NotFound" not in str(e) and "not found" not in str(e).lower():
                raise
            if fallback is not None:
                self._patch(fallback)
            return True

    def promote(self, *, full: bool = False, skip_current_step: bool = False,
                skip_all_steps: bool = False) -> dict[str, Any]:
        """`kubectl argo rollouts promote [--full|--skip-current-step|--skip-all-steps]`
        (promote.go `PromoteRollout`): plain promote continues past the current pause (or
        analysis/experiment step); `full=True` skips the remaining steps and analysis
        (`status.promoteFull`, only when the canary is not already stable). Returns the
        patches sent (`{"spec": ..., "status": ...}`)."""
        if skip_current_step and skip_all_steps:
            raise MockyardError("Cannot use skip-current-step and skip-all-steps flags at the "
                                "same time")
        ro = self.raw()
        strategy = (ro.get("spec") or {}).get("strategy") or {}
        if skip_current_step or skip_all_steps:
            if strategy.get("blueGreen") is not None:
                raise MockyardError("Cannot skip steps of a bluegreen rollout. Run without a "
                                    "flags")
            if strategy.get("canary") is not None and not strategy["canary"].get("steps"):
                raise MockyardError("Cannot skip steps of a rollout without steps")
        legacy = bool(self.controller_version and self.controller_version.startswith(
            ("1.0", "1.1.", "1.2.", "1.3.", "1.4.")))
        spec_p, status_p, unified = promote_patches(
            ro, full=full, skip_current_step=skip_current_step, skip_all_steps=skip_all_steps,
            inconclusive_branch=not legacy)
        if status_p is not None and self._status_or_main(status_p, None):
            spec_p = unified
        if spec_p is not None:
            self._patch(spec_p)
        return {"spec": spec_p, "status": status_p}

    def abort(self) -> None:
        """`kubectl argo rollouts abort` (abort.go): `{"status":{"abort":true}}`."""
        patch = {"status": {"abort": True}}
        self._status_or_main(patch, patch)

    def retry(self) -> None:
        """`kubectl argo rollouts retry rollout` (retry.go): `{"status":{"abort":false}}`."""
        patch = {"status": {"abort": False}}
        self._status_or_main(patch, patch)

    def undo(self, to_revision: int = 0) -> int:
        """`kubectl argo rollouts undo [--to-revision N]` (undo.go): a JSON patch replacing
        `spec.template` with the chosen revision's ReplicaSet template (hash label removed);
        a new revision of the Rollout. Returns the revision rolled back to. Rollouts with
        `workloadRef` are refused (the plugin patches the referenced workload)."""
        ro = self.raw()
        if (ro.get("spec") or {}).get("workloadRef"):
            raise MockyardError("undo of a Rollout with workloadRef is not supported here",
                                hint="kubectl argo rollouts undo patches the referenced workload")
        items = self.kubectl.get_json("replicasets", namespace=self.namespace).get("items", [])
        rev, tmpl = undo_template(ro, items, to_revision)
        self._patch([{"op": "replace", "path": "/spec/template", "value": tmpl}], kind="json")
        return rev

    # -- test levers -------------------------------------------------------------------------
    def pods(self, role: str = "canary") -> list[dict[str, Any]]:
        """The Rollout's pods of `role`: `canary` (status.currentPodHash), `stable`
        (status.stableRS) or `all`."""
        status = self.raw().get("status") or {}
        hashes = {"canary": status.get("currentPodHash"), "stable": status.get("stableRS")}
        sel: list[str] = []
        if role != "all":
            if role not in hashes:
                raise MockyardError(f"unknown pod role {role!r}", hint="canary, stable or all")
            if not hashes[role]:
                raise MockyardError(f"rollout {self.name} has no {role} ReplicaSet yet")
            sel = ["-l", f"{HASH_LABEL}={hashes[role]}"]
        items = self.kubectl.get_json("pods", *sel, namespace=self.namespace).get("items", [])
        out = []
        for p in items:
            owners = (p.get("metadata") or {}).get("ownerReferences") or []
            if role == "all" and not any(o.get("kind") == "ReplicaSet" and str(
                    o.get("name", "")).startswith(f"{self.name}-") for o in owners):
                continue
            if (p.get("metadata") or {}).get("deletionTimestamp"):
                continue
            out.append(p)
        return out

    def set_pods_ready(self, ready: bool, *, role: str = "canary", wait: bool = True,
                       timeout: float = 120) -> list[str]:
        """Test lever: make the Rollout's `role` pods fail (`ready=False`) or pass again their
        readiness probes, without touching the image or the objects. The node rejects its own
        TCP connections to each pod's probe port (an iptables rule in the Kind node's OUTPUT
        chain), so the kubelet's httpGet/tcpSocket/grpc probes fail while traffic from other
        pods still reaches the app. Applies to the pods that exist now (call it again after a
        scale-up); a liveness probe on the same port fails too and restarts the container.
        With `wait`, waits until every such pod's Ready condition matches. Returns the pod
        names."""
        if self.node_exec is None:
            raise MockyardError("set_pods_ready needs the cluster's node (cluster backend)")
        pods = self.pods(role)
        names = [p["metadata"]["name"] for p in pods]
        if ready:
            self.node_exec(["sh", "-c", ready_script(self.namespace, names or None)])
        else:
            if not pods:
                raise MockyardError(f"rollout {self.name} has no {role} pods")
            targets = [t for p in pods for t in readiness_targets(p)]
            self.node_exec(["sh", "-c", unready_script(targets, self.namespace)])
        if wait and names:
            want = "True" if ready else "False"

            def check() -> bool:
                items = self.kubectl.get_json("pods", namespace=self.namespace).get("items", [])
                by = {p["metadata"]["name"]: p for p in items}
                return all(any(c.get("type") == "Ready" and c.get("status") == want
                               for c in (by.get(n, {}).get("status") or {}).get("conditions")
                               or []) for n in names if n in by)

            wait_until(check, timeout=timeout, interval=1.0,
                       what=f"{role} pods of {self.name} Ready={want}",
                       hint="unready takes the probe's failureThreshold x periodSeconds")
        return names
