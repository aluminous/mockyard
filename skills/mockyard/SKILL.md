---
name: mockyard
description: Drive Mockyard, the Kind-based test environment for CI/CD flows (real Kubernetes, Argo Rollouts, Istio and Jenkins; emulated GitHub Enterprise and Spinnaker; Python mocks of internal services). Use when writing or editing a mockyard.yaml, setting up or fixing a local multi-cluster test environment, mocking an internal HTTP service an application calls (from a recorded proxy capture, an OpenAPI file or source code), when tests get 501 responses from a mock, when `mockyard up` or `mockyard status` fails, or when writing tests with the `yard` pytest fixture.
---

# Mockyard

Mockyard runs a test environment declared in `mockyard.yaml`: Kind clusters (a hub for the
application, target clusters for deployments, or one cluster for both), emulated GitHub
Enterprise and Spinnaker in the hub, and project mocks under `mocks/<name>/`. Tests use the
`yard` pytest fixture. The `mockyard` command is installed in the project (`mockyard --version`).

## Read the docs of the installed version

```sh
mockyard docs topics                 # list topics, workflows first
mockyard docs <topic>                # print a page, e.g. mockyard docs workflows/troubleshoot
mockyard docs <topic>#<section>      # print one section
mockyard docs search <words>         # find the section that mentions an error message
mockyard docs <topic> --grep <pattern>   # lines of one page, each under the command for its section
```

A large reference page prints its introduction and table of contents, not the page: run the
command listed for the section you need, or find a key or an error message with `mockyard docs
<topic> --grep <pattern>`. Piping the table of contents into `grep` finds only headings.
`--full` prints the whole page.

If `mockyard` is not on PATH, read `references/<topic>.md` in this skill's folder instead
(`references/index.md` lists the topics). Do not answer from memory: follow the page.

## Pick the workflow

| Situation | Run |
|---|---|
| Not sure where to start | `mockyard docs workflows/start-here` |
| No `mockyard.yaml` yet; build an environment from a description | `mockyard docs workflows/new-environment` |
| Change clusters, hostnames, versions, contexts, images, Jenkins labels, egress | `mockyard docs workflows/edit-topology` |
| Run an image built locally with `podman build`; rebuild and restart a workload | `mockyard docs workflows/local-image` |
| Run the application as a local process against `serve all` (no cluster), with its real `http://`/`https://` URLs, and check what it called | `mockyard docs workflows/local-app` |
| Run or debug the application on this machine (IDE, debugger) against the environment | `mockyard docs workflows/run-on-laptop` |
| Fake an internal service; a mock answers 501; record a real service | `mockyard docs workflows/add-a-mock` |
| GHES needs a real git repository's branches and tags (`source:` in `ghes.yaml`) | `mockyard docs workflows/ghes-source-repo` |
| `mockyard up` fails, `status` is UNHEALTHY, the environment misbehaves | `mockyard docs workflows/troubleshoot` |
| Tests see data an earlier test left in the application (its database, caches, config): write its reset hook | `mockyard docs workflows/reset-the-app` |
| Write a test against the environment | `mockyard docs testing` |

Each workflow is a numbered list of commands and edits. Do the steps in order. When a command
prints `hint:`, do what the hint says.

## Done-checks

A task is done only when its check passes; run it and read the result.

| Task | Check |
|---|---|
| Topology written or edited | `mockyard topology check` exits 0, and its summary matches the request (no machine needed) |
| Environment up | `mockyard status` exits 0 and prints `environment <name>: healthy` (before `up`: `mockyard doctor` shows no `FAIL`) |
| Mock written | `mockyard mock check <name> --strict` exits 0 (it fails without self-tests for handlers you wrote, and on a captured tape); and `mockyard mock calls <name> --unmatched` exits 0 after the application's calls reached the served mock: its tests, or, when the application cannot run here, the same requests sent with `curl` to the mock served by `mockyard mock run --detach` (say the application itself was not run). Fix the mock until it exits 0; never restart the host to clear it. `mockyard mock accept` only when the recorded values are everything the application can send; say so in the report |
| Mock host started | start it with `mockyard mock run --detach` (returns once it answers); `mockyard mock stop` (exit 0) when you are done with it |
| Problem fixed, an environment runs here (`mockyard status` answers for it) and the user asked for the fix | apply it yourself with the command that keeps the clusters and their state: `mockyard up` for new `images:` entries, `mockyard wire` for mocks, hostnames, kubeconfigs and setup manifests, `mockyard config push` for emulator config files, `mockyard reload <workload>` for a rebuilt local image (`mockyard docs workflows/edit-topology` lists every section). Then the failing thing works and `mockyard status` is healthy |
| Problem fixed in a file, and no environment runs here or the user asked only for the file change | `mockyard topology check` exits 0; tell the user which command applies it |

## Safety rules

- Delete only what this topology created: `mockyard down` with this repository's file. Never
  delete other Kind clusters, containers, volumes or the Podman machine.
- `mockyard down` deletes the clusters and everything in them (emulator repositories, pull
  requests, pipeline executions), so the user loses state they may still need. On an
  environment you did not create in this task, run it only with the user's word, also when a
  message says to recreate (`up` refusing with `exists with a different topology`); when you
  cannot ask, stop and report what needs the recreate and why. Do not edit clusters by hand.
- Every image a pod uses goes under `images:` (pinned, or `local:` for one built with
  `podman build`); nodes pull only from the environment's registry proxy.
- Never leave `proxy:` (a real service) in a mock: `mockyard mock capture <name> --write
  --drop-proxy` when recording is done.
- No real secrets in recordings, stubs, config or tests.
- Ask the user before changing their machine (Podman machine settings, memory, rootful mode).
