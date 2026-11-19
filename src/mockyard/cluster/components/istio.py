"""Istio from the upstream Helm charts pinned in the profile (base, istiod, gateway).

Kept pristine: no namespace is labelled for sidecar injection and no harness workload joins the
mesh. The only harness resources are one ClusterIP ingress gateway (namespace `istio-ingress`)
and one Gateway (`istio-ingress/mockyard-gateway`), so VirtualServices have a real gateway to
reference and Argo's Istio traffic routing reconciles normally.

Two version families with different charts and values (`family_for`):

* **modern** (1.22 and later; the `modern` profile pins 1.25.5): the charts from the Helm
  repository (`base`, `istiod`, `gateway` .tgz), the gateway labelled `istio: ingress`.
* **1.10** (the `legacy` profile): no chart repository carries 1.10, so the charts come from
  the release archive's `manifests/charts/` (`base`, `istio-control/istio-discovery`,
  `gateways/istio-ingress`), whose values are shaped differently (`pilot.image`,
  `gateways.istio-ingressgateway.*`, a gateway chart that defaults to `gcr.io/istio-testing`
  `latest` unless `global.hub`/`global.tag` are set), and the gateway is labelled
  `istio: ingressgateway`.

Where the official images run (`plan`): Istio 1.10's images are linux/amd64 only and crash
under emulation on arm64, so on arm64 nodes istiod runs the arm64 pilot image the profile pins
(`istio.native_pilot.image`, docs/legacy.md) and the ingress gateway is a selector-compatible
placeholder (its proxy image is amd64 only): Gateway and VirtualService objects, istiod's
validation and Argo's weight reconciliation are real, ingress traffic is not proxied.
"""

from __future__ import annotations

import re
import tarfile
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from mockyard.cluster.components.base import ComponentContext
from mockyard.cluster.kubectl import namespace_manifest
from mockyard.cluster.probe import PROBE_IMAGE
from mockyard.cluster.profiles import Artifact, IstioPin, Profile
from mockyard.core import timing
from mockyard.core.errors import MockyardError
from mockyard.core.readiness import wait_until

if TYPE_CHECKING:
    from mockyard.cluster.environment import ClusterHandle

SYSTEM_NAMESPACE = "istio-system"
GATEWAY_NAMESPACE = "istio-ingress"
GATEWAY_RELEASE = "istio-ingress"
GATEWAY_NAME = "mockyard-gateway"
GATEWAY_REF = f"{GATEWAY_NAMESPACE}/{GATEWAY_NAME}"
CHARTS = ("base", "istiod", "gateway")
PLACEHOLDER_NOTE = (
    "ingress gateway is a selector-compatible placeholder: Istio {version}'s proxy image is "
    "linux/amd64 only, so ingress traffic is NOT proxied in this lane (Gateway/VirtualService, "
    "istiod validation and Argo weights are real; docs/legacy.md)"
)

TUNING_OPTION = "istio-harness-tuning"
"""`ComponentContext.options` key: the topology's `istio.harness_tuning` (default True)."""

_GW = "gateways.istio-ingressgateway"

