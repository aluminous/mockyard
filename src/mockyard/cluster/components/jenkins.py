"""The `jenkins` hub component: the real Jenkins (docs/jenkins.md).

Opt in with a top-level `jenkins:` section in the topology (or `components: [jenkins]` on the
hub). The image is built by the fetch recipe `jenkins` for the node platform into the fetch
cache, and the hub's node pulls it through the registry proxy. Jenkins is installed after the
emulators, and its
pod's init container waits until every emulator hostname resolves, so the JVM never caches a
failed lookup of the GHES or a mock hostname. The manifests are in `mockyard.jenkins.manifests`.

Health (`wait_ready`, `status`) goes through the API server's Service proxy, no port-forward:
`/api/json` answers, and every pinned plugin is installed and active.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from mockyard.cluster import dns
from mockyard.cluster.components.base import ComponentContext
from mockyard.cluster.profiles import Profile
from mockyard.core import timing
from mockyard.core.errors import MockyardError
from mockyard.core.readiness import wait_until
from mockyard.jenkins.manifests import (
    DEPLOYMENT,
    NAMESPACE,
    SERVICE,
    JenkinsPlan,
    manifests,
    service_fqdn,
)

if TYPE_CHECKING:
    from mockyard.cluster.handle import ClusterHandle
    from mockyard.cluster.kubectl import Kubectl
    from mockyard.cluster.status import Check

NAME = "jenkins"


def recipe_version() -> str:
    """The Jenkins version the fetch recipe builds (`2.479.1`): the declared `core`, which
    must also be the base image's tag."""
    from mockyard.fetch.jenkins_plugins import load_declared
    from mockyard.fetch.oci import parse_reference

    declared = load_declared()
    tag = (parse_reference(declared.image).tag or "").split("-", 1)[0]
    if tag != declared.core:
        raise MockyardError(f"data/jenkins-plugins.yaml: core {declared.core} but image tag "
                            f"{tag}; they must name the same Jenkins")
    return declared.core


def pinned_plugins() -> tuple[str, ...]:
    from mockyard.fetch.lock import packaged_lock

    return tuple(sorted(f.name for f in packaged_lock().files_for("jenkins-plugin")))


def aliases(plan: JenkinsPlan) -> list[dns.AliasRule]:
    """CoreDNS aliases in the hub: every Jenkins hostname -> its Service."""
    target = service_fqdn(plan.namespace)
    return [dns.AliasRule(h, target) for h in plan.hostnames]


# -- health through the API server proxy -------------------------------------------------------
def proxy_get(kubectl: Kubectl, path: str, params: dict[str, Any] | None = None, *,
              namespace: str = NAMESPACE, timeout: float = 20) -> dict[str, Any] | None:
    """GET a Jenkins JSON endpoint through the Service proxy; None if it does not answer."""
    query = f"?{urlencode(params)}" if params else ""
    res = kubectl.run(
        "get", "--raw",
        f"/api/v1/namespaces/{namespace}/services/{SERVICE}:http/proxy{path}{query}",
        timeout=timeout, check=False,
    )
    if not res.ok:
        return None
    try:
        return dict(json.loads(res.stdout))
    except ValueError:
        return None


@dataclass(frozen=True)
class JenkinsHealth:
    up: bool
    executors: int = 0
    active: tuple[str, ...] = ()
    inactive: tuple[str, ...] = ()
    """Installed but not active (failed to load, or disabled)."""
    missing: tuple[str, ...] = ()
    """Pinned but not installed at all."""
    extra: tuple[str, ...] = ()
    """Active plugins Jenkins added itself (detached from core), not in the pin list."""
    unmet: tuple[str, ...] = ()
    """`plugin needs dependency` for required dependencies that are not installed and active."""
    labels: tuple[str, ...] = ()
    """Labels the built-in node carries (its own `built-in` included)."""
    missing_labels: tuple[str, ...] = ()
    """Configured labels (topology jenkins.labels) the built-in node does not have."""

    @property
    def failed(self) -> tuple[str, ...]:
        return (*self.inactive, *self.missing, *self.unmet)

    @property
    def ok(self) -> bool:
        return self.up and not self.failed


