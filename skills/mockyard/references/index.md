# Mockyard docs topics

<!-- Generated from Mockyard's docs/ by `mockyard skill install` or scripts/sync_skill_docs.py; do not edit. -->

Each topic is the file `<topic>.md` in this folder; with Mockyard installed, `mockyard docs <topic>` prints the same page.

| Topic | Summary |
|---|---|
| [workflows/start-here](workflows/start-here.md) | Use this page first |
| [workflows/new-environment](workflows/new-environment.md) | Use this when the repository has no `mockyard.yaml` yet and you are asked to set up a test environment from a description ("a hub and two... |
| [workflows/edit-topology](workflows/edit-topology.md) | Use this to change an existing `mockyard.yaml` |
| [workflows/add-a-mock](workflows/add-a-mock.md) | Use this when asked to "add a mock of `the-service` that `my-app` calls", when tests get a `501` from a mock (`mockyard: mock 'x' has no... |
| [workflows/troubleshoot](workflows/troubleshoot.md) | Use this when `mockyard doctor` prints `FAIL`, `mockyard up` ends with `error:`, `mockyard status` says `UNHEALTHY`, or tests fail agains... |
| [workflows/ghes-source-repo](workflows/ghes-source-repo.md) | Use this when the application under test reads a git repository at runtime (templates, pipeline libraries) and expects that repository's... |
| [workflows/jenkins-project](workflows/jenkins-project.md) | Use this when the project is Jenkins itself, or something Jenkins runs |
| [workflows/local-app](workflows/local-app.md) | Use this when the application runs as a plain process on this machine (no cluster) and calls services by their real URLs, `http://` or `h... |
| [workflows/local-image](workflows/local-image.md) | Use this when you build your application's image yourself (`podman build -t ...` from a Dockerfile) and want the environment to run that... |
| [workflows/push-registry](workflows/push-registry.md) | Use this when something under test pushes an image (a Jenkins pipeline or your application building and publishing one) and the test chec... |
| [workflows/reset-the-app](workflows/reset-the-app.md) | Use this when tests see what an earlier test left in the application under test |
| [workflows/run-on-laptop](workflows/run-on-laptop.md) | Use this when you want to debug your application (Python) from your IDE or shell while the environment runs in the clusters |
| [dev-bridge](dev-bridge.md) | `mockyard dev` runs one Deployment's process on this machine (from a shell, or an IDE under a debugger) while the environment keeps runni... |
| [fetch](fetch.md) | Every byte Mockyard needs from outside (container images, Kind and tool binaries, Helm charts, Jenkins plugins, Python wheels) comes thro... |
| [FIDELITY](FIDELITY.md) | Every behaviour the emulators imitate is listed here with its evidence. |
| [ghes](ghes.md) | A GitHub Enterprise Server 3.16 stand-in for tests |
| [jenkins](jenkins.md) | Jenkins stays real in Mockyard |
| [legacy](legacy.md) | The `legacy` profile reproduces the old production platform |
| [mocks](mocks.md) | A project mock stands in for an internal HTTP service the application under test calls. |
| [offline](offline.md) | Mockyard can bring an environment up with no network access at all once its inputs are in a bundle, and it shows (or stops) anything insi... |
| [performance](performance.md) | Measured on the reference machine (macOS arm64, Podman 5 applehv VM with 5 CPUs and about 10 GiB, rootful), with the instrumentation desc... |
| [reference-scenario](reference-scenario.md) | The reference scenario is the end-to-end proof that Mockyard does its job |
| [runtime](runtime.md) | This is the interface emulators, the `yard` fixture and the CLI code against. |
| [serve](serve.md) | The hub runs as one Pod with one container per process, sharing `localhost` |
| [skill](skill.md) | Mockyard's documentation reaches coding agents three ways, all from this `docs/` folder |
| [spinnaker](spinnaker.md) | A Gate-shaped API that stores v2 pipeline templates and pipelines, runs a declared subset of stages with real side effects (HTTP webhooks... |
| [spinnaker-expressions](spinnaker-expressions.md) | The emulator evaluates `${...}` in pipeline JSON the way Spinnaker 1.25.4 does |
| [standin](standin.md) | A small service that plays the owner's release backend in Mockyard's own end-to-end tests. |
| [testing](testing.md) | Installing mockyard registers a pytest plugin (entry point `pytest11: mockyard`). |
| [tls](tls.md) | An application that calls `https://api.vendor.test` reaches a Mockyard mock the same way it reaches one over plain HTTP |
| [topology](topology.md) | A topology file declares one Mockyard environment |
