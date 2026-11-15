# PoC finding: three Kind clusters under Podman, cross-cluster names, Rollouts notifications

Covers M0 PoC items 1 (modern profile only), 3, and 4 (Rollouts 1.8 only) from `docs/plan.md`.
Script: `pocs/multicluster/run.py`. Evidence from the final run is in `pocs/multicluster/out/`
(`run2.log`, `results.json`, `sink-requests.json`, `Corefile-*`). That folder is scratch and is
not committed.

Re-run: `uv run pocs/multicluster/run.py [--keep] [--skip-solo] [--restart-test]`. It exits 0 when
every asserted check passes and prints one `PASS`/`FAIL` line per check. Lines marked
`INFO-OK`/`INFO-NO` are observations, not assertions. Teardown runs on exit, including on failure,
and deletes clusters `myd-poc-{solo,hub,ta,tb}` and the networks `myd-poc-net` and `myd-poc-solo-net`.
The final run (`--restart-test`) took about 7 minutes and exited 0: 32 checks, no asserted failures.

## Versions

| Component | Version |
|---|---|
| Host | macOS arm64, Podman machine `applehv`, rootful, 5 CPUs, 9671 MiB visible to the VM, Fedora CoreOS 43.20260316.3.1 |
| Podman | client 6.1.4 (brew), server 5.8.2 |
| Kind | v0.31.0 go1.25.5 darwin/arm64 (`.tools/bin/kind-v0.31.0`) |
| Node image | `kindest/node:v1.31.14@sha256:6f86cf509dbb42767b6e79debc3f2c32e4ee01386f0489b3b2be24b0a55aac2b` (Kubernetes v1.31.14, CoreDNS 1.11.3) |
| kubectl (host) | v1.37.2 |
| Argo Rollouts | v1.8.3, upstream `install.yaml` (sha256 `6f4f581d…c145`) and `notifications-install.yaml` (sha256 `9d5e2517…db81`). These are byte-identical to the previous harness's vendored copies. |
| Pod images | `python:3.12-alpine` (probe and sink), `registry.k8s.io/kubectl:v1.31.14`, `nginx:1.27.5-alpine` |

## 1. Three clusters in parallel

Setup: one control-plane node per cluster, each with its own `--kubeconfig` file, on a dedicated
runtime network `myd-poc-net` selected with `KIND_EXPERIMENTAL_PODMAN_NETWORK`. The shared `kind`
network was not touched.

| Cluster | podSubnet / serviceSubnet | Observed podCIDR / `kubernetes` svc IP |
|---|---|---|
| myd-poc-hub | 10.110.0.0/16 / 10.111.0.0/16 | 10.110.0.0/24 / 10.111.0.1 |
| myd-poc-ta | 10.120.0.0/16 / 10.121.0.0/16 | 10.120.0.0/24 / 10.121.0.1 |
| myd-poc-tb | 10.130.0.0/16 / 10.131.0.0/16 | 10.130.0.0/24 / 10.131.0.1 |

- **The runtime network must be pre-created. Without it, parallel creation fails every time.**
  The race happened in both runs. One `kind` process creates the network and the other two fail
  immediately (0.5 s) with: `failed to ensure podman network: command "podman network create -d=bridge --ipv6 --subnet fc00:4c18:56d:a4f3::/64 myd-poc-net" ... network name myd-poc-net already used`.
  Kind's Podman provider does not tolerate "already exists". The IPv6 subnet is derived from the
  network name, so it was the same in every run. Podman assigned the IPv4 range (10.89.1.0/24),
  with `dns_enabled: true`.
- With the network pre-created (`podman network create myd-poc-net`), all three clusters were
  created in parallel in **32.5 s wall** (individual clusters took 29.5, 32.5 and 32.2 s). One
  cluster created alone took **30.7 s**. Parallel creation therefore costs almost nothing extra
  when the node image is already cached. (Run 1: race wall 34.1 s.)
- Each internal server is `https://<cluster>-control-plane:6443`, the value
  `kind get kubeconfig --internal` emits. The API-server certificate SAN contains
  `DNS:<cluster>-control-plane` (verified on myd-poc-ta).

### Memory (`podman machine ssh free -m`, "used" column, MiB; per-node figures from `podman stats`)

| State | Run 2 VM used | Run 1 VM used | Per node (run 2) |
|---|---|---|---|
| Baseline before creating anything | 1852 (*) | 1359 | – |
| One cluster alone, idle 30 s | 2443 | – | 483 MB |
| 3 clusters idle (45 s settle) | 3429 | 2892 | 729 / 807 / 917 MB |
| + Rollouts 1.8.3 on both targets | 3930 | 3870 | 1.02 / 1.05 / 1.05 GB |
| + sink, probes, demo Rollouts (2 nginx replicas per target) | 4077 | 3980 | 1.02 / 1.15 / 1.07 GB |

