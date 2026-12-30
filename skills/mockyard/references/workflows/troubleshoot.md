# Troubleshoot an environment

Use this when `mockyard doctor` prints `FAIL`, `mockyard up` ends with `error:`, `mockyard
status` says `UNHEALTHY`, or tests fail against a running environment. Find the message you
see in the table (search: `mockyard docs search <words from the message>`), run the evidence
command, apply the fix.

You need: the topology file (`mockyard.yaml`, or pass `-f <file>` to every command).

## Steps

1. **Read the whole error.** Every Mockyard error is one `error:` line plus, often, a `hint:`
   line. The hint is the fix in most cases; do it first.
2. **Collect the evidence:**

   ```sh
   mockyard topology check           # the topology file alone (no machine needed)
   mockyard doctor --no-network      # the machine, after the same topology check
   mockyard status --json            # clusters, checks with level "fail"/"warn", "problems", "hint"
   ```

3. **Match a row below** and apply its fix. Never delete clusters, containers or volumes that
   this topology's environment did not create.
4. **Run the "Done when" check.** If it still fails, go back to step 2.

## Machine (`mockyard doctor`)

| Message | Cause | Fix |
|---|---|---|
| `FAIL runtime podman not reachable: ...`, or `cannot list containers with podman` | the Podman machine (or Docker) is not running | ask the user to start it (`podman machine start`), then `mockyard doctor` |
| `FAIL memory ...; stop other clusters or enlarge the VM` | the VM has less free memory than the clusters need (about 0.7 GiB per cluster plus Istio and Rollouts) | stop other environments with their own `mockyard down -f <their file>` (only ones you started), use fewer clusters, or ask the user to enlarge the VM |
| `disk`, `disk (host)`, `disk (runtime)` or `jenkins disk` is `FAIL`/`WARN` (also in `status`); the kubelet reports `DiskPressure`; `JenkinsBuildStuck ... offline for lack of disk space` | the named disk is nearly full. `disk (host)` holds `.mockyard` and the fetch cache; `disk` and `disk (runtime)` are where the containers run (the Podman VM on macOS). Jenkins takes a node offline at 1 GiB free | host: ask the user to free space. Containers: `podman image prune`, `mockyard down` of environments you started, or ask the user to enlarge the VM disk. Jenkins measures about hourly and puts the node back online by itself. `cannot read` means nothing was measured |
| `FAIL workspace-shared ... is not visible inside the Podman VM` (or `cache-shared`, `mocks-shared`: the fetch cache or `mounts.mocks` outside the workspace) | the folder is outside the folders the Podman machine shares (default `/Users`, `/private`, `/var/folders`) | move the work under `/Users`, or pass `--workspace <dir under /Users>` to every command; for the cache, unset `MOCKYARD_CACHE` (the default is in the workspace) |
| `FAIL kubectl kubectl not found on PATH`, `FAIL helm helm not found on PATH` | host prerequisite missing | install it; `helm` is needed for Istio |
| `WARN inotify ... Kind recommends ...` | low inotify limits in the VM | nothing for up to three clusters; `FAIL inotify ...; raise max_user_watches` needs the user to raise it in the VM |
| `error: invalid topology file ...: - <key>: unknown key`, `FAIL topology <key>: ...` | a typo or a key that does not exist | fix the key (`mockyard docs topology#keys`); `mockyard topology check` lists every problem with its fix. For `down` (hint ``... `mockyard down` reads the environment's name ...``; missing files do not stop it): restore the file, or `mockyard down -f <an earlier copy>` |
| `- mounts.mocks: directory not found`, `- emulators.config: directory not found` | the folder is missing | `mkdir -p <folder>` |
| `expose[<i>].node_port <n> is already used by ...` | two entries share a NodePort | give each `expose` entry its own `node_port` (30000-32767) |

## Bringing it up (`mockyard up`)

| Message | Cause | Fix |
|---|---|---|
| `environment '<name>' exists with a different topology (clusters, profiles, subnets, runtime or mounts changed)` | the edit needs new clusters | `mockyard down`, then `mockyard up` |
| `environment '<name>' is incomplete (<n> of <m> clusters present, state file (env.json) ...)`; or in `status`: ``the last `mockyard up` did not finish ...``, hint ``run `mockyard up` again`` | an earlier `up` failed half-way: before every cluster was Ready (the first), or after it (canary, CoreDNS, a component; `env.json` records it) | the first: `mockyard down`, then `mockyard up`; the second: `mockyard up`, which logs `the previous up ... did not finish` and runs the remaining steps (installs are idempotent) |
| `environment '<name>' belongs to the workspace <path>` | another checkout (or git worktree) of the same topology runs an environment with this `name:`; the container names are the same | `mockyard down` in that workspace, or give this checkout another `name:`; when that workspace no longer exists: `mockyard down --force` here |
| `environment '<name>' exists but is not healthy: ...` with hint `node IPs changed or cross-cluster DNS is broken (container or VM restart?)` | the Podman VM or the node containers restarted: Kind clusters do not survive it | `mockyard down`, then `mockyard up` |
| `container(s) <names> exist but are not on network mockyard-<name>; another environment or tool uses these names` | another environment uses the same `name:` | change `name:` in the topology; do not delete the other containers |
| `cross-cluster checks failed in <cluster> after 120s: ...` | a hostname does not resolve or connect from inside a cluster (`dns:<host>` / `tcp:<host>:<port>` checks) | `mockyard status --json` shows which; after a VM restart: recreate; otherwise check the hostname in `expose`/`mock.yaml` and run `mockyard wire` |
| `emulators not healthy: ...` | an emulator process did not start (bad `ghes.yaml`, Spinnaker config) | `mockyard kubectl <hub> -- -n mockyard-system logs deploy/emulators --all-containers` shows the failing process and its error; fix the config file, `mockyard config push` |
| `Jenkins did not become ready: ...` | Jenkins or its init container is stuck | `mockyard kubectl <hub> -- -n mockyard-jenkins logs deploy/jenkins --all-containers` |
| `offline: <n> artifact(s) needed by environment '<name>' are not in the cache`, or `offline: git <owner>/<name> (source <src>) is not in the cache` | `--offline`/`--bundle` without everything in the cache | do what the hint says (`mockyard lock update`, `mockyard bundle export`) on a machine with network access; `mockyard docs offline` |
| `the lock <file> does not cover this topology` | the topology changed after `mockyard lock update` | `mockyard lock update -f <topology>` |
| `... the lock pins <digest>` with hint `the lock is out of date or the tag was re-pushed` | an image tag moved | `mockyard lock update --refresh` |
| `repository <owner>/<name> (source <src>) is not in the lock`, or `... the lock was resolved from another source or other refs patterns than ghes.yaml has now` | a GHES `source:` repository was added, or its `source:`/`refs:` changed, since `lock update` | `mockyard lock update`, then `mockyard up` (or `config push`) |
| `repository <owner>/<name>: the source <src> no longer serves <n> locked object(s): refs/heads/<b> is locked at <id>, the source has <id>` | a pinned branch was force-pushed (or a tag moved or was deleted) upstream and the cache does not hold the locked state | to follow the source: `mockyard lock update`, then `mockyard up`; to keep the locked state: use a machine or bundle that has it (`mockyard bundle export` there) |
| `repository <owner>/<name>: cannot list the refs of <src>: ...` (also `Permission denied (publickey)`, `terminal prompts disabled`, `could not read Username`) | the source is unreachable or git has no credential for it; Mockyard never prompts | make `git ls-remote <src>` work in the same shell (credential helper, SSH key, `insteadOf`), then retry |
| `repository <owner>/<name>: default_branch '<b>' is not a branch of <src> that refs.branches matches` | the source has no such branch, or the patterns exclude it | fix `default_branch` or `refs.branches`; patterns match the whole branch name (`release/.*`, not `release`) |
| `config folder <dir> has ghes/source-bundles/<owner>/<name>.bundle, which Mockyard generates from the topology` | the consumer folder contains the generated path | remove it from the config folder |
| `images.refs[<i>]: local image <name> is not in the podman image store` | a declared local image was not built (or was removed) | `podman build -t <name> <context>`, then `mockyard up` |
| `environment '<name>' was created by an older Mockyard: its nodes are not configured to pull through the registry proxy` (in `status`: `registry: environment '<name>' was created by an older Mockyard ...`) | the environment predates the registry proxy | `mockyard down`, then `mockyard up` |
| `registry canary: these nodes did not ask the registry proxy for these registry hosts, ...` | a node's containerd does not use the mirror configuration (its pulls would reach the real registry) | look in the node: `podman exec <node> sh -c 'containerd config dump \| grep config_path; ls /etc/containerd/certs.d'`; then `mockyard down`, `mockyard up`; report it if it persists |
| `kind create` fails after about 4 minutes: `kubeadm init` timed out waiting for the kubelet to be healthy | the runtime's containers cannot use systemd cgroups (a gVisor-based sandbox) | `runtime: {cgroup_driver: cgroupfs}` in the topology, `mockyard down`, then `mockyard up` |
| `kind create` fails for a cluster with `profile: legacy` | Kind 0.17 refuses Kubernetes 1.21 on rootless Podman | `podman info --format '{{.Host.Security.Rootless}}'` prints `true`: the user must switch the machine to rootful (`mockyard docs legacy`) |

## A running environment (`mockyard status`)

| Message | Cause | Fix |
|---|---|---|
| `node-ip: changed from <a> to <b> since up` | VM or node container restart | `mockyard down`, then `mockyard up` |
| ``tcp:<host>:80: mock `<name>` is on disk but not wired into the running environment yet (CoreDNS has no entry for <host>): run `mockyard wire` `` (or `` `<host>` is configured but not wired ... ``), with hint `names added since the environment was last wired ...` | a mock folder (or a hostname) was added after the last `mockyard wire`/`up`; the clusters are fine | `mockyard wire` (it keeps the clusters and their state), then `mockyard status` |
| `tcp:<host>:<port>: ...` or `dns:<host>: ...` with `Name does not resolve` or a timeout, and hint `node IPs changed or cross-cluster DNS is broken ...` | a name that is wired (or a node or API server) stopped answering: VM or node container restart | `mockyard down`, then `mockyard up` |
| `images: pod <ns>/<pod> asked for image <ref>, which is not declared: add it under images: in mockyard.yaml` (the pod is in `ErrImagePull`) | the pod uses an image not under `images:`; the registry proxy refused it | add `<ref>` to `images:` (or `{ref: <ref>, local: <name>}` for a build of yours), `mockyard up`, then delete the pod (or `mockyard reload`); the check clears once the pod is gone |
| `images: pod <ns>/<pod> asked for image <ref>, declared as the local image <name>, which is not in the podman image store: ...` | the local build is missing | `podman build -t <name> <context>`; the next pull retry picks it up |
| `images: pod <ns>/<pod> asked for image <ref>, which is not declared for this cluster (declared for <nodes> only): ...` | the image is declared, but its `clusters`/`roles` (or the component that runs it) leave this cluster out; the registry proxy serves it only to those nodes | widen the entry's `clusters`/`roles` (or add `{ref: <ref>, clusters: [<this cluster>]}`), `mockyard up`, then delete the pod |
| `images: node <node> asked for image <ref>, which is not declared` | a pull no pod is known for (`crictl pull`, or a pod already gone) | nothing if it was deliberate; it clears after two minutes |
| `registry: registry proxy my-<name>-registry is missing: no pod can pull an image; run `mockyard up` to restart it` (or `... cannot reach ...`) | the proxy container was removed or stopped | `mockyard up` |
| `WARN <cluster>: egress: report: <n> attempt(s): <host>:<port>/<proto> from <ns>/<pod>` | a pod reaches outside the environment | point it at an emulator or a mock; or allow it: `egress: {allow: [<host>]}`, `mockyard wire`. Full list: `.mockyard/<env>/egress/<cluster>.json` |
| `tls:<host>:443: ... CERTIFICATE_VERIFY_FAILED` (the other checks pass), and `WARN tls ca ... the emulators serve <fingerprint>: run mockyard wire` | the emulator Pod serves another CA than `.mockyard/<env>/share/ca` (an edited `tls.ca`, a deleted `share/ca`) | `mockyard wire` (it rolls the emulator Pod and republishes ConfigMap `mockyard-ca`); restart application pods that loaded the old CA |
| the application logs `x509: certificate signed by unknown authority` (Go), `CERTIFICATE_VERIFY_FAILED` (Python), `unable to verify the first certificate` (Node), `PKIX path building failed` (Java); `mockyard calls <mock>` shows a TLS failure (journal `mocks.tls.handshake_failed`, reason `the client does not trust the environment CA` or `the client closed the connection during the handshake`) | the application does not trust the environment CA | mount ConfigMap `mockyard-ca` and set the variable its runtime reads (`mockyard docs tls#in-a-cluster`); a pod stuck in `ContainerCreating` with `configmap "mockyard-ca" not found` is in a namespace created after the last `wire`: `mockyard wire` |
| a PersistentVolumeClaim stays `Pending`; events in `local-path-storage`: `error unpacking image: ... local-path-helper ... content digest sha256:...: not found`, then `ProvisioningFailed ... create process timeout` | an environment created by a Mockyard before the fix deleted the layer blobs of Kind's storage helper image | `mockyard down`, then `mockyard up` |
| a tool in the hub gets `403 Forbidden` from a target API; or `kubeconfigs[<i>].rbac.role: ClusterRole <name> not found in cluster <key>` | the entry's service account lacks the verb, or the role it is bound to is not defined (its name differs from your manifests') | `mockyard kubeconfig --secret <ns>/<secret> --can-i --context <ctx> -n <namespace>` lists what it may do; fix `rbac` or your role, `mockyard wire` |
| `expose <ns>/<name> ... pending` | the Service behind the `expose` entry does not exist yet | deploy it (`hub_setup`), then `mockyard wire` |
| `istio` warning on a legacy cluster on arm64 | the 1.10 ingress gateway is a placeholder | expected; ingress traffic is not proxied there (`mockyard docs legacy`) |
| `no cluster '<x>' in environment '<name>'` with `hint: clusters: ...` | wrong cluster key | use a key from the hint |
| `[..] emulators: the lock recorded ..., building ... (its inputs changed since mockyard lock update)` | informational: the emulator image differs from the lock's | nothing; `mockyard lock update` records the new one |

