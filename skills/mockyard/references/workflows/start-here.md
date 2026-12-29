# Start here

Use this page first: it says what Mockyard is, which workflow fits the task, the commands every
workflow builds on, and the rules that prevent damage. Read any page with
`mockyard docs <topic>`; list them with `mockyard docs topics`; search with
`mockyard docs search <words>`. A large reference page prints its table of contents: read the
section you need (`mockyard docs mocks#recordings-recordingsyaml`), or find lines with
`mockyard docs <topic> --grep <pattern>`.

## What Mockyard is

1. A test environment for CI/CD flows, declared in one file, `mockyard.yaml`, in your repository.
2. Real Kind clusters (Kubernetes, Argo Rollouts, Istio, optionally Jenkins): one hub cluster
   for your application, plus target clusters (or one cluster that is both).
3. Emulated GitHub Enterprise Server and Spinnaker, running in the hub, with their state
   written as YAML files under `.mockyard/<env>/share/state/`.
4. Project mocks: small Python mocks of the internal HTTP services your application calls,
   under `mocks/<name>/`, checked without a cluster.
5. Tests drive all of it through the `yard` pytest fixture.

## Which workflow

| Situation | Read |
|---|---|
| No `mockyard.yaml` yet; set up an environment from a description | `mockyard docs workflows/new-environment` |
| Change clusters, hostnames, versions, contexts, images, Jenkins labels, egress | `mockyard docs workflows/edit-topology` |
| Run your own image built with `podman build` (rebuild, restart, the new build runs) | `mockyard docs workflows/local-image` |
| Run your application as a process on this machine against `serve all` (no cluster), calling real `http://`/`https://` URLs, and check what it called | `mockyard docs workflows/local-app` |
| Debug your application from the IDE or shell on this machine while the environment runs in the clusters | `mockyard docs workflows/run-on-laptop` |
| A pipeline or your application pushes an image and the test checks it (the registry proxy is read-only) | `mockyard docs workflows/push-registry` |
| The application reads a real git repository (templates, libraries) and needs its branches and tags in GHES | `mockyard docs workflows/ghes-source-repo` |
| Jenkins pipelines, shared libraries or jobs run against the environment | `mockyard docs workflows/jenkins-project` |
| Tests get `501` from a mock, or you need to fake service X | `mockyard docs workflows/add-a-mock` |
| You can reach the real service and want to record it | `mockyard docs workflows/add-a-mock` (start A: record through the proxy) |
| Tests see what an earlier test left in your application (database rows, caches, config) | `mockyard docs workflows/reset-the-app` |
| `mockyard up` failed, `status` says `UNHEALTHY`, or the environment misbehaves | `mockyard docs workflows/troubleshoot` |
| Write a test against the environment | `mockyard docs testing#the-yard-object` (Argo Rollouts: `mockyard docs testing#rollouts-in-tests`) |

## Commands everything builds on

Run them from the folder that holds `mockyard.yaml` (or pass `-f <file>`). Each takes `--json`.

| Command | What it does | Good result |
|---|---|---|
| `mockyard topology check` | validates `mockyard.yaml` without a machine and summarises it | exit 0, `ok: the topology is valid` |
| `mockyard doctor` | checks this machine for the topology: container runtime, memory, tools | exit 0, no `FAIL` line |
| `mockyard up` | creates the environment (about 1-2 min), or re-applies everything to a running one | exit 0, `environment <name> created` or `already running; wiring re-applied` |
| `mockyard status` | health of every cluster and of the wiring | exit 0, `environment <name>: healthy` |
| `mockyard wire` | re-applies wiring only (faster than `up`) | exit 0 |
| `mockyard down` | deletes this environment's clusters and network | exit 0 |
| `mockyard reload <workload>` | runs the current local build of a workload's image | exit 0, `... Ready in <s>s` |
| `mockyard dev <name> -n <ns> -- <command>` | runs a Deployment's process on this machine; Ctrl-C restores it | `... is served from this laptop, taken over in <s>s` |
| `mockyard kubectl <cluster> -- <args>` | kubectl against one cluster (cluster = key under `clusters:`) | |
| `mockyard kubeconfig --secret [<ns>/<secret>]` | prints a kubeconfig for local tools with a `kubeconfigs` entry's own context names and tokens (`kubectl --kubeconfig <path> --context target-a ...`) | a path under `.mockyard/<env>/kubeconfig/` |
| `mockyard mock check <name>` | validates a project mock in under a second | exit 0 |
| `mockyard mock stop` | stops a host started with `mockyard mock run` (no `kill` needed) | exit 0, `stopped the mock host at ...` |

When an error ends with a `hint:` line, do what the hint says first.

## Rules that prevent damage

- **Only delete what you created.** `mockyard down` deletes only the environment of the
  topology file you pass. Never delete other Kind clusters, containers, Podman machines or
  volumes: other environments may be running.
- **Environments are recreate-only.** A change to `clusters`, profiles, components, subnets,
  `runtime`, `mounts` or `istio` needs `mockyard down` then `mockyard up`. `up` refuses with
  `exists with a different topology` instead of changing a running environment.
- **Every image a pod uses is declared under `images:`** (pinned, or `local:` for one you
  build). Nodes pull only from the environment's registry proxy, which refuses anything else;
  `status` fails with `images: pod <ns>/<pod> asked for image <ref>, which is not declared`.
- **Do not leave a proxy to a real service enabled.** A mock's `proxy:` forwards unmatched
  calls to the real service; remove it when the recording is done
  (`mockyard mock capture <name> --write --drop-proxy`). `mock check` warns `proxy_enabled`.
- **No real secrets** in recordings, stubs, config or tests. Recorded bodies are kept as received.
- **One environment at a time** on a laptop: clusters are memory-bound (`mockyard doctor`
  prints the budget).

## Done when

The workflow page you followed ends in its own "Done when" check. For the environment as a
whole: `mockyard status` exits 0 and prints `environment <name>: healthy`.