(*) During run 2 the other agent's `myd-fetch-1` cluster was running at baseline. It was gone
by the end, but I do not know exactly when it was deleted. Run 1 had a clean baseline.

Conclusion: three idle clusters add about **1.5 GiB**. Rollouts plus small workloads bring the
total to about **2.2–2.6 GiB** above baseline. "available" never dropped below 5.5 GiB of 9.7 GiB.
`podman stats` per-node numbers include page cache, so do not add them up as if they were RSS.

### inotify

VM limits: `fs.inotify.max_user_instances=524288`, `fs.inotify.max_user_watches=76494`. With all
three clusters, Rollouts and workloads running, the whole VM used about **229 instances and 1020
watches** (counted from `/proc/*/fd` and `fdinfo`), up from 71 and 356 at baseline. No pod
restarts, no unready pods, and no `too many open files` in any node journal. **The limits did not
need raising for this load.** `max_user_watches` is far below Kind's usual 524288
recommendation, so recheck when Istio and Jenkins are added (M1). I did not change any sysctl.

### Other surprises

- **`kind get clusters` is broken with Podman server 5.8.2** whenever any Kind node container
  exists: `podman ps ... --format '{{index .Labels "io.x-k8s.kind.cluster"}}'` returns
  `cannot index slice/array with type string`. `kind create` and `kind delete cluster` still
  work. `kind load`, `kind get nodes` and `kind export logs` are untested. They may fail the
  same way, so check them before the fetcher relies on `kind load`. The scripts list clusters
  with `podman ps --filter label=io.x-k8s.kind.role` instead. The product should do the same.
- Each node's `/etc/resolv.conf` (and every pod's search list) contains the host macOS search
  domain (`tail353b6.ts.net`, from Tailscale) after `dns.podman`. Short names with fewer than 5
  dots in pods go through `…svc.cluster.local`, then `dns.podman`, then the host's search domain,
  so some lookups leak to the host resolver. This matters for the egress PoC.
- aardvark-dns returns AAAA records as well (ULA IPv6). `getent` in the node prefers IPv6. Pods
  got IPv4 when they asked for it. Nothing broke, but the product's probes should not assume
  IPv4-only answers.

## 2. Cross-cluster names and reachability

**Runtime DNS names work in both directions under Podman. No fallback is required.** CoreDNS in
each cluster forwards to the node's `/etc/resolv.conf`, which points at the aardvark-dns server on
the network gateway (10.89.1.1, plus a ULA IPv6 address). Aardvark answers bare container names
and `<name>.dns.podman`.

- 2a. A hub pod resolved `myd-poc-ta-control-plane` and `myd-poc-tb-control-plane` to their node
  IPs in 1–11 ms, and `GET https://myd-poc-ta-control-plane:6443/version` returned 200.
- 2a with credentials: in each target the script created ServiceAccount `kube-system/mockyard-hub`,
  a ClusterRoleBinding to `cluster-admin`, and an explicit Secret
  `type: kubernetes.io/service-account-token` annotated
  `kubernetes.io/service-account.name: mockyard-hub`. This method also works on Kubernetes 1.21.
  The token controller filled the Secret (the script polls for it; I did not time it). The script then built one
  kubeconfig with clusters, users and contexts named exactly `target-a` and `target-b`. Each
  cluster entry has the internal server URL and `certificate-authority-data` from the Secret's
  `ca.crt`, so TLS verification stays on. The kubeconfig was stored as Secret
  `mockyard/app-kubeconfig` in the hub and mounted into Jobs running
  `registry.k8s.io/kubectl:v1.31.14 --context target-a get ns` (and the same for target-b).
  **Both passed** and listed the target namespaces.
- 2b. Target pods reached the hub sink at `http://myd-poc-hub-control-plane:30080/ping` (fixed
  NodePort 30080). The sink saw the client as `10.110.0.1`, because the hub node SNATs NodePort
  traffic with `externalTrafficPolicy: Cluster`. **Source IP therefore cannot identify the
  sending cluster.** Identify it by URL path or header instead (done for item 3).
- Production-like names, tested in both targets with an extra CoreDNS server block (the
  generated Corefile is in `out/Corefile-myd-poc-ta`):

  ```
  corp.test:53 {
      errors
      rewrite name exact release-api-rw.corp.test myd-poc-hub-control-plane answer auto
      hosts {
          10.89.1.4 release-api.corp.test
          fallthrough
      }
      forward . /etc/resolv.conf
      cache 5
  }
  ```

  Both `release-api.corp.test` (`hosts`, static node IP) and `release-api-rw.corp.test`
  (`rewrite` to the runtime name, no IP) resolved and reached the hub NodePort from both targets.