# Harness tuning (topology `istio.harness_tuning`, default true; docs/topology.md, "Istio
# harness tuning"): value -> why. Off, Istio is installed with the charts' own defaults:
# slower to come up, more memory requested, and the gateway's
# metadata-server lookup appears in the egress report.
_SMALL = "small requests: the chart defaults are sized for production clusters"
MODERN_ISTIOD_TUNING = {
    "pilot.autoscaleEnabled": ("false", "one istiod, no HorizontalPodAutoscaler"),
    "pilot.replicaCount": ("1", "one istiod (the chart's default too; pinned so a chart "
                           "change cannot add replicas)"),
    "pilot.resources.requests.cpu": ("50m", _SMALL + " (default 500m)"),
    "pilot.resources.requests.memory": ("256Mi", _SMALL + " (default 2Gi)"),
    "global.proxy.resources.requests.cpu": ("10m", _SMALL + " (injected proxies; default "
                                            "100m)"),
    "global.proxy.resources.requests.memory": ("64Mi", _SMALL + " (injected proxies; default "
                                               "128Mi)"),
    "pilot.env.CLOUD_PLATFORM": ("none", "no cloud-platform discovery (GCP metadata server, "
                                 "AWS/Azure IMDS): it is egress (docs/offline.md, \"Egress\")"),
    "global.proxy.readinessPeriodSeconds": ("1", "the gateway's injected readiness probe (the "
                                            "real /healthz/ready of its Envoy) every second "
                                            "instead of every 15 s, which often made `up` "
                                            "wait 15 s for a gateway already up"),
}
MODERN_GATEWAY_TUNING = {
    "service.type": ("ClusterIP", "no LoadBalancer Service (Kind has no load balancer; it "
                     "would stay pending)"),
    "autoscaling.enabled": ("false", "no HorizontalPodAutoscaler"),
    "resources.requests.cpu": ("10m", _SMALL + " (default 100m)"),
    "resources.requests.memory": ("64Mi", _SMALL + " (default 128Mi)"),
    "env.CLOUD_PLATFORM": ("none", "the gateway's istio-agent otherwise looks up "
                           "metadata.google.internal at start (egress)"),
}
# Istio 1.10: istiod does no platform discovery (only pilot-agent does, in the gateway, and
# 1.10 has no CLOUD_PLATFORM switch; docs/legacy.md, "Egress").
LEGACY_ISTIOD_TUNING = {
    k: MODERN_ISTIOD_TUNING[k] for k in (
        "pilot.autoscaleEnabled", "pilot.replicaCount", "pilot.resources.requests.cpu",
        "pilot.resources.requests.memory", "global.proxy.resources.requests.cpu",
        "global.proxy.resources.requests.memory")
}
LEGACY_GATEWAY_TUNING = {
    f"{_GW}.type": MODERN_GATEWAY_TUNING["service.type"],
    f"{_GW}.autoscaleEnabled": ("false", "no HorizontalPodAutoscaler"),
    f"{_GW}.resources.requests.cpu": ("10m", _SMALL),
    f"{_GW}.resources.requests.memory": ("64Mi", _SMALL),
}


@dataclass(frozen=True)
class Family:
    """How one Istio version family is installed."""

    name: str
    chart_artifacts: Mapping[str, str]
    """chart -> profile artifact key holding it."""
    chart_paths: Mapping[str, str] = field(default_factory=dict)
    """chart -> folder inside an archive artifact (empty: the artifact is the chart .tgz)."""
    base_values: Mapping[str, str] = field(default_factory=dict)
    istiod_values: Mapping[str, str] = field(default_factory=dict)
    gateway_values: Mapping[str, str] = field(default_factory=dict)
    istiod_tuning: Mapping[str, tuple[str, str]] = field(default_factory=dict)
    """Harness tuning: value -> (setting, why); applied unless `istio.harness_tuning: false`."""
    gateway_tuning: Mapping[str, tuple[str, str]] = field(default_factory=dict)
    pilot_image_key: str = "pilot.image"
    gateway_hub_keys: tuple[str, str] | None = None
    """Values that name the gateway's image hub and tag (1.10's chart defaults them to
    gcr.io/istio-testing:latest)."""
    gateway_deployment: str = GATEWAY_RELEASE
    gateway_labels: Mapping[str, str] = field(default_factory=dict)
    networking_api: str = "networking.istio.io/v1"
    official_platforms: tuple[str, ...] = ("linux/amd64", "linux/arm64")

    def istiod(self, pilot_image: str | None, *, tuning: bool = True) -> dict[str, str]:
        values = dict(self.istiod_values)
        if tuning:
            values.update({k: v for k, (v, _) in self.istiod_tuning.items()})
        if pilot_image:
            # A full reference (with a slash) is used as is; global hub/tag stay untouched so
            # the injection template keeps naming the official proxy image.
            values[self.pilot_image_key] = pilot_image
        return values

    def gateway(self, version: str, *, tuning: bool = True) -> dict[str, str]:
        values = dict(self.gateway_values)
        if tuning:
            values.update({k: v for k, (v, _) in self.gateway_tuning.items()})
        if self.gateway_hub_keys:
            hub, tag = self.gateway_hub_keys
            values[hub] = "docker.io/istio"
            values[tag] = version
        return values

    @property
    def selector(self) -> dict[str, str]:
        return {"istio": self.gateway_labels["istio"]}