## Tests against the environment

| Message | Cause | Fix |
|---|---|---|
| `501` `mockyard: mock '<name>' has no route for <METHOD> <path>` | the mock lacks that call | `mockyard docs workflows/add-a-mock` (start at the "501 from an existing mock" paragraph) |
| `501` `mockyard: no mock claims host '<host>'` (recorded under `_unclaimed`) | no `mock.yaml` lists that hostname | add it to `hostnames:` of the right mock, `mockyard wire`; or create the mock |
| `503` `mockyard: mock '<name>' failed to load and has no working version` | `mock.py`/`mock.yaml` has an error | `mockyard mock check <name>` names it |
| a GHES webhook delivery answered `401` (`status: Invalid HTTP Response: 401` in `.mockyard/<env>/share/state/ghes/deliveries/<n>-<event>.yaml`) | the App's `webhook.secret` in `ghes.yaml` differs from the secret the application checks | make them equal, `mockyard config push` |
| Spinnaker trigger answers `501` `Mockyard Spinnaker emulator cannot run this pipeline: stage type '<t>' is not supported` | the template uses a stage or option the emulator refuses | `mockyard spinnaker check <template.json>` lists every unsupported part; `mockyard docs spinnaker#what-is-emulated-and-what-is-refused` |
| `JenkinsBuildStuck` naming a label | a pipeline waits for `node('<label>')` | `jenkins: {labels: [<label>]}`, `mockyard up` |
| `environment '<name>' is not up and --mockyard-no-up was given` | the environment is down | `mockyard up` |
| local backend or `mockyard serve`: `GHES config rejected: ... repository <owner>/<name>: the bundle of its source (<src>) is missing: ghes/source-bundles/<owner>/<name>.bundle` | the config folder has a `source:` repository; only Mockyard's config preparation writes its bundle | `mockyard config export -f <topology> -o <folder>`, then `--mockyard-config <folder>` (or `serve all --config <folder>`) |
| a failing test | | read `artifacts/mockyard/<test id>/` (state, journal `events.jsonl`, `mockyard.json`); unmatched mock calls of a cluster run are also files, `.mockyard/<env>/share/state/mocks/<name>/unmatched/<n>.yaml`, each with a ready-to-paste `suggestion` |

