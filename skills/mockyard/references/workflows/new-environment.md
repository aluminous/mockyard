# New environment

Use this when the repository has no `mockyard.yaml` yet and you are asked to set up a test
environment from a description ("a hub and two target clusters", "one cluster with our app,
GHES and Spinnaker", "Jenkins pipelines against fake services"). The result is a
`mockyard.yaml` at the repository root, a running environment and one passing test.

You need: Mockyard installed in the project (`mockyard --version` works), Podman or Docker
running, `kubectl`, `helm`, `git` and `curl` on `PATH`. Run every command from the repository
root.

## Steps

1. **Check the machine.**

   ```sh
   mockyard doctor
   ```

   Without a topology it assumes three clusters. Every `FAIL` line names what to fix (the
   runtime is not reachable, memory too small, the workspace not visible inside the Podman VM);
   `WARN` lines do not block. Fix the `FAIL` lines first (`mockyard docs workflows/troubleshoot`).

2. **Choose the shape** from the description. When it says nothing, use one cluster: it comes up
   faster and needs about a third of the memory.

   | Description says | Clusters | Closest file in the Mockyard repository's `examples/` |
   |---|---|---|
   | nothing about clusters; a fast local loop | one, roles `[hub, target]` | `reference/mockyard-single.yaml` |
   | a hub plus target clusters, deploys to several clusters | `hub` + `target-a`, `target-b` | `reference/mockyard.yaml` |
   | Jenkins pipelines | one hub with `jenkins:` | `jenkins/mockyard.yaml` |
   | the old platform: Kubernetes 1.21, Istio 1.10 | any, `profile: legacy` | `reference/mockyard-legacy-single.yaml`, `reference/mockyard-legacy.yaml` |
   | old and new versions side by side | mixed profiles | `reference/mockyard-mixed.yaml` |
   | only clusters and cross-cluster names, no emulators | as described | `topologies/single-cluster.yaml`, `topologies/three-cluster.yaml` |

3. **Write `mockyard.yaml`.** If you have the Mockyard repository, copy the closest example and
   every file it names (`target_setup`, `hub_setup`, `emulators.config` and the files under
   them). Otherwise copy the matching block of `mockyard docs topology#minimal-topologies`.
   Set `name:` to a short lowercase name (the clusters become `my-<name>-<cluster>`). Create
   the folders the file names:

   ```sh
   mkdir -p mocks mockyard-config
   ```

4. **Wire the application under test.** Add only what the application needs; every key is
   listed in `mockyard docs topology#keys`:

   | The application... | Add |
   |---|---|
   | runs in the hub from its own image | the image under `images:` (pullable from a registry by the host: `podman pull <ref>` works), its manifests under `hub_setup:` (`mockyard docs topology#hub-setup`) |
   | is driven by tests through its Service | `app: {name, namespace, service, port, health: /healthz}` (`mockyard docs topology#the-application-under-test`) |
   | reads other clusters through a kubeconfig with fixed context names | `kubeconfigs:` with `contexts: {<context>: <cluster key>}` (`mockyard docs topology#kubeconfigs-for-the-hub`) |
   | calls other clusters as its own least-privilege ServiceAccount, from a token and CA file | the same entry with `service_account:`, `rbac:` (inline `rules` or your own `role`) and `files: <secret>`; `mockyard kubeconfig --can-i` after a 403 (`mockyard docs topology#least-privilege-credentials`) |
   | must be reachable from the targets under a hostname | `expose:` with `node_port` 30000-32767 and `hostnames:` (`mockyard docs topology#exposed-hub-services`) |
   | calls internal HTTP services | a mock per service: `mockyard docs workflows/add-a-mock`; over `https://` the hostname claim is enough, and the application's manifest mounts ConfigMap `mockyard-ca` and sets the variable its runtime reads (`mockyard docs tls#in-a-cluster`) |
   | has a project mock that the target clusters call | `mounts: {mocks: mocks}` and `emulators: {expose_to_targets: [<mock name>]}` (`mockyard docs topology#emulators`) |
   | talks to GitHub Enterprise | `mockyard-config/ghes.yaml` (`mockyard docs ghes#configuration-configghesyaml-component-ghes`) |
   | uses Spinnaker | `spinnaker: {accounts: {<account>: <cluster key>}}` (`mockyard docs topology#spinnaker-accounts`) |

   Leave a section out rather than guessing; it can be added later
   (`mockyard docs workflows/edit-topology`). `mockyard docs topology#keys` lists every key.

5. **Check the file** without a machine and without creating anything:

   ```sh
   mockyard topology check
   ```

   Each mistake is one `error:` line with its key and the fix, for example
   `clusters.main.colour: unknown key` or `emulators.expose_to_targets: unknown component or
   mock 'ledgr'`. Fix them and run it again until it exits 0. Then compare the summary it
   prints (clusters, kube contexts, exposed hostnames, what targets reach) with the
   description you were given. `mockyard docs topology#checking-a-topology` lists what it
   checks.

6. **Bring it up** (about 1-2 minutes; the first run downloads images and binaries). If you
   were asked only to write the topology, stop after step 5: `mockyard topology check` exiting
   0 is done.

   ```sh
   mockyard doctor     # the machine for this topology: no FAIL line
   mockyard up
   ```

   It prints `environment <name> created in <n>s`. If it fails, read the `error:` and `hint:`
   lines and go to `mockyard docs workflows/troubleshoot`.

7. **Check it:**

   ```sh
   mockyard status
   ```

8. **Write the first test**, `tests/test_environment.py` (the `yard` fixture comes with
   Mockyard; pytest must be installed; `mockyard docs testing#the-yard-object`). Replace `main` with your cluster key; drop the `yard.app`
   line if the topology has no `app:`:

   ```python
   def test_environment_answers(yard):
       assert yard.cluster("main").kubectl("get", "nodes")
       assert yard.app.get("/healthz").status_code == 200
   ```

   ```sh
   pytest tests/test_environment.py --mockyard-backend cluster \
       --mockyard-topology mockyard.yaml --mockyard-no-up
   ```

## Done when

- `mockyard topology check` exits 0 (the file; the only check when you were asked for the file
  alone);
- `mockyard status` exits 0 and prints `environment <name>: healthy`;
- the test of step 8 prints `1 passed`.

Then put `.mockyard/` and `.tools/` in `.gitignore` (the environment's state and caches), and
stop the environment when you are done for now: `mockyard down` (`up` brings it back).
Several topology folders on one machine: `export MOCKYARD_CACHE=~/.cache/mockyard` lets them
share one download cache (safe for concurrent runs) instead of one `.tools/cache` per folder.