MODERN = Family(
    name="modern",
    chart_artifacts={c: c for c in CHARTS},
    base_values={"defaultRevision": "default"},
    istiod_tuning=MODERN_ISTIOD_TUNING,
    gateway_tuning=MODERN_GATEWAY_TUNING,
    pilot_image_key="pilot.image",
    gateway_deployment=GATEWAY_RELEASE,
    gateway_labels={"app": "istio-ingress", "istio": "ingress"},
    networking_api="networking.istio.io/v1",
)
LEGACY_1_10 = Family(
    name="1.10",
    chart_artifacts={c: "release" for c in CHARTS},
    chart_paths={"base": "manifests/charts/base",
                 "istiod": "manifests/charts/istio-control/istio-discovery",
                 "gateway": "manifests/charts/gateways/istio-ingress"},
    istiod_tuning=LEGACY_ISTIOD_TUNING,
    gateway_tuning=LEGACY_GATEWAY_TUNING,
    pilot_image_key="pilot.image",
    gateway_hub_keys=("global.hub", "global.tag"),
    gateway_deployment="istio-ingressgateway",
    gateway_labels={"app": "istio-ingressgateway", "istio": "ingressgateway"},
    # 1.10 serves networking.istio.io v1alpha3 and v1beta1 (v1 arrived in 1.22).
    networking_api="networking.istio.io/v1beta1",
    official_platforms=("linux/amd64",),
)


def version_tuple(version: str) -> tuple[int, int]:
    m = re.match(r"^(\d+)\.(\d+)", version)
    if not m:
        raise MockyardError(f"cannot parse Istio version {version!r}")
    return int(m.group(1)), int(m.group(2))


def family_for(version: str) -> Family:
    """The install family of an Istio version (charts, values, labels, API version)."""
    v = version_tuple(version)
    if v == (1, 10):
        return LEGACY_1_10
    if v >= (1, 22):
        return MODERN
    raise MockyardError(
        f"Istio {version} is not supported (Mockyard knows the 1.10 and the 1.22+ chart "
        "families)",
        hint="pin Istio 1.10.x or 1.22 and later in the profile",
    )


@dataclass(frozen=True)
class IstioPlan:
    """What Istio runs on one node platform."""

    version: str
    family: Family
    pilot: Literal["official", "published"]
    gateway: Literal["real", "placeholder"]
    platform: str
    pilot_image: str | None = None
    """`published`: the pinned image reference the nodes run (`name:tag@sha256:...`)."""

    @property
    def note(self) -> str | None:
        if self.gateway == "placeholder":
            return PLACEHOLDER_NOTE.format(version=self.version)
        return None

    def describe(self) -> str:
        pilot = ("official images" if self.pilot == "official"
                 else f"published pilot image {self.pilot_image}")
        return (f"Istio {self.version} on {self.platform}: {pilot}; "
                f"{'real' if self.gateway == 'real' else 'placeholder'} ingress gateway")


def _istio_pin(profile: Profile) -> IstioPin:
    pin = profile.istio
    if pin is None:
        raise MockyardError(f"profile {profile.name!r} pins no Istio version")
    return pin