### Applying a Corefile change deterministically

The first version of the script had an intermittent failure. It hit the `hosts` name in my run 1
and the `rewrite` name in the coordinator's re-run. The cause is the same for both, and neither
`rewrite` nor `reload` is at fault.

- **Cause:** after `kubectl rollout restart deploy/coredns`, `kubectl rollout status` returns as
  soon as the new pods are Ready. The old pods are then in their 5 s `lameduck`, still serving
  the **old** Corefile, and kube-proxy still sends them part of the traffic. Names that only the
  new Corefile knows get NXDOMAIN from them. The old script waited for one successful lookup of
  `release-api.corp.test`, and the next lookup (the rewrite name) could then land on an old pod.
- **Reproduction**, on target-b with clusters kept: switch the old Corefile (no `corp.test` block)
  to the new one, restart, `rollout status`, then query the DNS Service IP every 20 ms for 12 s
  with a raw UDP DNS client (no search list, no client cache). In **5 of 5 trials**, 38–42
  queries returned NXDOMAIN (rcode 3), all within the first ~0.9 s (once ~2 s), and every query
  after that succeeded. When old and new pods carried the same Corefile, 0 of ~2,800 queries
  failed, which rules out `rewrite` or aardvark flakiness.
- **Fix:** record the CoreDNS pod names before the restart, then run `rollout restart`, then
  `rollout status`, then `kubectl wait --for=delete <old pods>` (took about 6 s, which is the
  lameduck). In 3 of 3 trials after that wait, 0 of ~1,690 queries failed.
- **Negative caching:** the old pods' `cache` holds the NXDOMAINs, but those pods are deleted.
  The new pods start with an empty cache, and musl/Go clients do not cache, so no extra handling
  is needed for pod clients. A JVM caches negative answers (10 s by default), so apply CoreDNS
  changes before workloads such as Jenkins start. Relying on the `reload` plugin instead of a
  restart is worse: it waits for kubelet ConfigMap propagation (up to about a minute) and leaves
  the timing unknown.
- **Product procedure:** patch the ConfigMap, record the old pods, `rollout restart`,
  `rollout status`, `wait --for=delete` the old pods (bounded at 120 s), and then a bounded
  check that every configured name resolves. The script now asserts 40 of 40 lookups per name,
  50 ms apart, right after the apply.
- **Verification:** after the fix, `uv run pocs/multicluster/run.py --skip-solo` passed **3
  consecutive full runs** (30 checks each, 0 asserted failures). Each target logged 0 failures in
  80 lookups right after the apply. Apply-and-wait took 6.7–7.4 s per cluster. Logs are in
  `out/stab{1,2,3}.log` and `out/results-stab{1,2,3}.json`.
- The fallback (a CoreDNS `hosts` block mapping `<cluster>-control-plane` to node IPs) is
  implemented in the script but runs only when runtime DNS fails. It was not exercised.

### Node IP stability (the `--restart-test` flag)

- `podman machine stop/start`: **untested**. The other agent was using Podman, so I did not
  restart the VM.
- Stopping the three node containers with `podman stop` and starting them again in reverse order
  **changed every IP** (hub 10.89.1.4→.8, ta .3→.7, tb .5→.6). Host-local IPAM hands out the next
  free address. After the restart, the API servers answered `/readyz`, but pod DNS in the target
  failed (`Try again`) for both the runtime name and the `hosts` entry. **Kind clusters under
  Podman do not survive a node container restart.** Any IP baked into a `hosts` entry would be
  stale anyway. A Podman VM restart very likely has the same effect (unverified).

### Recommendation: naming

1. Default: **runtime DNS names** (`<cluster>-control-plane`). They are in the API-server
   certificate, need no IP bookkeeping, and worked in both directions.
2. For production-like hostnames that consumer configuration expects (for example
   `release-api.corp.test`), use **CoreDNS `rewrite name exact <prod-name> <cluster>-control-plane answer auto`**
   in the targets, in a dedicated zone block. It does not depend on IPs. Use `hosts` with node IPs
   only as a last resort, and regenerate it at every `up`.
3. Treat an environment as non-restartable. After a VM or container restart, `doctor` should
   detect changed node IPs or failing pod DNS and tell the user to run `down` and `up`. Do not
   try to repair it.

## 3. Rollouts notifications across clusters

Rollouts 1.8.3 and its notifications catalog were installed in both targets in 21 s (in
parallel, using `kubectl apply --server-side`; the CRDs are too big for client-side apply). The
script then applied a ConfigMap `argo-rollouts/argo-rollouts-notification-configmap` per target:

- `service.webhook.mockyard`: url `http://myd-poc-hub-control-plane:30080/rollouts/<ctx>` and
  headers `Content-Type: application/json` and `X-Mockyard-Cluster: <ctx>`.
- `template.mockyard-{step-completed,completed,aborted}`: each with
  `webhook.mockyard: {method: POST, body: <JSON>}`.
- `trigger.on-rollout-{step-completed,completed,aborted}`: `[{send: [mockyard-…]}]`.
- `subscriptions: [{recipients: [mockyard], triggers: [the three triggers]}]` (default
  subscriptions; the Rollout has no annotations).

Flow: deploy a canary Rollout (`nginx:1.27.5-alpine`, 2 replicas, steps `setWeight 50`,
`pause {}`, `setWeight 100`) into both targets and wait for v1 Healthy. Update to v2, wait for
Paused, promote, and wait for Healthy. Update to v3, wait for Paused, abort, and wait for Degraded.

**Result: the hub sink received webhooks from both targets.** Per target: 4 step-completed,
2 completed and 1 aborted. Every request looked like this:

```
POST /rollouts/target-a
Host: myd-poc-hub-control-plane:30080
User-Agent: Go-http-client/1.1
Content-Type: application/json
X-Mockyard-Cluster: target-a
Accept-Encoding: gzip
Content-Length: 183

{"cluster":"target-a","event":"completed","rollout":"demo","namespace":"demo","phase":"Progressing",
 "message":"waiting for all steps to complete","currentStepIndex":"3","revision":"2"}
```

Abort example body: `{"cluster":"target-b","event":"aborted",…,"phase":"Paused","message":"CanaryPauseStep","currentStepIndex":"1","revision":"3"}`.
There is no authentication header. The full capture is in `out/sink-requests.json`.

### Surprises in 1.8.3 notifications

- **One bad template silently disables every notification for that controller.** The first
  attempt had a quoting error (`\"` inside `{{index … }}`). The controller then logged
  `notifications failed to get apis for eventReason <X> ... template: mockyard-abortedmockyard:1: unexpected "\\" in operand`
  for every event, including events for the triggers whose templates were fine. Nothing reached
  the sink, and nothing appeared on the Rollout. Use backtick raw strings inside templates
  (``{{index .rollout.metadata.annotations `rollout.argoproj.io/revision`}}``). The product must
  validate the generated ConfigMap by rendering it, and `doctor` should grep the controller log
  for `notifications failed`.
- Successful deliveries produce no log line at info level, so the hub sink is the only evidence.
- `on-rollout-completed` also fires for the **initial** deployment (revision 1, no steps run).
- The body shows the Rollout object as it was when the event fired, not its final state.
  `completed` carried `phase: Progressing`, and `aborted` carried `phase: Paused`. Do not branch
  on `.rollout.status.phase` in templates; use the trigger name.
- `step-completed` fires once per completed step, including the step that leads into the pause.
- Default subscriptions in the ConfigMap (`subscriptions:` with `recipients: [<service-name>]`)
  work. No `notifications.argoproj.io/subscribe.*` annotations on the Rollout are needed. For a
  webhook, the bare service name works as the recipient.
- The controller reads ConfigMap `argo-rollouts-notification-configmap` and Secret
  `argo-rollouts-notification-secret` in the controller namespace (`argo-rollouts`), and reloads
  both live (`invalidated cache` log lines). `notifications-install.yaml` ships the catalog
  ConfigMap, which has triggers but no webhook templates. Applying our own ConfigMap with
  `--server-side --force-conflicts` replaces those fields. No Secret was needed.
- Promotion of an indefinite `pause: {}` worked by patching only the status subresource:
  `kubectl patch rollout demo --subresource=status --type=merge -p '{"status":{"pauseConditions":null}}'`.
  Abort worked the same way with `{"status":{"abort":true}}`. The kubectl-argo-rollouts plugin is
  not needed.

## What contradicts or refines the plan

- "Pre-created runtime network" is mandatory, not an optimisation. Use a dedicated network per
  environment (`KIND_EXPERIMENTAL_PODMAN_NETWORK`), not the shared `kind` network.
- "CoreDNS host entries are the fallback": not needed with Podman on macOS. For production-like names,
  prefer `rewrite` to the runtime name over `hosts` with IPs, because IPs change on restart.
- Do not use `kind get clusters` with Podman 5.8. List node containers with Podman labels instead.
- The notification ConfigMap must be render-validated, because one bad template silences all
  notifications.

## Untested or uncertain

- Legacy profile (Kind 0.17 with Kubernetes 1.21) and Rollouts 1.4: not in this work package.
- `podman machine stop/start`: not run (shared VM).
- Docker/DinD lanes: not tested.
- Memory figures come from short runs with tiny workloads. No Istio.
