<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/mockyard-logo-dark.svg">
    <img src="docs/images/mockyard-logo-light.svg" alt="Mockyard" width="420">
  </picture>
</h1>

Mockyard runs a whole release environment on your machine, so you can test the software that
drives your releases. Kubernetes, Argo Rollouts, Istio and Jenkins are real. Spinnaker, GitHub
Enterprise Server and your internal services are replaced by small emulators that your tests can
control and inspect.

For example, this test merges a pull request and checks that your release service deployed it to
both clusters:

```python
def test_merge_is_released(yard):
    repo = "acme/release-app"
    yard.github.create_branch(repo, "feature")
    yard.github.commit(repo, {"README.md": "New release"}, branch="feature")
    pr = yard.github.open_pr(repo, head="feature")
    yard.github.merge_pr(repo, pr["number"])

    yard.spinnaker.wait_for_execution("release-app", expected_status="SUCCEEDED")
    for name in ("target-a", "target-b"):
        yard.cluster(name).wait_rollout("release-app", namespace="release-app")
```

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/stack-dark.svg">
    <img src="docs/images/stack-light.svg" alt="The Mockyard stack, top to bottom. Yours: your application and tests. Emulated: Spinnaker, GitHub Enterprise, project mocks. Real: Jenkins, Argo Rollouts, Istio. Clusters: a hub and targets on Kind. Built in: HTTPS, images, egress, state. Host: Podman or Docker." width="800">
  </picture>
</p>

## What is emulated

| Emulator | Covers | Does not cover |
|---|---|---|
| [Spinnaker](docs/spinnaker.md) 1.25 | Gate API, v2 pipeline templates, expressions, common stages, Echo events. Deploy stages run real `kubectl` against your clusters. | Some stage types, such as `scaleManifest` and `jenkins`; scheduled triggers |
| [GitHub Enterprise Server](docs/ghes.md) 3.16 | About 150 REST operations, git over HTTP, Apps, webhooks, checks, branch protection | GraphQL, git over SSH, forks, Actions |
| [Project mocks](docs/mocks.md) | Any HTTP service you describe in a few lines of Python or YAML | |

The real components come in two sets of versions, which you can mix:
Kubernetes 1.31 with Argo Rollouts 1.8 and Istio 1.25, or
[the legacy set](docs/legacy.md), Kubernetes 1.21 with Argo Rollouts 1.4 and Istio 1.10.
[Jenkins](docs/jenkins.md) is optional.

## How fidelity is checked

Every emulated behaviour is listed in the [fidelity ledger](docs/FIDELITY.md) with the evidence
for it. The evidence depends on the emulator:

| Emulator | Checked against | By |
|---|---|---|
| Spinnaker | Recordings of a real Spinnaker 1.25.4 | Replaying the recorded scenarios and comparing executions, webhook calls and events |
| GitHub Enterprise Server | GitHub's published API description for 3.16, not a real server | Validating the emulator's responses against its schemas |
| Project mocks | Your recordings of the real service, or its OpenAPI description | `mockyard mock check`, in seconds and without a cluster |

Behaviour without evidence is marked *assumed* in the ledger. That is about one in seven Spinnaker
entries and one in three GitHub entries. A call that an emulator does not support fails with a
`501` that names what is missing.

## What you need

macOS (arm64) or Linux, with Podman or Docker, `kubectl`, `helm`, `git`, `curl` and
[`uv`](https://docs.astral.sh/uv/).

| | Memory | Disk | Start time |
|---|---|---|---|
| Emulators only, no containers | about 100 MB | | seconds |
| One cluster | 3 GB | 2 GB | 1 minute |
| One cluster with Jenkins | 3.5 GB | 2.2 GB | 1 minute |
| Three clusters (a hub and two targets) | 4.5 GB | 4 GB | 1 minute |

The cluster figures were [measured](docs/performance.md) in a Podman VM with 5 CPUs and 10 GB of
memory, the recommended size. The first start also downloads about 700 MB. After that, an
environment can run [with no network](docs/offline.md).

## Try it

The [reference scenario](docs/reference-scenario.md) is a complete release flow with a stand-in for
your application:

```bash
uv sync --extra dev
uv run mockyard doctor -f examples/reference/mockyard.yaml --workspace .   # checks your machine
uv run mockyard up -f examples/reference/mockyard.yaml --workspace .
uv run mockyard status -f examples/reference/mockyard.yaml --workspace .
```

Then [release something](docs/reference-scenario.md#running-it-by-hand) and watch the state files
change under `.mockyard/reference/share/state/`. To remove the environment:

```bash
uv run mockyard down -f examples/reference/mockyard.yaml --workspace .
```

## Documentation

Begin with [Start here](docs/workflows/start-here.md), which points to a guide for each task.
`mockyard docs` shows the same pages in the terminal, and `mockyard skill install` gives them to a
[coding agent](docs/skill.md).

- **Set up:** [describe your environment](docs/topology.md) in one `mockyard.yaml`,
  [add a mock](docs/workflows/add-a-mock.md), [troubleshoot](docs/workflows/troubleshoot.md)
- **Test:** [write tests](docs/testing.md), [read state and calls](docs/runtime.md)
- **Develop:** run your service [on your laptop, under a debugger](docs/dev-bridge.md), as if it
  were in the cluster, or [with no cluster at all](docs/workflows/local-app.md)
- **Network:** [HTTPS](docs/tls.md), [offline use and outbound traffic](docs/offline.md)

## Development

```bash
uv sync --extra dev
uv run pytest           # no cluster needed, about 10 minutes
uv run pytest packages/emulators   # the emulators only, about 4 minutes
uv run ruff check .
```

After editing `docs/`, run `uv run python scripts/sync_skill_docs.py`. Tests that create real
clusters are in `tests/live/`; run one file at a time with
`MOCKYARD_LIVE=1 uv run pytest -m live tests/live/<file>.py`.