def plan(profile: Profile, platform: str) -> IstioPlan:
    """Official images where they run; else the published pilot plus the gateway placeholder."""
    pin = _istio_pin(profile)
    fam = family_for(pin.version)
    if platform in fam.official_platforms:
        return IstioPlan(pin.version, fam, "official", "real", platform)
    if pin.native_pilot is None:
        raise MockyardError(
            f"Istio {pin.version}'s official images do not run on {platform} and profile "
            f"{profile.name!r} pins no istio.native_pilot",
            hint="use a profile with istio.native_pilot (the packaged `legacy` has one) or "
            "an amd64 machine",
        )
    image = pin.native_pilot.image
    if image.platforms and platform not in image.platforms:
        raise MockyardError(
            f"profile {profile.name!r}: istio.native_pilot.image {image.ref} pins no "
            f"{platform} digest",
            hint="add the platform's manifest digest to istio.native_pilot.image.platforms",
        )
    return IstioPlan(pin.version, fam, "published", "placeholder", platform, image.ref)


def placeholder_manifests(family: Family, version: str) -> list[dict[str, Any]]:
    """A Deployment and Service with the gateway chart's names and labels: the Gateway's
    selector matches a running pod, so istiod and Argo behave as with the real gateway. Any
    request to it gets a 503 that says why (python from the probe image, which every cluster
    declares)."""
    labels = dict(family.gateway_labels)
    name = family.gateway_deployment
    script = (
        "import http.server as h\n"
        "class R(h.BaseHTTPRequestHandler):\n"
        "    def _a(self):\n"
        "        b = b'mockyard: Istio " + version + " ingress gateway placeholder (arm64): "
        "ingress traffic is not proxied in this lane\\n'\n"
        "        self.send_response(503)\n"
        "        self.send_header('x-mockyard-placeholder', 'istio-ingressgateway')\n"
        "        self.send_header('content-length', str(len(b)))\n"
        "        self.end_headers()\n"
        "        self.wfile.write(b)\n"
        "    do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = _a\n"
        "    def log_message(self, *a): pass\n"
        "h.ThreadingHTTPServer(('', 8080), R).serve_forever()\n"
    )
    return [
        {"apiVersion": "apps/v1", "kind": "Deployment",
         "metadata": {"name": name, "namespace": GATEWAY_NAMESPACE, "labels": {
             **labels, "app.kubernetes.io/managed-by": "mockyard",
             "mockyard.io/placeholder": "istio-ingressgateway"}},
         "spec": {"replicas": 1, "selector": {"matchLabels": labels},
                  "template": {
                      "metadata": {"labels": labels,
                                   "annotations": {"sidecar.istio.io/inject": "false"}},
                      "spec": {"terminationGracePeriodSeconds": 1, "containers": [{
                          "name": "gateway-placeholder", "image": PROBE_IMAGE,
                          "imagePullPolicy": "IfNotPresent",
                          "command": ["python3", "-u", "-c", script],
                          "ports": [{"containerPort": 8080, "name": "http2"}],
                          "readinessProbe": {"tcpSocket": {"port": 8080},
                                             "periodSeconds": 2},
                          "resources": {"requests": {"cpu": "5m", "memory": "16Mi"}}}]}}}},
        {"apiVersion": "v1", "kind": "Service",
         "metadata": {"name": name, "namespace": GATEWAY_NAMESPACE, "labels": {
             **labels, "app.kubernetes.io/managed-by": "mockyard"}},
         "spec": {"type": "ClusterIP", "selector": labels,
                  "ports": [{"name": "http2", "port": 80, "targetPort": 8080}]}},
    ]


def gateway_manifest(family: Family = MODERN) -> dict[str, Any]:
    return {
        "apiVersion": family.networking_api,
        "kind": "Gateway",
        "metadata": {"name": GATEWAY_NAME, "namespace": GATEWAY_NAMESPACE},
        "spec": {
            "selector": family.selector,
            "servers": [
                {"port": {"number": 80, "name": "http", "protocol": "HTTP"}, "hosts": ["*"]}
            ],
        },
    }