def health(kubectl: Kubectl, plan: JenkinsPlan) -> JenkinsHealth:
    info = proxy_get(kubectl, "/api/json", {"tree": "mode,numExecutors"}, namespace=plan.namespace)
    if info is None:
        return JenkinsHealth(up=False)
    raw = proxy_get(kubectl, "/pluginManager/api/json",
                    {"depth": 1,
                     "tree": "plugins[shortName,active,enabled,dependencies[shortName,optional]]"},
                    namespace=plan.namespace) or {}
    plugins = {str(p.get("shortName")): bool(p.get("active")) for p in raw.get("plugins") or []}
    unmet = sorted(
        f"{p.get('shortName')} needs {d.get('shortName')}"
        for p in raw.get("plugins") or []
        for d in p.get("dependencies") or []
        if not d.get("optional") and not plugins.get(str(d.get("shortName")))
    )
    pinned = set(plan.plugins)
    node = proxy_get(kubectl, "/computer/(built-in)/api/json", {"tree": "assignedLabels[name]"},
                     namespace=plan.namespace) or {}
    labels = tuple(sorted(str(x.get("name")) for x in node.get("assignedLabels") or []))
    return JenkinsHealth(
        up=True,
        executors=int(info.get("numExecutors") or 0),
        active=tuple(sorted(n for n, a in plugins.items() if a)),
        inactive=tuple(sorted(n for n, a in plugins.items() if not a and n in pinned)),
        missing=tuple(sorted(pinned - set(plugins))),
        extra=tuple(sorted(n for n, a in plugins.items() if a and n not in pinned)),
        unmet=tuple(unmet),
        labels=labels,
        missing_labels=tuple(sorted(set(plan.labels) - set(labels))),
    )


def checks(kubectl: Kubectl, plan: JenkinsPlan) -> list[Check]:
    from mockyard.cluster.status import Check

    h = health(kubectl, plan)
    if not h.up:
        return [Check("jenkins", "fail", f"not answering (deployment {plan.namespace}/"
                                         f"{DEPLOYMENT}); see `kubectl -n {plan.namespace} "
                                         "logs deploy/jenkins`")]
    detail = (f"{len(h.active)} plugin(s) active, {len(h.failed)} failed"
              + (f": {', '.join(h.failed)}" if h.failed else "")
              + f" ({len(plan.plugins)} pinned)")
    labels = f", labels {' '.join(h.labels) or '(none)'}"
    if h.missing_labels:
        up = Check("jenkins", "fail", f"built-in node lacks label(s) {', '.join(h.missing_labels)} "
                                      f"(topology jenkins.labels){labels}")
    else:
        up = Check("jenkins", "ok", f"healthy, {h.executors} executor(s), {plan.url}{labels}")
    return [
        up,
        Check("jenkins plugins", "ok" if not h.failed else "fail", detail),
    ]


class JenkinsComponent:
    name = NAME
    # After the emulators: their Services (and CoreDNS aliases) exist before Jenkins starts.
    after: tuple[str, ...] = ("emulators", "istio", "argo-rollouts")

    def check(self, profile: Profile) -> None:
        pin = profile.jenkins
        if pin is not None and pin.version != recipe_version():
            raise MockyardError(
                f"profile {profile.name!r} pins Jenkins {pin.version}, but the image recipe "
                f"builds {recipe_version()}",
                hint="the core, base image and top-level plugins are declared in "
                "src/mockyard/fetch/data/jenkins-plugins.yaml: change `core` and `image` there, "
                "run `mockyard lock update`, and set the profile's jenkins.version to match",
            )

    def images(self, profile: Profile) -> list[str]:
        return []  # built by the fetch recipe; the environment declares it to the proxy

    def _plan(self, ctx: ComponentContext) -> JenkinsPlan:
        plan = ctx.options.get(NAME)
        if not isinstance(plan, JenkinsPlan):
            raise MockyardError("jenkins: no plan in the component context (internal error)")
        return plan

    def install(self, cluster: ClusterHandle, ctx: ComponentContext) -> None:
        cluster.kubectl.apply(manifests(self._plan(ctx)), server_side=True)

    def wait_ready(self, cluster: ClusterHandle, ctx: ComponentContext) -> None:
        plan = self._plan(ctx)
        k = cluster.kubectl
        try:
            with timing.span("rollout", cluster=cluster.key):
                k.rollout_status(f"deployment/{DEPLOYMENT}", namespace=plan.namespace,
                                 timeout=600)
        except MockyardError as e:
            raise MockyardError(
                f"Jenkins did not become ready: {e.message}",
                hint=f"`mockyard kubectl hub -- -n {plan.namespace} logs deploy/jenkins "
                "--all-containers` (the init container waits for the emulator hostnames)",
            ) from None
        last: JenkinsHealth = JenkinsHealth(up=False)

        def ok() -> bool:
            nonlocal last
            last = health(k, plan)
            return last.up and not last.failed and not last.missing_labels

        try:
            with timing.span("plugins active", cluster=cluster.key):
                wait_until(ok, timeout=120, interval=2.0, what="Jenkins plugins active")
        except MockyardError:
            raise MockyardError(
                f"Jenkins is up but pinned plugins are not active: {', '.join(last.failed)}"
                if last.up and last.failed else
                f"Jenkins's built-in node lacks label(s) {', '.join(last.missing_labels)}"
                if last.up else "Jenkins does not answer through the API server proxy",
                hint="a plugin that fails to load usually lacks a dependency: the lock's "
                "jenkins-plugin list must be the full closure (docs/jenkins.md)",
            ) from None