## `mockyard dev`

| Message | Cause | Fix |
|---|---|---|
| `dev app/<name>: ... is no longer running: stale: run `mockyard dev <name> -n <ns> --stop`` (status `FAIL`) | `mockyard dev` and its janitor were killed (reboot, power loss) | run the command it names; `mockyard up`/`wire` also restore it |
| `refusing to run in CI while a workload is taken over by mockyard dev` | a `yard` session in CI (or offline) found a takeover | stop the takeover first (`... --stop`) |
| `127.0.0.1:8080 is already in use on this machine (pid N, <command>)` | another program holds the application's port | stop it, or `--port 8080:<free port>` and start the application there |
| `inbound call refused: nothing listens on 127.0.0.1:<port> (...); Service port <s> is relayed there` | the application is not listening yet, or on another port | start it; `--port <s>:<its port>` |
| `[mockyard-dev] aiodns is imported: it resolves names with c-ares in C ...` (then cluster names fail) | a module that bypasses the bridge | `--hide uvloop,aiodns` (the line names the setting); `mockyard docs dev-bridge#what-bypasses-the-bridge-and-what-to-do` |
| `the port-forward to the bridge pod dropped and was restarted (<n>x)` | kubectl's port-forward ended; it is restarted | nothing; calls wait up to 15 s meanwhile. Repeating: `mockyard kubectl <cluster> -- describe pod -n <ns> <name>-mockyard-dev` |
| `the bridge pod <ns>/<name>-mockyard-dev did not become Ready (...)` | its image has no `python3` >= 3.11 | `--bridge-image <a Python 3.11+ image the nodes have>` |

## Done when

```sh
mockyard status       # exit 0 and `environment <name>: healthy`
```

and the test that failed passes.