_EXTRACT_LOCK = threading.Lock()
"""Clusters are provisioned one thread each: two legacy targets on a cold cache would extract
into the same folder at once, and helm could read a half-written chart."""


def extract_charts(archive: Path, dest: Path, paths: Mapping[str, str]) -> dict[str, Path]:
    """Unpack the chart folders `paths` (relative to the archive's single top folder) from a
    release archive into `dest` (once; a marker file records completion; one thread at a
    time)."""
    with _EXTRACT_LOCK:
        return _extract_charts(archive, dest, paths)


def _extract_charts(archive: Path, dest: Path, paths: Mapping[str, str]) -> dict[str, Path]:
    marker = dest / ".mockyard-charts"
    out = {chart: dest / rel for chart, rel in paths.items()}
    if marker.is_file() and all((p / "Chart.yaml").is_file() for p in out.values()):
        return out
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    with tarfile.open(archive, "r:*") as tf:
        members = []
        for m in tf:
            parts = m.name.split("/", 1)
            if len(parts) < 2:
                continue
            rel = parts[1]
            if not any(rel == p or rel.startswith(p + "/") for p in paths.values()):
                continue
            if not (m.isfile() or m.isdir()):
                raise MockyardError(f"{archive.name}: chart member {m.name} is not a regular "
                                    "file or folder")
            target = (dest / rel).resolve()
            if root not in target.parents:
                raise MockyardError(f"{archive.name}: unsafe chart path {m.name}")
            m.name = rel
            members.append(m)
        if hasattr(tarfile, "data_filter"):
            tf.extractall(dest, members=members, filter="data")
        else:  # pragma: no cover - members validated above
            tf.extractall(dest, members=members)  # noqa: S202
    missing = [c for c, p in out.items() if not (p / "Chart.yaml").is_file()]
    if missing:
        raise MockyardError(f"{archive.name} has no chart(s) {', '.join(missing)} at "
                            f"{', '.join(paths[c] for c in missing)}")
    marker.write_text("ok\n")
    return out


