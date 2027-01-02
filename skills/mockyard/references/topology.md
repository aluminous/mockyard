# Topology file (`mockyard.yaml`)

A topology file declares one Mockyard environment: its Kind clusters, how workloads in the hub
reach the other clusters' APIs, and which hub services the other clusters can call. The CLI reads
`./mockyard.yaml` unless you pass `-f <file>`. Examples are in
`examples/topologies/` (Mockyard repository: `examples/topologies/`).

## Example

A hub and two targets, with a kubeconfig Secret for the hub, an exposed hub service, pinned
images, a target setup file and project mocks. Every key is described under [Keys](#keys).

```yaml
schema: 1
name: demo                      # environment name (DNS label)
runtime: {provider: podman}     # podman (default) | docker
clusters:
  hub:      {profile: modern, roles: [hub]}
  target-a: {profile: modern, roles: [target]}
  target-b: {profile: modern, roles: [target]}
kubeconfigs:
  - namespace: app
    secret: target-kubeconfig
    key: config                 # default: config
    contexts: {target-a: target-a, target-b: target-b}   # context name -> cluster key
    current_context: target-a   # default: the first context
expose:
  - name: release-api
    namespace: app
    service: release-api
    port: 8080
    node_port: 30080
    hostnames: [release-api.corp.test]
images:                         # every image a pod uses (pinned, or local: built here)
  - docker.io/library/python:3.12-alpine
  - {ref: registry.k8s.io/kubectl:v1.31.14, roles: [hub]}
target_setup:                   # applied to every target after its components are ready
  - setup/rollouts-notifications.yaml
mounts:
  mocks: mocks                  # optional; relative to this file
```

Unknown keys are errors. Every validation problem is reported with its key, for example
`clusters.hub.colour: unknown key` or `expose.0.node_port: Input should be greater than or equal
to 30000`. `mockyard topology check` reports every problem without a machine
([Checking a topology](#checking-a-topology)).

## Checking a topology

```sh
mockyard topology check [-f mockyard.yaml] [--json]
```

It validates everything `up` checks before it touches the machine and prints what the topology
declares. Exit 0 when the topology is valid, 1 with one line per problem:
`error: <key>: <what is wrong>; fix: <what to do>`. With `--json`:
`{"ok", "file", "problems": [{"key", "message", "fix"}], "summary": {...}}`.

| Checked | Example problem |
|---|---|
| keys, types, values, the cross-references between sections | `kubeconfigs[0].contexts.prod: unknown cluster 'target-c'`, `images.refs[2]: local image app:dev is limited to roles ['hub'], but no cluster matches` |
| folders and files it names (all of them, not only the first) | `mounts.mocks: directory not found: ...`, `hub_setup[0].path: file not found: ...` |
| profiles and components | `clusters.west.profile: profile 'legacyy': no packaged profile ...`, `clusters.target-a.components: unknown component 'linkerd'`, a component the profile pins no version of |
| the emulator config folder | a file Mockyard generates from the topology (`spinnaker/accounts.yaml` with `spinnaker:`), an invalid `ghes.yaml` |
| `emulators.expose_to_targets` | `unknown component or mock 'ledgr' (known: mocks, ledger)`; `ghes` without `ghes.yaml` |
| each mock's `mock.yaml` under `mounts.mocks` | `mounts.mocks: mock billing: proxy target 'x' must be an absolute http:// or https:// URL` |
| `${...}` in `target_setup` and `hub_setup` (rendered for every cluster), and that every document is a Kubernetes object | `target_setup[0]: setup/notify.yaml:4: unknown variable ${expose.sink.url}` with the known variables |
| hostnames | an `expose` hostname a mock or emulator already answers |
| `kubeconfigs` service accounts and RBAC | `kubeconfigs.0.rbac: give either ... not both or neither` (inline `rules` or a `role`), `rbac` without `service_account`, a `Role` without `namespaces` |
| `hub_setup` against `target_setup` and `app` | `hub_setup[0]: Secret reader/creds is in namespace 'reader', which only target_setup creates (rbac.yaml): ...`, `app.port: Service promoter/promoter (hub_setup[0]) has no port 8080 (its ports: 80)` |

The summary lists the clusters (profile, roles, components), the kube contexts with their
clusters, the exposed hub services with their hostnames and node ports, what targets can reach
(`expose_to_targets` and the hostnames it gives them), the mocks folder, local and pinned
images, Spinnaker accounts, Jenkins and the app: compare it with what you were asked for.

It does not check the machine: Podman or Docker, kubectl, helm, memory, network access and
whether local images exist in the runtime's store are `mockyard doctor`'s, which runs the same
topology check first. It creates nothing in the workspace.

## Minimal topologies

The smallest useful files; add sections from "Keys" below. One cluster that is both hub and
target, with the emulators and project mocks (the fast loop):

```yaml
schema: 1
name: myapp
clusters:
  main: {profile: modern, roles: [hub, target]}
mounts:
  mocks: mocks              # folder with mocks/<name>/mock.yaml; must exist
emulators:
  config: mockyard-config   # folder with ghes.yaml and spinnaker/ (may start empty); must exist
```

A hub plus two targets (Argo Rollouts and Istio in each target), the same otherwise:

```yaml
schema: 1
name: myapp
clusters:
  hub:      {profile: modern, roles: [hub]}
  target-a: {profile: modern, roles: [target]}
  target-b: {profile: modern, roles: [target]}
mounts:
  mocks: mocks
emulators:
  config: mockyard-config
```

## Keys

| Key | Meaning |
|---|---|
| `schema` | Must be `1`. |
| `name` | Environment name. Lowercase letters, digits and `-`, starting with a letter. |
| `runtime.provider` | `podman` or `docker`. |
| `runtime.cgroup_driver` | `systemd` (default: Kind's own configuration, nothing added) or `cgroupfs`: kubelet and containerd in every node manage cgroups without systemd. Use `cgroupfs` on a runtime whose containers cannot use systemd cgroups, such as a gVisor-based sandbox; the symptom there is that `kubeadm init` times out after about 4 minutes waiting for the kubelet. Changing it needs `down` then `up`. Clusters below Kubernetes 1.24 (`legacy`) use cgroupfs either way. |
| `clusters.<key>.profile` | A packaged profile name (`modern`) or a path to a profile YAML file. |
| `clusters.<key>.roles` | Non-empty list of `hub` and/or `target`. Exactly one cluster is the hub. |
| `clusters.<key>.pod_subnet`, `service_subnet` | Optional overrides of the default subnets. |
| `clusters.<key>.components` | Optional list replacing the role defaults (see Components). |
| `kubeconfigs[]` | Kubeconfig Secrets created in the hub, cluster-admin or as a ServiceAccount with the RBAC you give, optionally also as token/CA/server files (see Kubeconfigs for the hub). |
| `expose[]` | Hub Services reachable from the other clusters (see below). |
| `mounts.mocks` | Consumer folder mounted read-only into the hub node. |
| `images` | Every image a pod uses: a list (shorthand) or `{source: runtime\|curl-oci, refs: [...]}`; each entry is a string or `{ref, clusters, roles, local}` (see Images and the registry proxy). |
| `emulators` | The emulator Pod in the hub: `{enabled: true, config: <folder>, expose_to_targets: [...], node_port_base: 30300}` (see Emulators). |
| `jenkins` | The real Jenkins in the hub: `{enabled: true, hostnames: [...], executors: 2, heap: 768m, memory_limit: 2Gi, labels: [...], plugins: [...], plugins_file, config, secrets, env, security}` (see Jenkins). |
| `hub_setup[]` | The application under test, applied in the hub once the emulators are healthy: a manifest path, or `{configmap: {name, namespace, files: {key: path}}}` (see Hub setup). |
| `spinnaker` | The Spinnaker emulator's Kubernetes accounts: `{accounts: {<account>: <cluster key>}, secret: spinnaker-kubeconfig}` (see Spinnaker accounts); `client_certs: [{user, roles, namespace, secret}]`: Gate x509 client certificates as hub Secrets (docs/spinnaker.md, "Authentication and authorization"). |
| `app` | The application under test for `yard.app`: `{name, namespace, service, port, health: /healthz, reset: <path>, reset_quiet: 2}` (see The application under test). |
| `reset_hook` | Project Python that resets the application's own state (database, caches) on every `yard` reset: `<file>.py:<function>` relative to this file, or `{path, function: reset, timeout: 60}` (see The application under test). |
| `target_setup[]` | Manifest files applied to every target cluster, rendered per cluster (see below). |
| `istio.harness_tuning` | `true` (default): Mockyard's Istio value overrides (see Istio harness tuning); `false`: the charts' defaults. |
| `rollouts.time_scale` | `0 < x <= 1`, default `1` (untouched): `yard` runs timed Rollout pauses, AnalysisRun intervals and scale-down delays at `x` times their duration, without changing the manifests (docs/testing.md, "Time scale"); overridable per test. Not part of the shape hash. |
| `egress` | `{mode: report \| block \| off, allow: [hostnames or CIDRs], fail_tests: false}`: traffic from the clusters to outside the environment (default `report`; see Egress). |
| `tls.ca` | `{cert: <file>, key: <file>}`: your own CA for HTTPS to the emulators instead of the one Mockyard creates (see HTTPS (`tls`)). Not part of the shape hash. |

**Single-cluster mode:** give one cluster the roles `[hub, target]` and map every context name to
it (`contexts: {target-a: main, target-b: main}`). Everything else works the same way; see
`examples/topologies/single-cluster.yaml`.

## Names

| Object | Name |
|---|---|
| Kind cluster | `my-<env>-<cluster>` |
| Node container (also its DNS name on the runtime network) | `my-<env>-<cluster>-control-plane` |
| Runtime network | `mockyard-<env>` |
| Registry proxy container (its DNS name on the network) | `my-<env>-registry` |

The node name must be a DNS label (at most 63 characters), so `<env>` plus `<cluster>` may be at
most 45 characters. Clusters are found through their node containers' Kind labels and the
environment's network, never through `kind get clusters` (broken under Podman 5.8).

## Subnets

Each cluster gets distinct pod and service subnets from its position `i` in `clusters`
(0-based): pod `10.<100+10i>.0.0/16`, service `10.<101+10i>.0.0/16`. The first cluster gets
10.100/10.101, the second 10.110/10.111, the third 10.120/10.121, up to 16 clusters. Either value
can be overridden per cluster; all subnets must be disjoint. Reordering clusters changes their
subnets, which counts as a topology change (see "Changing a topology").

## Profiles

A profile pins versions only. Packaged: `modern` (Kind 0.31.0, Kubernetes 1.31.14, Argo Rollouts
1.8.3, Istio 1.25.5) and `legacy` (Kind 0.17.0, Kubernetes 1.21.14, Argo Rollouts 1.4.1, Istio
1.10.6; docs/legacy.md). Clusters of one topology may use different profiles (mixed versions).

```yaml
schema: 1
name: modern
kind:
  version: 0.31.0
  sha256: {darwin-arm64: <hex>, darwin-amd64: <hex>, linux-amd64: <hex>, linux-arm64: <hex>}
node_image: kindest/node:v1.31.14@sha256:...
argo_rollouts:
  version: 1.8.3
  artifacts:
    install: {url: https://github.com/argoproj/argo-rollouts/releases/download/v1.8.3/install.yaml, sha256: ...}
    notifications: {url: .../notifications-install.yaml, sha256: ...}
  images: [quay.io/argoproj/argo-rollouts:v1.8.3]
istio:
  version: 1.25.5
  artifacts:
    base: {url: https://blob.istio.io/istio-release/charts/base-1.25.5.tgz, sha256: ...}
    istiod: {url: .../istiod-1.25.5.tgz, sha256: ...}
    gateway: {url: .../gateway-1.25.5.tgz, sha256: ...}
  images: [docker.io/istio/pilot:1.25.5, docker.io/istio/proxyv2:1.25.5]
```

The legacy profile's `istio` block differs: no Helm repository carries 1.10, so it pins the
release archive (`artifacts.release`, whose `manifests/charts/` hold the three charts), and
`native_pilot.image` pins the pilot image arm64 nodes run (`ref`: `name:tag@sha256:<index
digest>`; `platforms`: the arm64 manifest digest, checked on every fetch; docs/legacy.md). The
official 1.10 images are listed under `images` and used on amd64 nodes.

The Kind binary is kept at `<workspace>/.tools/bin/kind-v<version>`, artifacts under
`<workspace>/.tools/cache/artifacts/`. Both come out of the fetch cache (`.tools/cache`, or
`$MOCKYARD_CACHE`): `up` prefetches everything the topology needs through the fetcher
(system curl, checksum-verified) before it creates anything, or offline checks it is there
(docs/offline.md).
Clusters may use different profiles (and so different Kind binaries).

The legacy profile needs rootful Podman or Docker: Kind 0.17 refuses
Kubernetes 1.21 on rootless Podman. Its CoreDNS (1.8) predates `rewrite ... answer auto`, so
Mockyard writes the equivalent regex form there (chosen from the CoreDNS image version, per
cluster, so a mixed topology gets both forms). Everything about the legacy lane, including
what is real and what is substituted on arm64: docs/legacy.md.

## Components

After a cluster is Ready, Mockyard installs its components in dependency order. Defaults by role:
targets get `istio` and `argo-rollouts`; the hub gets none yet. `components: [...]` on a cluster
replaces the defaults (`[]` for none). A component the cluster's profile cannot provide is
refused before anything is created (for example `istio` with a profile that pins an Istio
version Mockyard has no chart family for, or Istio 1.10 on arm64 without `native_pilot`).

- **argo-rollouts:** the pinned `install.yaml` and `notifications-install.yaml`, applied
  server-side to namespace `argo-rollouts` in three steps: everything but the controller, then
  the notification ConfigMap and Secret (with the `target_setup` versions of them, rendered for
  the cluster, in place of upstream's), then the controller Deployment, so it starts with its
  final notification configuration. In memory, the controller's readiness probe is asked after
  1 s and every second (upstream: 10 s, then every 5 s); the probe itself is unchanged.
- **istio:** the pinned `base`, `istiod` and `gateway` charts, installed with `helm` from PATH
  (Helm state kept under `.tools/cache/helm/`), with the values of the version's family
  (1.22+, or 1.10: different chart layout, value names, gateway labels and served
  `networking.istio.io` versions; docs/legacy.md). Istio stays pristine: no namespace is labelled
  for injection and no harness workload joins the mesh. The only harness resources are a
  ClusterIP ingress gateway (`istio-ingress/istio-ingress`; on 1.10
  `istio-ingress/istio-ingressgateway`) and Gateway `istio-ingress/mockyard-gateway`, so
  VirtualServices have a real gateway to reference and Argo's Istio traffic routing reconciles
  normally.
  The gateway's injected readiness probe runs every second (`global.proxy.readinessPeriodSeconds:
  1` on istiod; default 15 s, which often made `up` wait 15 s for a gateway already up).
  istiod and the gateway get `CLOUD_PLATFORM=none` (chart values): otherwise the gateway's
  istio-agent looks up `metadata.google.internal` at start, the only egress the reference
  environment produced (docs/offline.md, "Egress"). Istio 1.10 has no such switch (its istiod
  does no platform discovery).
  **Istio 1.10 on arm64 nodes:** the official images are amd64 only, so istiod runs the arm64
  pilot image the profile pins (`istio.native_pilot.image`, a `pilot-discovery` built from the
  exact 1.10.6 source) and the ingress gateway is a selector-compatible placeholder: ingress
  traffic is not proxied there, and `status` warns about it on each such cluster
  (docs/legacy.md).

## Istio harness tuning

Istio is a test subject, so what Mockyard changes in its installation is listed here and can be
switched off. `istio: {harness_tuning: false}` (default `true`) installs the charts with their
own defaults. Always set, because the harness cannot work without them: on 1.10 the
gateway's `global.hub`/`global.tag` (its chart otherwise runs `gcr.io/istio-testing:latest`)
and, on arm64, istiod's `pilot.image` (the arm64 1.10 pilot image, docs/legacy.md). The tuning, applied unless switched off:

| Istio | Chart | Value | Why |
|---|---|---|---|
| 1.22+ | istiod | `pilot.autoscaleEnabled=false` | one istiod, no HorizontalPodAutoscaler |
| 1.22+ | istiod | `pilot.replicaCount=1` | one istiod (the chart's default too; pinned so a chart change cannot add replicas) |
| 1.22+ | istiod | `pilot.resources.requests.cpu=50m` | small requests: the chart defaults are sized for production clusters (default 500m) |
| 1.22+ | istiod | `pilot.resources.requests.memory=256Mi` | small requests: the chart defaults are sized for production clusters (default 2Gi) |
| 1.22+ | istiod | `global.proxy.resources.requests.cpu=10m` | small requests: the chart defaults are sized for production clusters (injected proxies; default 100m) |
| 1.22+ | istiod | `global.proxy.resources.requests.memory=64Mi` | small requests: the chart defaults are sized for production clusters (injected proxies; default 128Mi) |
| 1.22+ | istiod | `pilot.env.CLOUD_PLATFORM=none` | no cloud-platform discovery (GCP metadata server, AWS/Azure IMDS): it is egress (docs/offline.md, "Egress") |
| 1.22+ | istiod | `global.proxy.readinessPeriodSeconds=1` | the gateway's injected readiness probe (the real /healthz/ready of its Envoy) every second instead of every 15 s, which often made `up` wait 15 s for a gateway already up |
| 1.22+ | gateway | `service.type=ClusterIP` | no LoadBalancer Service (Kind has no load balancer; it would stay pending) |
| 1.22+ | gateway | `autoscaling.enabled=false` | no HorizontalPodAutoscaler |
| 1.22+ | gateway | `resources.requests.cpu=10m` | small requests: the chart defaults are sized for production clusters (default 100m) |
| 1.22+ | gateway | `resources.requests.memory=64Mi` | small requests: the chart defaults are sized for production clusters (default 128Mi) |
| 1.22+ | gateway | `env.CLOUD_PLATFORM=none` | the gateway's istio-agent otherwise looks up metadata.google.internal at start (egress) |
| 1.10 | istiod | `pilot.autoscaleEnabled=false` | one istiod, no HorizontalPodAutoscaler |
| 1.10 | istiod | `pilot.replicaCount=1` | one istiod (the chart's default too; pinned so a chart change cannot add replicas) |
| 1.10 | istiod | `pilot.resources.requests.cpu=50m` | small requests: the chart defaults are sized for production clusters (default 500m) |
| 1.10 | istiod | `pilot.resources.requests.memory=256Mi` | small requests: the chart defaults are sized for production clusters (default 2Gi) |
| 1.10 | istiod | `global.proxy.resources.requests.cpu=10m` | small requests: the chart defaults are sized for production clusters (injected proxies; default 100m) |
| 1.10 | istiod | `global.proxy.resources.requests.memory=64Mi` | small requests: the chart defaults are sized for production clusters (injected proxies; default 128Mi) |
| 1.10 | gateway | `gateways.istio-ingressgateway.type=ClusterIP` | no LoadBalancer Service (Kind has no load balancer; it would stay pending) |
| 1.10 | gateway | `gateways.istio-ingressgateway.autoscaleEnabled=false` | no HorizontalPodAutoscaler |
| 1.10 | gateway | `gateways.istio-ingressgateway.resources.requests.cpu=10m` | small requests: the chart defaults are sized for production clusters |
| 1.10 | gateway | `gateways.istio-ingressgateway.resources.requests.memory=64Mi` | small requests: the chart defaults are sized for production clusters |

With `harness_tuning: false`, `up` still works but is slower (the gateway's readiness probe runs
every 15 s, so `up` often waits 15 s per target) and requests more memory (istiod asks for
2 GiB and 500m CPU per cluster: count that against `mockyard doctor`'s budget), the gateway
Service is a pending `LoadBalancer`, and the egress report (`status`, `yard.cluster(...)
.egress_attempts()`) shows the gateway's istio-agent looking up `metadata.google.internal` at
start (in `egress: {mode: block}` that lookup fails at once and the gateway still starts). The
setting is part of the shape hash: changing it needs `down` and `up`.

## Images and the registry proxy

Every image a pod runs must be declared under `images:`. Two kinds of entries:

```yaml
images:
  - docker.io/library/python:3.12-alpine                    # pinned (the shorthand)
  - {ref: registry.k8s.io/kubectl:v1.31.14, roles: [hub]}    # pinned, hub only
  - {ref: localhost/app:dev, local: true}                    # local: the name you build
  - {ref: registry.corp.example/team/app:1.2.3, local: localhost/app:dev}  # local, renamed
```

| Key | Meaning |
|---|---|
| `ref` | The reference the pods use, with a tag (a digest may follow on a pinned image). |
| `clusters`, `roles` | Limit the entry to these cluster keys and/or roles (default: every cluster): the registry proxy serves it only to their nodes. |
| `local` | Absent or `false`: a **pinned** image. `true`: a **local** image, `ref` is also its name in the host runtime's image store. A string: a local image built under that name (for example `localhost/app:dev`) and served to the pods as `ref`, so manifests can keep a production registry name. |

**Pinned images** are fetched into the fetch cache (`mockyard.fetch`'s curl-based registry
client and content-addressed cache, docs/fetch.md) before anything is created, locked, bundled,
and served to the nodes by the registry proxy (below). With a lock (`<topology>.lock.yaml`,
docs/offline.md) image tags are fetched by their locked digests and never asked of a
registry; without one, `up` resolves each tag once per run. `images.source` only decides how
the Kind node image reaches the host runtime: `curl-oci` (the default when the system curl
exists; always used offline) loads it from the cache, `runtime` has the runtime pull it by its
pinned digest.

**Local images** are whatever the host runtime's store holds under the local name right now
(`podman build -t localhost/app:dev .`). They are never locked, fetched or bundled: the
registry proxy exports them from the store when a node asks. `up` refuses to
start when a declared local image is not in the store:
`images.refs[1]: local image localhost/app:dev is not in the podman image store` with
`hint: build it first: `podman build -t localhost/app:dev <context>``. A local entry whose
`clusters`/`roles` match no cluster is an error. The developer loop:
[`mockyard docs workflows/local-image`](workflows/local-image.md).

### The registry proxy

Each environment runs one registry proxy, container `my-<env>-registry` on the environment's
network (no published port), started by `up` before the clusters and removed by `down`. It
is a read-only OCI registry (standard-library Python, `python -m mockyard.registry_proxy`)
that every node uses as the mirror for every registry. It serves:

* **pinned images** straight from the fetch cache, mounted read-only (no copies): a tag
  resolves to the digest the lock (or, without a lock, the cache's last resolution) names, and
  only the declared images and the blobs they reference are served. The derived images (the
  emulator image, Jenkins) are built into the same cache under their tags and served the same
  way, to the hub. An image only some clusters run (a component's, or an `images:` entry with
  `clusters`/`roles`) is served only to their nodes; another node asking for it is refused
  like an undeclared image (`declared for <nodes> only`);
* **local images** from the host runtime's store, through the runtime API socket (mounted only
  when the topology declares local images): one inspect per manifest request (about 2 ms),
  and an export plus conversion only for a new image ID (about 1 s per 300 MB; layers stay
  uncompressed, so the digest only depends on the content). Converted images are kept in
  `.mockyard/<env>/registry/store/`; per local name the three most recent builds are kept and
  every other blob is deleted after each export;
* **nothing else**: any other request is answered 404 at once (containerd does not fall back
  to the real registry, below) and recorded with its registry, repository, reference and node.

Nothing can be pushed to it. A test whose pipeline or application pushes an image runs a registry
of its own in the hub: [`mockyard docs workflows/push-registry`](workflows/push-registry.md).

The proxy runs from the pinned Python base image (`python:3.12-slim-bookworm`, the emulator
image's base), loaded into the runtime from the fetch cache under the local tag
`localhost/mockyard/library-python:3.12-slim-bookworm` with its digest checked (nothing is
pulled; offline and from a bundle it is in the cache like every other inventory image). Its
code is copied into `.mockyard/<env>/registry/code/` and mounted read-only, so a new Mockyard
version restarts the proxy (at the next `up` or `wire`) without building an image. The only
connection it opens is the runtime API socket; every other connection attempt would be
recorded (`outbound-connect`).

**Security.** The runtime API socket is root on the runtime host (inside the Podman machine
on macOS): anything that took over the proxy could control every container there. It is
therefore mounted only when local images are declared, the proxy only issues the two read
calls it needs (image inspect and export), and it listens only on the environment's network.
On Podman the container needs `--security-opt label=disable` for the socket (SELinux on the
Podman machine denies the connect otherwise); without local images it runs with the default
labels. Docker uses the socket `/var/run/docker.sock`. Docker 29 with the containerd image
store (an lwm machine on macOS arm64) is tested; the classic image store is not.

### Node configuration

Every node mounts `.mockyard/<env>/registry/certs.d` read-only at `/etc/containerd/certs.d`.
Each directory there holds the same `hosts.toml`:

```toml
server = "http://my-<env>-registry:5000"
[host."http://my-<env>-registry:5000"]
  capabilities = ["pull", "resolve"]
```

`server` pointing at the proxy is what stops a 404 from falling back to the real registry;
the `[host]` table is required by containerd 1.6. Plain HTTP needs no CA.

| | modern (Kind 0.31, containerd 2.2) | legacy (Kind 0.17, containerd 1.6.9) |
|---|---|---|
| Which registries | `_default/hosts.toml` covers every host | `_default` is ignored: one directory per registry host: the hosts of every inventory image, of the declared local images, and `docker.io`, `quay.io`, `ghcr.io`, `gcr.io`, `registry.k8s.io`, `k8s.gcr.io`, `public.ecr.aws`, `mcr.microsoft.com`, `registry.gitlab.com`, `nvcr.io`, `localhost` |
| containerd config | Kind's default already reads `/etc/containerd/certs.d` | at create time, `config_path = "/etc/containerd/certs.d"` is merged in and the node image's `registry.mirrors` block is removed (RFC 6902), because 1.6 rejects both together |
| Restart | none: `hosts.toml` is read on every pull, new directories included | none |

Both kinds get the same directories (`_default` plus the per-host ones). After the nodes are
Ready, and again on every `up`, each node pulls `<host>/mockyard-canary:<token>` for every
configured host; `up` fails if the proxy did not see one of them:
`registry canary: these nodes did not ask the registry proxy for these registry hosts, so
their pulls would bypass it (and reach the real registry): ...`.

**Nodes pull only from the proxy**, which only answers from the cache and the local
store. On the modern profile no request can
reach a real registry. On the legacy profile a reference to a registry host that has no
directory would still go upstream (containerd 1.6 has no catch-all); the canary checks the
configured hosts, and that remaining case is caught by the egress rules: reported as an
attempt from the node in `report` mode, reset in `block` mode (docs/offline.md, "Egress").
The images baked into the node image (kube components, kindnetd, CoreDNS, pause) are not in
the fetch cache; the kubelet never garbage-collects images in use, so they are not pulled.

### Pulls and the `images` check

A node pulls each image when the first pod that needs it starts, through the proxy: no image
is loaded into the nodes beforehand. Pull policies are left as the manifests say:
`IfNotPresent` (the default for a tag) pulls once per node, `Always` (Argo Rollouts' upstream
manifest, Istio's sidecar injection template) asks the proxy for the manifest at every
container start. Pods may reference an image by tag or by digest. A rebuilt local image under
the same tag reaches running pods with `mockyard reload` (below).

The Kind node image is loaded into the runtime once and checked against its pinned digest: the
runtime must report the archive's platform manifest digest, or an image ID equal to its config
digest (Podman 6.2 writes its own manifest on `load`, so only the image ID matches there). It is
tagged `localhost/mockyard/kindest-node:<tag>`, and Kind is given that tag. Loading puts back
any tag the archive carries that already named another image in your runtime store (your own
`podman pull` of the same tag keeps pointing at your image); the same holds for the proxy's
image.

**The node image's layer blobs.** containerd keeps every image twice: the layer blobs in its
content store and the unpacked snapshots containers run from; Kind nodes keep `/var`
(containerd's store) in a Podman volume, so both copies cost VM disk. Right after the nodes are
Ready, Mockyard deletes the layer blobs of the images baked into the node image (kube
components, kindnetd, CoreDNS, pause; about 414 MB per node, docs/poc-findings/registry-proxy.md)
with `ctr content rm` of the digests that manifests name in their
`containerd.io/gc.ref.content.l.*` labels; manifests and configs stay, and the config's GC label
keeps the snapshots. Images pulled later keep no layer blobs: Kind's containerd config discards
them once unpacked (`discard_unpacked_layers = true`).
The layers of a baked image that no container has run yet (its config has no
`containerd.io/gc.ref.snapshot.*` label: it is not unpacked) are kept, because containerd
unpacks it from them on first use. On both profiles that is only Kind's
`docker.io/kindest/local-path-helper`, which the `standard` StorageClass's provisioner runs
when the first PersistentVolumeClaim is provisioned (2.9 MB kept on modern, 2.7 MB on legacy;
`up` logs it). Without them no PVC could ever bind (`error unpacking image: ... content digest
sha256:...: not found`, then `ProvisioningFailed ... create process timeout`).

`status` checks per cluster:

* `disk`: free space of the node's `/var` (images, pod storage, Jenkins home; inside the
  container VM on macOS), from one `df` in the node: `WARN` below 2 GiB, `FAIL` at 1 GiB on
  the hub with Jenkins (Jenkins takes its nodes offline there), else at 512 MiB, and on a
  `DiskPressure` node condition. `disk (host)`, once per host filesystem, covers
  `.mockyard/<env>` and the fetch cache (`WARN` below 2 GiB, `FAIL` at 512 MiB). A reading
  that cannot be taken is a `WARN` that says so. A failing disk check replaces the other
  next-step hints: a full disk is the likely cause of the rest. `doctor` reports
  `disk (host)` and `disk (runtime)` (where the containers run), the latter also counting the
  about 1.3 GiB per cluster an `up` will take;
* `dev <namespace>/<name>`, only while a Deployment is taken over by `mockyard dev`
  (docs/dev-bridge.md): `WARN` while it is served from this machine (the environment depends on
  it; status stays healthy), `FAIL` with `stale: run `mockyard dev <name> -n <ns> --stop`` when
  the `mockyard dev` that took it over is gone. `up` and `wire` restore stale takeovers first;
* `registry`: the proxy container runs and the node reaches it (`registry proxy
  my-<env>-registry is missing: no pod can pull an image; run `mockyard up` to restart it`);
* `images`: the proxy's refused requests from that node, joined with the kubelet's `Failed`
  events and the pods that exist now: `pod <ns>/<name> asked for image <ref>, which is not
  declared: add it under images: in mockyard.yaml`, or, for a declared local image missing from
  the store, `... declared as the local image <name>, which is not in the podman image store:
  build it with `podman build -t <name> <context>``. A request no pod can be found for (a
  `crictl pull`) is reported as `node <node> asked for image ...` for two minutes. The failure
  clears once the pod is gone. `Pulling` events are normal: every image is pulled through
  the proxy.

In tests, `yard.cluster(name).undeclared_images()` returns the same findings, and the `yard`
fixture fails a passing test during which the proxy refused an image (like `egress.fail_tests`).

## Egress

`egress.mode: report` (the default) records every attempt from inside a cluster to reach a
destination outside the environment: names from the CoreDNS query log (by pod and
namespace), and flows without DNS from packet counters in each node. `block` makes those
attempts fail at once (NXDOMAIN, TCP reset) and still records them; `off` installs nothing.
`allow` lists hostnames (each with its subdomains) or CIDRs that are neither reported nor
blocked. In-environment traffic (the cluster domain, the runtime's DNS, other nodes,
NodePorts, exposed hostnames, emulator aliases) is never affected. `status` shows the
attempts per cluster, `yard.cluster(name).egress_attempts()` returns them, and the report is
projected into the state folder as `clusters/<cluster>/egress`. Changing `egress` needs only
`mockyard wire`. Details: docs/offline.md, "Egress".

## Target setup

`target_setup` files are rendered for each target cluster and applied server-side, after the
cluster's components are ready and again on every `wire` (idempotent). Variables use `${name}`
(Go templates such as Argo notification templates use `{{ }}` and pass through); `$$` is a literal
`$`. An unknown variable is an error naming the file and line, raised before any cluster is
created.

| Variable | Value |
|---|---|
| `${cluster}`, `${cluster_name}`, `${node}` | this cluster's key, Kind name and node DNS name |
| `${hub_cluster}`, `${hub_node}` | the hub's key and node DNS name |
| `${expose.<name>.url}` | `http://<first hostname, else hub node>:<node_port>` |
| `${expose.<name>.host}`, `${expose.<name>.port}` | the parts of that URL |

Because the hub SNATs NodePort traffic, a receiver cannot tell targets apart by source address:
put `${cluster}` in a path or header, as `examples/topologies/setup/rollouts-notifications.yaml`
does. The Argo Rollouts notification ConfigMap and Secret among these files are already in place
when the controller first starts (see Components), so `up` restarts nothing; when a later
`wire` changes their data, the Rollouts controller is restarted so the new configuration is in
effect before `wire` returns.

## Emulators

`emulators:` (on by default once the key is present) deploys one Pod in the hub,
`mockyard-system/emulators` (strategy Recreate), with one container per process of
`mockyard serve` (docs/serve.md): `control` plus every entry of the serve component registry
(`ghes`, `mocks`, `spinnaker`), all from the emulator image that
`mockyard.fetch.recipes` builds from the cache (`localhost/mockyard/emulators:<version>-<hash>`;
a code change gives a new tag, and the next `up` rolls the Pod). A component whose config is
missing (GHES without `ghes.yaml`, Spinnaker without a `spinnaker/` folder or a topology
`spinnaker:` section) is left out and logged. Control gets `--expect` with the deployed
components.

| Pod path | Source |
|---|---|
| `/mockyard/share/config` | host `share/config`, read-only (subPath) |
| `/mockyard/share/state` | host `share/state`, read-write (subPath): what tests read on the host |
| `/mockyard/mocks` | `mounts.mocks`, read-only (an emptyDir without one) |
| `/var/lib/mockyard` | emptyDir: journal and GHES repositories, pod-local on purpose |
| `/mockyard/spinnaker-kube` | `spinnaker` container only: Secret `<spinnaker.secret>`, the accounts kubeconfig (see Spinnaker accounts) |

**Config sync.** `emulators.config` (a folder in the consumer repository, relative to the
topology file) is mirrored into `share/config` by `up`, by `wire` and by `mockyard config push`
(copy changed files, delete removed ones, then bump `share/config/.generation`). The Pod polls the
folder every second; `config push` and `wire` also ask control to reconcile at once (through
the API server's Service proxy, no port-forward). A config an emulator rejects (the entity
`config-status/<component>`) is printed with the emulator's reason and the command exits 1
(`wire` and `up` after applying the rest of the wiring, so the environment is running); the
emulator keeps its
last good config.

**Generated config files.** The mirror adds files Mockyard writes itself; none of them may exist
in the consumer's folder (the sync fails naming the file):

| Generated file (under `share/config`) | From |
|---|---|
| `spinnaker/accounts.yaml` | the topology's `spinnaker:` section (see Spinnaker accounts) |
| `ghes/source-bundles/<owner>/<name>.bundle` | each GHES repository with `source:` in `ghes.yaml`: the locked branches and tags as a git bundle, from the fetch cache (fetched there first when the cache does not hold that lock state; docs/ghes.md "Seeding from a source repository") |

A changed lock state writes a new bundle, which the emulator applies as a new baseline; the
same state copies the same bytes, so nothing changes. `mockyard config export -o <folder>`
writes the same mirror (without Spinnaker's accounts, which name the hub's clusters) into a
folder for `mockyard serve` and the local test backend.

**Services and names.** Each process gets a Service of its own name in `mockyard-system`
(`control`, `ghes`, `mocks`) on port 80 and on its native port (7300-7302). In the hub, CoreDNS
aliases (rewrites in the main `.:53` block, applied with the same restart-and-wait procedure as
the expose rewrites) make these names resolve to those Services:

* GHES: `ghes`, the enterprise hostname from `config/ghes.yaml` (`ghes.acme.test`) and its
  subdomain-isolation names (`api.ghes.acme.test`, `raw.ghes.acme.test` and 19 more;
  docs/ghes.md, "Subdomain isolation");
* mocks: every hostname of every project mock (from each `mock.yaml`, the mock's name first);
  a `host:port` entry also adds that port to the `mocks` Service here and in targets
  (docs/mocks.md, "Ports");
* static hostnames a component declares in the registry (Spinnaker's `spinnaker`, `gate`).

So `git clone http://ghes.acme.test/acme/app.git` and `http://inventory/items` work from any hub
pod. **From targets**, list what they need in `emulators.expose_to_targets` (`ghes`, a component
name, or project mock names). Each becomes a hub NodePort (`node_port_base` + the component's
port offset: GHES 30301, mocks 30302) and, in every target, a selector-less Service
`mockyard-system/<component>` on port 80 whose endpoint is the hub node's NodePort, plus the same
CoreDNS aliases pointing at it. URLs are therefore identical in the hub and in targets, without a
port. (The hub node's IP is recorded at `up`; environments are recreate-only.)

`status` reports `emulators` and `emulator <name>` from control's `/healthz` (through the API
server proxy), plus the NodePort aliases. `up`/`wire` verify every emulator name with 40
consecutive lookups, a TCP connection on port 80 and a TLS handshake on 443 verified with the
environment CA (`tls:<name>:443`) from inside each cluster.

## HTTPS (`tls`)

Every emulator Service (`ghes`, `mocks`, `spinnaker`) also has **port 443**, to the
component's HTTPS port (its native port + 100), and a mock's `hostnames:
['https://host:8443']` opens 8443 on the `mocks` Service the same way. In targets, each
`emulators.expose_to_targets` alias Service gets 443 (and those ports) to a second hub
NodePort, the HTTP one plus 100 (GHES 30401, mocks 30402; `node_port_base` is therefore at
most 32600). The CoreDNS aliases are per hostname, so `https://ghes.acme.test/` and
`https://<mock hostname>/` work wherever `http://` does. `topology check` reports a setup file
that calls `https://<mock hostname>:<port>` on a port the mock does not claim with
`https://`, as it does for plain ports.

The certificates come from one **environment CA**: created by `up`/`wire` in
`.mockyard/<env>/share/ca/` (kept by `down`, deleted by `down --purge`), or yours:

```yaml
tls:
  ca: {cert: certs/test-ca.pem, key: certs/test-ca-key.pem}   # relative to this file
```

A provided CA must be a CA certificate that may sign certificates, not expired, with its
unencrypted EC or RSA key (`topology check` and `doctor` say which of these fails:
`tls.ca: ca.pem is not a CA certificate (basicConstraints CA:TRUE missing)`). The key goes to
the emulator Pod only (Secret `mockyard-system/mockyard-ca`). Applications trust the CA by
mounting **ConfigMap `mockyard-ca`** (`ca.pem`, `ca-bundle.pem`), which `up`/`wire` publish
in every namespace of every cluster; the manifest snippet and the variable per runtime are
in docs/tls.md, "In a cluster". `status` shows it on its `tls ca` line: generated or
provided (with the file), the SHA-256 fingerprint, the ConfigMap, and a warning with
`run mockyard wire` when the emulators serve another CA.

## Jenkins

`jenkins:` (enabled once the key is present; `components: [jenkins]` on the hub is the same with
defaults) deploys the real Jenkins 2.479.1 in the hub, namespace `mockyard-jenkins`
(docs/jenkins.md; the workflow: `mockyard docs workflows/jenkins-project`). Its image is built by
the fetch recipe `jenkins` for the node platform from the effective plugin set (Mockyard's
default set plus `plugins` / `plugins_file`, pinned in the topology's lock) into the fetch cache,
and the hub's node pulls it through the registry proxy. It is installed after the emulators, and
an init container in its pod waits until every emulator hostname resolves, because the JVM
caches failed lookups. Service `mockyard-jenkins/jenkins` (port 80 and 8080) gets CoreDNS aliases
`jenkins` and each `hostnames` entry in the hub; the hub's probe checks connect to them.
`status` reports `jenkins`, `jenkins plugins` (active and failed counts, the project's
additions), with a Jenkins folder or security `jenkins config` (CasC, seeds, security) and,
with agents, `jenkins agents` (each node's state, labels, image and tools).
Like the emulators, Jenkins is re-applied by every `up` and is not part of the shape hash.

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | |
| `hostnames` | `[]` | production-like in-cluster names besides `jenkins`; the first is Jenkins's root URL |
| `executors` | `2`; `0` with `agents` | executors of the built-in node (wins over CasC; tests change it with `yard.jenkins.set_executors`, reset restores it); 0 allowed |
| `heap` | `768m` | JVM `-Xmx` |
| `memory_limit` | `2Gi` | container memory limit (1.5Gi was OOM-killed) |
| `labels` | `[]` | labels of the built-in node, so `node('x')` / `agent { label 'x' }` run there (added to CasC's `labelString`; docs/jenkins.md, Node labels) |
| `plugins` | `[]` | plugins added to Mockyard's default set: `name`, `name:version` or `{name, version}`; resolved by `mockyard lock update -f` into the topology's lock (docs/jenkins.md, Plugins) |
| `plugins_file` | none | a plugin manager `plugins.txt` (`name[:version]` per line), added too |
| `config` | `<emulators.config>/jenkins` if it exists | the project's Jenkins folder: `casc/*.yaml` (Configuration as Code), `jobs/*.groovy` (Job DSL seeds), `secrets/<NAME>` (`${NAME}` in CasC); applied at start, after every reset, and by `wire` / `config push` when a file changed |
| `secrets` | `<config>/secrets` if it exists | a folder of secret files outside the repository (each file is `${NAME}` in CasC) |
| `env` | `{}` | container environment variables (`${NAME}` in CasC); values may use the `hub_setup` variables; `MOCKYARD_*` names and Jenkins's own are reserved |
| `security` | none | `{users: [{name, password, admin, permissions}], anonymous_read}`: Jenkins's own user database, matrix authorization with `matrix-auth` (else logged-in users can do anything); passwords not given and API tokens are generated per environment (docs/jenkins.md, Security) |
| `agents` | `[]` | static inbound agents, each `{name, labels, image, executors: 2, replicas: 1, mode: normal\|exclusive, env, resources}`: `replicas` pods of `image` (declared under `images:` for the hub; any image with `sh` and glibc), each a permanent node `<name>` (or `<name>-1..n`) connected over WebSocket; Java and the agent jar come from the Jenkins image (docs/jenkins.md, Agents) |

Paths are relative to the topology file. `topology check` reports a missing `plugins_file`,
`config` or `secrets` folder, a bad plugin entry and two different pins of one plugin;
`doctor -f` reports whether the topology's lock holds the effective plugin set.

`hub_setup` (and `target_setup`) get `${jenkins.url}` (the root URL), `${jenkins.namespace}`,
`${jenkins.config}` (the folder inside the pod) and `${jenkins.users.<name>.password}` /
`.token` for each `security` user.

Profiles pin `jenkins.version` (`2.479.1`), which must equal `core` in `src/mockyard/fetch/data/jenkins-plugins.yaml` (docs/jenkins.md).

## Hub setup

`hub_setup` deploys the application under test in the hub, after the emulators are healthy, on
every `up` and `wire` (server-side apply; Deployments, StatefulSets and DaemonSets are waited
for). **Order** (every `up` and `wire`): CoreDNS and egress rules, probe pods, the
`kubeconfigs` and `spinnaker` Secrets (with their service accounts in the other clusters),
**`hub_setup`**, exposed Services, emulator aliases in the targets, **`target_setup`**, the
`rbac.role` check, verification. So on a cluster that is both hub and target, `hub_setup` runs
first: an object of it in a namespace that only `target_setup` creates would fail (`namespaces
"<ns>" not found`); `topology check` and `up` refuse that before anything is created
(`hub_setup[0]: Secret <ns>/<name> is in namespace '<ns>', which only target_setup creates
...`): put the Namespace into `hub_setup` too (applying it twice is harmless). They also refuse
an `app.port` that the app's Service in `hub_setup` does not have. Manifest files are rendered with the target_setup variables (for the hub) plus:

| Variable | Value |
|---|---|
| `${emulators.image}` | the emulator image tag (run `python -m mockyard.standin` from it) |
| `${emulators.namespace}` | `mockyard-system` |
| `${control.url}`, `${ghes.url}`, `${ghes.hostname}`, `${ghes.api_url}` | `http://control.mockyard-system.svc.cluster.local`, `http://ghes.acme.test`, ... |
| `${mocks.<name>.url}`, `${mocks.<name>.host}` | `http://<mock name>` |

`{configmap: {name, namespace, files}}` builds a ConfigMap from files **without** rendering them
(a Spinnaker pipeline template has `${...}` expressions of its own). Images come from `images:`
(the emulator image is always present in the hub). Why a topology section rather than a test
helper: the application is long-lived environment state that `mockyard up` alone should produce
(for manual use and for `attach`), its Services are what `expose` aliases point at, and it must
be re-applied idempotently by `wire`. Example: `examples/topologies/hub-emulators.yaml` deploys
the stand-in release API (`examples/standin/k8s/standin.yaml`).

## Spinnaker accounts

`spinnaker: {accounts: {target-a: target-a, target-b: target-b}}` gives the Spinnaker emulator
(the `spinnaker` container of the emulator Pod, present when the synced config has a
`spinnaker/` folder or this section exists) one Kubernetes account per entry, account name ->
cluster key. Several accounts may name the same cluster (single-cluster mode). Mockyard

* builds a kubeconfig whose contexts, clusters and users are named exactly like the accounts
  (servers `https://<node>:6443`, the cluster CA, a cluster-admin service-account token: the
  same mechanism as the `kubeconfigs` Secrets below) and stores it in Secret
  `mockyard-system/<secret>` (default `spinnaker-kubeconfig`) **before** the emulator Pod
  starts, and again on every `wire`;
* mounts it read-only at `/mockyard/spinnaker-kube/config` in the `spinnaker` container only
  (the `EXTRAS` hook in `cluster/emulators.py`; the Secret volume is `optional`, so a missing
  Secret never blocks the other emulators);
* writes **`share/config/spinnaker/accounts.yaml`** (`deployer: kubectl`, one account per
  entry with that kubeconfig and context). This file is generated: it starts with a
  `# Generated by mockyard` header, is rewritten by `up`, `wire` and `config push`, and must not
  exist in your `emulators.config` folder (that is an error naming the file). Your own
  `config/spinnaker/` files (`spinnaker.yaml`, `echo.yaml`, `templates/`, `pipelines/`,
  `plugins/`) are synced next to it as before.

The hub's probe checks connect to every account's API server, and `status` reports
`emulator spinnaker` plus one `spinnaker account <name>` check per account, run inside the
`spinnaker` container with the emulator's own kubectl (`--context <name> get --raw /readyz`), for
example `ok spinnaker account target-a: -> target-a (https://my-reference-target-a-control-plane:6443): reachable`.
`gate` and `spinnaker` resolve to the emulator in the hub; tests reach it through the cluster
backend's port-forward (`yard.spinnaker`).

## The application under test

`app: {name, namespace, service, port, health, reset, reset_quiet}` names the hub Service of the
application your tests drive (deploy it with `hub_setup`). It changes nothing in the
clusters; the cluster backend opens a supervised port-forward to `service/<service>` and
`yard.app` uses it (docs/testing.md). `health` (default `/healthz`) must answer below 500 before
tests start; `reset` (optional) is POSTed by `yard.reset()` after the emulators' reset, then
again after `reset_quiet` seconds (docs/testing.md, "Reset order").

`reset_hook: tests/reset_app.py:reset_app` names a function `def reset_app(yard)` of the project
that `yard.reset()` calls last, for what only the project can reset: its database, caches and
configuration (docs/testing.md, "Reset hook"; how to write one: docs/workflows/reset-the-app.md).
It needs no `app:` section. The path is relative to the topology file; the function defaults to
`reset`; `{path, function, timeout}` sets the time limit (default 60 s). A missing file or
function is a `topology check` problem. It changes nothing in the clusters.

## Kubeconfigs for the hub

For each `kubeconfigs` entry, in every cluster it references, Mockyard creates ServiceAccount
`kube-system/mockyard-hub` bound to `cluster-admin` and an explicit
`kubernetes.io/service-account-token` Secret. It builds a kubeconfig whose clusters, users and
contexts carry exactly the requested names, with servers `https://<node>:6443` and the cluster CA
(TLS verification stays on), and stores it under `key` in Secret `<namespace>/<secret>` in the
hub. Mount that Secret into a pod and use `--context target-a`.

On this machine, `mockyard kubeconfig --secret <namespace>/<secret>` (the entry may be omitted
when the topology has only one) prints the path of the same kubeconfig for local tools: the
entry's context, cluster and user names and `current-context`, the cluster CA and the same
service-account tokens, so kubectl or an IDE sees what the pod sees; only each server is the
host address of that cluster's admin kubeconfig (`https://127.0.0.1:<port>`, which is in the
API-server certificate, so TLS verification stays on). The file is rewritten from the current
topology and the clusters' token Secrets on every call (it never lags behind a `wire`; until
`wire` has run, the error says so), to `.mockyard/<env>/kubeconfig/<namespace>.<secret>.yaml`
with mode 0600, and `down` deletes it.

### Least-privilege credentials

A tool that should call the clusters as its own, restricted identity names it in the entry:

```yaml
kubeconfigs:
  - namespace: shipwatch            # hub namespace of both Secrets
    secret: shipwatch-kubeconfig    # the kubeconfig, as above (always written)
    files: shipwatch-clusters       # optional: token, CA and server files per context
    contexts: {prod-use1: target-a, prod-euw1: target-b}
    service_account: {namespace: shipwatch-reader, name: shipwatch}
    rbac:                           # optional: without it, your own manifests bind the account
      rules:                        # inline PolicyRules: Mockyard creates the ClusterRole
        - {apiGroups: [argoproj.io], resources: [rollouts], verbs: [get, list, watch]}
      namespaces: [checkout]        # RoleBindings there; without: one ClusterRoleBinding
```

| Key | Meaning |
|---|---|
| `service_account` | `{namespace, name}`: created by Mockyard (with its namespace) in each cluster the entry's contexts name, with a token Secret `<namespace>/<name>-mockyard-token-<random>` (label `mockyard.io/token-for: <name>`). Without it the entry is cluster-admin as above (no change for existing topologies). |
| `rbac.rules` | Inline rules: ClusterRole `mockyard:<sa namespace>:<sa name>`. |
| `rbac.role` | `{kind: ClusterRole \| Role, name}`: a role **your** manifests define (the tool's own RBAC, in `target_setup` or `hub_setup`). A `Role` needs `namespaces`. Give `rules` or `role`, not both. |
| `rbac.namespaces` | Bind with a RoleBinding `mockyard:<sa namespace>:<sa name>` in each (Mockyard creates the namespaces); without it, one ClusterRoleBinding of that name. |
| `rbac` left out | The ServiceAccount and token only: bind it in your own manifests (a binding naming `system:serviceaccount:<namespace>:<name>`). |
| `files` | A second hub Secret `<namespace>/<files>` with, per context, `<context>.token`, `<context>.ca.crt` (PEM) and `<context>.server` (`https://<node>:6443`). For a tool that reads one cluster from fixed file names, mount single keys with `items` (`{key: prod-use1.token, path: token}`). |

**Order.** Mockyard creates the service account, its namespace, the binding and the token
itself, before `hub_setup`, so neither the hub's Secrets nor the tool's pods wait for your
manifests. A binding may name a role that does not exist yet (it grants nothing until then);
after `hub_setup` and `target_setup` have been applied, `up` and `wire` check that every
`rbac.role` exists in each of the entry's clusters (for up to 30 s) and otherwise fail with
`kubeconfigs[<i>].rbac.role: ClusterRole <name> not found in cluster <key>`.

**On this machine:** `mockyard kubeconfig --secret <ns>/<secret> --files` writes the same
files, with the host's server URLs, into `.mockyard/<env>/kubeconfig/<namespace>.<files>/`
(folder 0700, files 0600) and prints the folder; `--secret` alone, the kubeconfig as above.
Under `mockyard dev` the pod's mounted Secret is copied as it is (in-cluster server names
resolve through the bridge; docs/dev-bridge.md).

**What may this identity do?** `mockyard kubeconfig --secret <ns>/<secret> --can-i [--context
<ctx>] [-n <namespace>]` prints `kubectl auth can-i --list` per context, run with the cluster's
admin kubeconfig as `--as=system:serviceaccount:<namespace>:<name>`: the first thing to look at
after a 403. In tests: `yard.credentials("<ns>/<secret>").can_i("prod-use1", namespace="checkout")`.

**Rotation and revocation.** `mockyard kubeconfig --secret <ns>/<secret> --rotate` (in tests
`yard.credentials(...).rotate()`) creates a token Secret under a new name in each of the
entry's clusters and deletes the old one (a legacy token is a signed JWT of the Secret's name
and the account, so a Secret re-created under the same name would carry the same token). The
API server then rejects the old token (401) within about 10 s (it caches a token's
authentication for 10 s; measured 6 s), and the kubeconfig and `files` Secrets of every entry
using that account, and the host files written for them, are rewritten with the new one. A pod
that mounts the Secret sees the new files after the kubelet's next sync (up to about a minute;
a tool that re-reads its token file picks it up without a restart). `--revoke`
(`.revoke()`) only deletes the token: calls get 401 (after the same cache delay) until
`--rotate` or the next `wire`, which makes a new one.
Mockyard's own cluster-admin account is shared with the emulators and is never rotated.

**Kubernetes versions.** The tokens are `kubernetes.io/service-account-token` Secrets, which
work the same on 1.21 and 1.31: they do not expire, and deleting the Secret revokes them. Bound
tokens (TokenRequest, `kubectl create token`) are not used: they cannot be revoked one by one
and expire after at least ten minutes, too slow for a test of expiry. On 1.31 the API server
records the last use of such a Secret (label `kubernetes.io/legacy-token-last-used`); nothing
else differs.

## Exposed hub services

A NodePort cannot point at another Service, and Mockyard does not edit your Service. For each
`expose` entry Mockyard creates its own Service `<name>-nodeport` (type NodePort, port
`node_port`) in the same namespace, with the selector and target port copied from Service
`<namespace>/<service>` port `port`. If that Service does not exist yet, the entry stays
*pending*; deploy your workload and run `mockyard wire` (or `mockyard up` again). `status` reports
an alias as stale when the source Service's selector or target port changed. Aliases removed from
the topology are deleted on the next wiring.

Every cluster except a hub-only one gets a CoreDNS rewrite per hostname, in a managed block at the
end of its Corefile:

```
release-api.corp.test:53 {
    errors
    rewrite name exact release-api.corp.test my-demo-hub-control-plane answer auto
    forward . /etc/resolv.conf
    cache 5
}
```

so `http://release-api.corp.test:30080/` from a target pod reaches the hub node's NodePort without
any IP address baked in. CoreDNS is patched right after the clusters are Ready, before any
component or workload starts (JVM clients cache negative answers). After changing a Corefile
Mockyard restarts CoreDNS, waits for the rollout and then for the old CoreDNS pods to be deleted
(they keep answering with the old Corefile while terminating), and only then probes: each name
must resolve 40 times in a row from a pod in that cluster, retried for up to two minutes, before
`up` returns. `status` runs the same probe. Source IPs are SNATed by the hub node, so a
receiving service cannot tell which cluster called it from the address.

## On disk

```
<workspace>/.mockyard/<env>/
  env.json                  state file: topology hash, clusters, node IPs, subnets, tool
                            versions, and whether the last `up` finished (`complete`)
  kind/<cluster>.yaml       generated Kind configs
  kubeconfig/<cluster>.yaml host-usable admin kubeconfigs (`mockyard kubeconfig <cluster>`)
  kubeconfig/<ns>.<secret>.yaml  a kubeconfigs entry for the host, written by
                            `mockyard kubeconfig --secret <ns>/<secret>`
  kubeconfig/<ns>.<files>/  its token/CA/server files (`... --files`)
  share/config/             mounted at /mockyard/share/config in the hub node
  share/ca/                 the environment CA (ca.pem, ca-key.pem; docs/tls.md); kept by
                            `down`, deleted by `down --purge`
  share/state/              mounted at /mockyard/share/state in the hub node
  registry/                 the registry proxy's folder, mounted at /registry in it:
    config.json             what it serves (rewritten by `up` and `wire`)
    requests.jsonl          its records: refused requests, canaries, local exports
    store/                  converted local images
    code/                   its code (mounted read-only)
    certs.d/                hosts.toml per registry host, mounted read-only into every node
  timings/                  <command>-<timestamp>.json per up/wire/down/config push, plus
                            <command>-latest.json and latest.json (docs/performance.md)
```

The workspace is the topology file's folder unless `--workspace` is given. Only `share/` and the
mocks folder are mounted into the hub node; kubeconfigs never are. On macOS with Podman the
workspace must be inside a folder the Podman machine shares (by default `/Users`, `/private` and
`/var/folders`); `mockyard doctor` checks this by reading a sentinel file from inside the VM,
and the same for the fetch cache (`MOCKYARD_CACHE`) and `mounts.mocks` when they lie outside
the workspace (`cache-shared`, `mocks-shared`).
Pods see host changes under `share/` but inotify does not fire for them: poll.

## Lifecycle

| Command | Effect |
|---|---|
| `mockyard up [--offline] [--bundle TAR] [--cache DIR] [--timings] [--json]` | Prefetches (or, offline, checks) every artifact, checks the local images, creates the network, starts the registry proxy, creates the clusters (in parallel), waits for readiness, runs the registry canary, patches CoreDNS, applies the egress rules, discards the node image's layer blobs, installs components (their pods pull through the registry proxy), wires, applies `target_setup`, verifies. On a running environment with the same shape: rewrites the proxy's config (restarting it if it is missing or its code changed), runs the canary, re-applies the emulators and Jenkins, and re-applies wiring. When `env.json` says the last `up` did not finish (it failed after the clusters were Ready: canary, CoreDNS, a component), `up` instead runs every step that follows (CoreDNS, egress rules, blob prune, components, hooks, wiring; installs are idempotent) and then records the environment as complete. |
| `mockyard wire [--timings] [--json]` | Needs a running environment (`environment '<name>' is not up`, before any work). Re-applies wiring (after deploying an exposed Service). First, when a derived image the environment runs (the emulator image, Jenkins) builds to a different tag than `env.json` records (a change to Mockyard's own code, a new plugin set), it is built into the cache, the registry proxy's config is rewritten to serve the new tag, and its workloads are re-applied with it, so their pods roll and pull it through the proxy; old images stay in the nodes. |
| `mockyard status [--json] [--timings]` | Per cluster: container, API `/readyz`, node Ready, node IP unchanged, in-cluster probes, `registry` and `images` (see Images and the registry proxy), egress; a `dev <ns>/<name>` line per workload taken over by `mockyard dev`; plus kubeconfig Secrets, exposes and the environment CA (`tls ca`). Exit code 1 if unhealthy (also when the last `up` did not finish: run `mockyard up` again); the `hint` names the one next step for what failed. `--timings`: the last `up`'s breakdown instead (no checks run). |
| `mockyard down [--purge] [--force] [--timings] [--json]` | Deletes clusters (the node containers, killed at once, and the volumes Kind made for them; not `kind delete`, which waits out a 10 s stop timeout), the registry proxy and its folder, and the network; `--purge` also deletes `.mockyard/<env>/`. Safe on partial state. Only node containers on the environment's network or recorded in `env.json` are deleted. The registry proxy carries the workspace that started it (label `io.mockyard.workspace`): without `env.json` here and with another workspace on the proxy (a second checkout of the same topology has the same names), `down` and `up` refuse (`environment '<name>' belongs to the workspace <path>`); `--force` deletes it anyway, for when that workspace is gone. A proxy started before the label is treated as this workspace's. The topology is read leniently: folders and files it names (`hub_setup`, `mounts.mocks`, a profile file) need not exist and the lock is not read; a file that does not parse is an error saying `down` needs it. |
| `mockyard reload <workload> [-n NS] [--cluster KEY] [--timeout S] [--json]` | Runs the current local build of a workload's image: `<name>` (a Deployment) or `<kind>/<name>` (deployment, statefulset, daemonset), in the hub unless `--cluster`. Sets each container that uses a declared local image to `<name>@sha256:<digest of the current build>` (a rollout whatever the pull policy), or restarts the workload when nothing changed; waits until it is rolled out; prints what changed and the time. Fails when the workload uses no declared local image. |
| `mockyard topology check [--json]` | Validates the topology file without a machine and summarises it ([Checking a topology](#checking-a-topology)). |
| `mockyard doctor [--json] [--offline] [--export-ca FILE] [--no-network]` | The topology check (one `topology` line per problem), then runtime, memory budget (0.7 GiB per cluster plus about 0.3 GiB per Istio and 0.1 GiB per Rollouts install), inotify limits, workspace (and an outside cache or mocks folder) visible in the VM, a note when a proxy is set and `NO_PROXY` lacks `127.0.0.1`/`localhost` (Mockyard's own loopback calls skip the proxy), kubectl and helm versions, Kind binary checksums; curl and its trust source, TLS interception (CA exported when detected), the hosts the artifacts come from, and offline whether the cache holds them (docs/offline.md). |
| `mockyard mock ...` | Project mocks (see the mock guide). |
| `mockyard kubeconfig <cluster>` | Prints the host kubeconfig path. |
| `mockyard kubeconfig --secret [<ns>/<secret>]` | Writes a host kubeconfig with a `kubeconfigs` entry's context names and tokens ([Kubeconfigs for the hub](#kubeconfigs-for-the-hub)) and prints its path. |
| `mockyard kubeconfig --secret [<ns>/<secret>] --files \| --can-i [--context C] [-n NS] \| --rotate \| --revoke` | The entry's token/CA/server files for this machine (prints the folder); what its service account may do; a new token (the old one stops working); delete the token ([Least-privilege credentials](#least-privilege-credentials)). |
| `mockyard kubectl <cluster> -- <args>` | Runs kubectl against that cluster. |
| `mockyard rollouts record\|promote\|abort\|retry\|undo\|pods-ready\|time-scale\|verdict-mock` | The real Argo Rollouts of a running environment: record status timelines as JSON, drive a Rollout as `kubectl argo rollouts` does, fail its canary's readiness probes, run timed waits at a time scale, write the analysis-verdict mock (docs/testing.md, "Rollouts in tests"). A Rollout is `<cluster>/<namespace>/<name>`. |
| `mockyard config push [--no-reconcile]` | Mirrors `emulators.config` into `share/config` (with the generated files) and asks control to reconcile now; exits 1 with the reason when an emulator rejected the config. |
| `mockyard config export -o FOLDER [--offline] [--json]` | Writes the same mirror into `FOLDER` (a new or empty folder, or one an earlier export wrote) for `mockyard serve all --config FOLDER` or `--mockyard-config FOLDER`: the config folder plus the GHES `source:` bundles. No environment needed. |

`up`, `wire` and `down` end with a short timing summary (total, the top phases, and for
parallel phases the summed time across clusters); `--timings` prints the full tree (every
phase per cluster: the registry proxy and its canary, each CoreDNS restart and the wait
for its old pods, each Helm release, ...), `--json` puts the whole structure into the result.
Where the time goes and what could be faster: [docs/performance.md](performance.md).

## Changing a topology

Environments are **recreate-only**. `up` compares a hash of the parts that need new clusters
(name, runtime, clusters with their resolved profiles, roles, subnets and components, mounts) with
the one recorded in `env.json`, and refuses with a clear message if they differ: run `mockyard
down`, then `mockyard up`. Changes to `kubeconfigs`, `expose`, `target_setup`, `images` and `egress` are
not part of that hash; `up` (or `wire`, except for images) applies them to the running environment.

An environment created by a Mockyard version whose nodes did not pull through the registry
proxy is refused by `up`, `wire` and `reload`, and failed by `status`: `environment '<name>'
was created by an older Mockyard: its nodes are not configured to pull through the registry
proxy` with `hint: environments are recreate-only: run `mockyard down` then `mockyard up``.

Node IPs change when node containers or the runtime VM restart, and cross-cluster DNS breaks.
`status` detects this (recorded vs current node IP, in-cluster probes) and tells you to recreate.
