# Edit a topology

Use this to change an existing `mockyard.yaml`: add a cluster, change versions, contexts,
hostnames, images, Jenkins labels or egress. Each recipe below is one edit plus the command
that applies it. Keys are listed in `mockyard docs topology#keys`.

You need: the topology file, and for applying, the environment's state folder `.mockyard/`
next to it (the environment may be running or not).

## The rule for applying any edit

1. Edit `mockyard.yaml`.
2. Check it: `mockyard topology check` (exit 0; each `error:` line names the key and the
   fix; no machine needed). Compare its summary with the change you were asked for.
3. If the environment is not running: `mockyard up`. Done.
4. If it is running, run the command the recipe names. When unsure, run `mockyard up`: on a
   running environment it fetches new images, gives them to the registry proxy and
   re-applies everything else. If the edit needs a
   new environment it refuses, changing nothing:
   `environment '<name>' exists with a different topology (clusters, profiles, subnets,
   runtime or mounts changed)`. Then run `mockyard down` and `mockyard up`.

| Edited section | Apply with |
|---|---|
| `kubeconfigs`, `expose`, `hub_setup`, `target_setup`, `spinnaker`, `egress`, `tls` | `mockyard wire` (a changed `tls.ca` rolls the emulator Pod and republishes ConfigMap `mockyard-ca`; restart application pods that read the old one) |
| `images`, `emulators`, `jenkins` | `mockyard up` |
| files in the `emulators.config` folder (`ghes.yaml`, `spinnaker/`) | `mockyard config push` |
| a GHES repository's `source:` or `refs:` in `ghes.yaml` (add, change, remove) | `mockyard lock update`, then `mockyard config push` (`config push` alone fails: `... other refs patterns than ghes.yaml has now`) |
| the source's refs changed upstream (new tag, moved branch) and the environment should follow | `mockyard lock update`, then `mockyard config push` (a new baseline: the emulator is reset) |
| an unpinned branch (`refs.unpinned`) should take the source's new tip | `mockyard fetch`, then `mockyard config push` |
| `clusters` (add, remove, rename, reorder, `profile`, `roles`, `components`), `mounts`, `runtime`, `istio` | `mockyard down`, then `mockyard up` (recreate) |
| `name` (the environment's name) | `mockyard down` **before** the edit (it finds the environment by its name), then edit, then `mockyard up` |
| `app` | nothing: it is read by the tests |
| a mock's files under `mocks/` | nothing: they reload within a second; a new mock folder or a new `hostnames:` entry needs `mockyard wire` |

## Recipes

**Add a target cluster** (recreate). Under `clusters:` add
`target-c: {profile: modern, roles: [target]}`. Map it wherever the others are mapped:
`kubeconfigs[].contexts` (`target-c: target-c`) and `spinnaker.accounts`. Then `mockyard down`,
`mockyard up`.

**Switch a cluster to the legacy profile** (recreate). Set `profile: legacy` on that cluster
(Kubernetes 1.21, Argo Rollouts 1.4.1, Istio 1.10.6). It needs rootful Podman or Docker; use
`networking.istio.io/v1beta1` in your manifests (1.10 serves no `v1`). On arm64 the legacy
ingress gateway is a placeholder: `status` warns `istio` on that cluster
(`mockyard docs legacy`). Then `mockyard down`, `mockyard up`.

**Rename kube contexts** (wire). The keys of `contexts:` are the names your application
expects, the values are cluster keys: `contexts: {prod-a: target-a, prod-b: target-b}`;
set `current_context:` to one of the new names. Then `mockyard wire`.

**Expose a hub Service under a hostname** (wire). Add to `expose:`

```yaml
  - {name: release-api, namespace: app, service: release-api, port: 8080, node_port: 30080,
     hostnames: [release-api.corp.test]}
```

`node_port` is unique, 30000-32767. From the targets the URL is
`http://release-api.corp.test:30080`. Then `mockyard wire`; it prints `expose
app/release-api :30080 ready` (or `pending` until the Service exists: deploy it, run `wire`
again).

**Make a project mock reachable from the targets** (up). In the hub every hostname of every
mock already resolves. For the targets, add the mock's name to
`emulators.expose_to_targets: [ghes, inventory]` (`mockyard docs topology#emulators`). Then
`mockyard up`. A new hostname in a
`mocks/<name>/mock.yaml` needs `mockyard wire`.

**Add an image** (up). Pods may only use images listed under `images:` (the registry proxy
refuses anything else):
`- docker.io/library/redis:7.4` for every cluster, or
`- {ref: registry.example.com/app:1.2, roles: [hub]}` for the hub only (other clusters' nodes
are refused it). The host must be able to fetch it (its registry is reachable, or it is in the
cache). Use the same reference, by tag, in your manifests. Then `mockyard up`; it fetches only
the new image, and nodes pull it when a pod first needs it. For an image you build
yourself, `- {ref: <name in the manifests>, local: <name you build>}`:
`mockyard docs workflows/local-image`.

**Give Jenkins node labels** (up). For pipelines that wait on `node('x')` or
`agent { label 'x' }`: `jenkins: {labels: [x]}`. Then `mockyard up` (Jenkins restarts; `status`
lists the labels in its `jenkins` check).

**Block traffic to outside the environment** (wire). `egress: {mode: block, allow:
[pypi.org]}` (`allow`: hostnames with their subdomains, or CIDRs). `mode: report` only records.
Then `mockyard wire`. Attempts show in `mockyard status` as `egress` warnings.

**Mount a mocks folder** (recreate). `mounts: {mocks: mocks}`; the folder must exist.
Then `mockyard down`, `mockyard up`.

## Done when

```sh
mockyard topology check    # exit 0: the file is valid (done, if you were asked only to edit it)
mockyard status            # exit 0: environment <name>: healthy
```

and the check for your edit is `ok` in `mockyard status --json`: an `expose <namespace>/<name>`
or `kubeconfig-secret <namespace>/<secret>` wiring check, a `dns:<hostname>` check in each
target cluster's `checks`, or `egress` with no attempts.