class Istio:
    name = "istio"
    after: tuple[str, ...] = ()

    def _pin(self, profile: Profile) -> IstioPin:
        pin = _istio_pin(profile)
        fam = family_for(pin.version)
        missing = sorted({k for k in fam.chart_artifacts.values() if k not in pin.artifacts})
        if missing:
            raise MockyardError(
                f"profile {profile.name!r} pins no istio artifact(s) {', '.join(missing)} for "
                f"the Istio {fam.name} chart family",
                hint="see the packaged profiles for the expected `istio.artifacts` keys",
            )
        return pin

    def check(self, profile: Profile) -> None:
        self._pin(profile)

    def plan(self, profile: Profile, platform: str) -> IstioPlan:
        self._pin(profile)
        return plan(profile, platform)

    def images(self, profile: Profile, platform: str | None = None) -> list[str]:
        """Images the nodes need. Without a platform: the official images (what amd64 runs).
        Elsewhere the published pilot (the placeholder gateway runs the probe image)."""
        pin = self._pin(profile)
        if platform is None:
            return list(pin.images)
        p = self.plan(profile, platform)
        if p.pilot == "official":
            return list(pin.images)
        return [p.pilot_image] if p.pilot_image else []

    def image_platforms(self, profile: Profile) -> dict[str, dict[str, str]]:
        """Tagged image -> the platform manifest digests the profile pins (verified on fetch)."""
        pin = self._pin(profile)
        image = pin.native_pilot.image if pin.native_pilot else None
        return {image.tagged: dict(image.platforms)} if image and image.platforms else {}

    def artifacts(self, profile: Profile, platform: str | None = None) -> dict[str, Artifact]:
        pin = self._pin(profile)
        fam = family_for(pin.version)
        return {k: pin.artifacts[k] for k in dict.fromkeys(fam.chart_artifacts.values())}

    def charts(self, profile: Profile, ctx: ComponentContext) -> dict[str, str]:
        pin = self._pin(profile)
        fam = family_for(pin.version)
        files = {k: ctx.artifact(a, f"istio {pin.version} {k}")
                 for k, a in self.artifacts(profile).items()}
        if not fam.chart_paths:
            return {c: str(files[fam.chart_artifacts[c]]) for c in CHARTS}
        out: dict[str, str] = {}
        for key in dict.fromkeys(fam.chart_artifacts.values()):
            art = pin.artifacts[key]
            paths = {c: fam.chart_paths[c] for c in CHARTS if fam.chart_artifacts[c] == key}
            dest = ctx.cache_dir / "artifacts" / f"{art.sha256[:12]}-istio-{pin.version}-charts"
            out.update({c: str(p) for c, p in extract_charts(files[key], dest, paths).items()})
        return out

    def _helm(
        self,
        cluster: ClusterHandle,
        ctx: ComponentContext,
        release: str,
        chart: str,
        namespace: str,
        values: Mapping[str, str],
    ) -> None:
        args = [
            ctx.helm,
            "upgrade",
            "--install",
            release,
            chart,
            "--namespace",
            namespace,
            "--create-namespace",
            "--kubeconfig",
            str(cluster.kubeconfig),
        ]
        for k, v in values.items():
            args += ["--set", f"{k}={v}"]
        with timing.span("helm", cluster=cluster.key, release=release):
            ctx.runner.run(args, env=ctx.helm_env(), timeout=600)

    def _plan(self, cluster: ClusterHandle, ctx: ComponentContext) -> IstioPlan:
        if not ctx.platform:
            raise MockyardError("the Istio component needs the node platform in its context")
        return self.plan(cluster.profile, ctx.platform)

    @staticmethod
    def pilot_image(p: IstioPlan) -> str | None:
        """The `pilot.image` value: none (official images), else the published image's tag
        (pods reference declared images by tag)."""
        return p.pilot_image.split("@", 1)[0] if p.pilot_image else None

    def install(self, cluster: ClusterHandle, ctx: ComponentContext) -> None:
        p = self._plan(cluster, ctx)
        fam = p.family
        pilot_image = self.pilot_image(p)
        with timing.span("charts", cluster=cluster.key):
            charts = self.charts(cluster.profile, ctx)
        k = cluster.kubectl
        tuning = bool(ctx.options.get(TUNING_OPTION, True))
        self._helm(cluster, ctx, "istio-base", charts["base"], SYSTEM_NAMESPACE, fam.base_values)
        self._helm(cluster, ctx, "istiod", charts["istiod"], SYSTEM_NAMESPACE,
                   fam.istiod(pilot_image, tuning=tuning))
        with timing.span("istiod rollout", cluster=cluster.key):
            k.rollout_status("deployment/istiod", namespace=SYSTEM_NAMESPACE, timeout=300)
        if p.gateway == "real":
            self._helm(cluster, ctx, GATEWAY_RELEASE, charts["gateway"], GATEWAY_NAMESPACE,
                       fam.gateway(p.version, tuning=tuning))
        else:
            k.apply(namespace_manifest(GATEWAY_NAMESPACE))
            k.apply(placeholder_manifests(fam, p.version))
        # istiod's validation webhook may lag its Deployment; retry until it accepts.
        with timing.span("gateway accepted", cluster=cluster.key):
            wait_until(
                lambda: k.apply(gateway_manifest(fam)),
                timeout=120,
                interval=2.0,
                what="Istio Gateway accepted by istiod",
            )

    def wait_ready(self, cluster: ClusterHandle, ctx: ComponentContext) -> None:
        p = self._plan(cluster, ctx)
        cluster.kubectl.rollout_status(
            f"deployment/{p.family.gateway_deployment}", namespace=GATEWAY_NAMESPACE,
            timeout=300
        )
