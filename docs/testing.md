# Writing tests with `yard` (`mockyard.testing`)

Installing mockyard registers a pytest plugin (entry point `pytest11: mockyard`). A test that
takes the `yard` fixture gets a stack at baseline: the GHES emulator seeded from your config,
your project mocks loaded, a fresh epoch in the journal. Sessions that never request `yard`
start nothing.

## A worked example

Project layout (this is `tests/testing/project/`, which the test suite runs as written):

```
config/ghes.yaml               users, org acme, a seeded repo, App 301 (pull_request webhooks)
config/ghes/repos/acme/seeded/ seed tree of acme/seeded
mocks/receiver/mock.yaml       the application's webhook receiver
mocks/receiver/mock.py         checks X-Hub-Signature-256 against the App's secret
pytest.ini                     [pytest] mockyard_config = config
test_worked_example.py
```

`config/ghes.yaml` (reference: `docs/ghes.md`):

```yaml
enterprise: {slug: acme-ent, hostname: ghes.acme.test}
users: [{login: admin, site_admin: true, tokens: [ghp_admin_sample_token]}]
organizations: [{login: acme, members: [admin]}]
repositories: [{owner: acme, name: seeded, seed: repos/acme/seeded}]
apps:
  - id: 301
    slug: ci-bot
    owner: acme
    webhook: {secret: whsec-demo}
    events: [pull_request]
    permissions: {metadata: read, contents: write, pull_requests: write}
    installations: [{id: 401, account: acme}]
```

`mocks/receiver/mock.py` (reference: `docs/mocks.md`):

```python
import hashlib, hmac
from mockyard.mocks import Mock

SECRET = b"whsec-demo"
mock = Mock("receiver")

@mock.post("/hook")
async def hook(request):
    body = await request.body()
    expected = "sha256=" + hmac.new(SECRET, body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, request.headers.get("x-hub-signature-256", "")):
        return {"error": "bad signature"}, 401
    return {"ok": True, "event": request.headers.get("x-github-event")}
```

`test_worked_example.py`:

```python
APP_ID = 301

def test_pull_request_webhook_reaches_the_receiver(yard):
    gh = yard.github
    repo = f"acme/{yard.unique_name('demo')}"
    gh.create_repo(repo, {"README.md": "# demo\n", "app/main.py": "print('hi')\n"})
    gh.set_app_webhook(APP_ID, yard.mocks.url("receiver", "/hook"))

    gh.create_branch(repo, "feature")
    gh.commit(repo, {"app/main.py": "print('hello')\n"}, branch="feature", message="Say hello")
    pr = gh.open_pr(repo, head="feature", title="Say hello")

    delivery = gh.wait_for_delivery(event="pull_request", action="opened", app_id=APP_ID)
    assert delivery["status_code"] == 200          # the mock accepted the signature

    [call] = yard.wait_until(
        lambda: yard.mocks.service("receiver").requests(method="POST", path="/hook"),
        description="the pull_request webhook at the receiver mock",
    )
    assert call.headers["x-github-event"] == "pull_request"
    assert call.body["action"] == "opened" and call.body["number"] == pr["number"]
    assert call.status == 200 and call.response_body == {"ok": True, "event": "pull_request"}

    owner, name = repo.split("/")
    pull = yard.state.read("ghes", "repos", owner, name, "pulls", pr["number"])
    assert pull["title"] == "Say hello" and pull["state"] == "open"
    assert pull["deliveries"]

    opened = yard.events.wait_for(kind="ghes.pull_request.opened", where={"number": pr["number"]})
    assert opened.test == yard.test_id
```

`pytest` runs it: the plugin starts `mockyard serve all` once for the session, resets before
the test, and stops it at the end. The webhook URL points at the mocks port with the path
prefix `/_/receiver`; in a cluster the App would use the mock's hostname
(`http://receiver/hook`) instead. `set_app_webhook` lasts until the next reset (reset restores
the configured webhook), so each test points it where it wants.

## The `yard` object

| Attribute | What |
|---|---|
| `yard.github` | GHES: `create_repo("owner/name", files)` (mapping or directory: the first commit), `commit(repo, files, branch=, message=)` (`None` deletes a path), `create_branch`, `branch_sha`, `open_pr`, `pull`, `merge_pr`, `close_pr`, `comment`, `installation_token(app_id, installation_id)`, `set_app_webhook`, `deliveries(event=, action=, app_id=, status=)`, `wait_for_delivery(...)`, `drain_webhooks`, `redeliver`, `ping`, `api(method, path)`, `api_url`, `clone_url(repo, token=)`, `url`; `.admin` is the underlying `GhesAdmin` |
| `yard.ghes` | the GHES admin client (`GhesAdmin`): `fault(...)` (`preset="rate_limited"`, ...), `clear_faults()`, `calls(...)`, `repos()`; [Faults](#faults) |
| `yard.mocks` | `MocksClient` (`service(name).expect(...)`, `proxy(...)`, `requests()`, `verify()`, faults; `docs/mocks.md`) plus `url(name, path)` and `base_url` |
| `yard.events` | the journal: `wait_for(kind=, source=, where=, since=, timeout=)` returns the first matching `Event` (long-poll), `list(...)`, iteration, `since()` (a marker: pass it as `since=` to ignore earlier events). Default start: this test's reset. `kind`/`source` take globs (`ghes.pull_request.*`); `where` is a callable on the event or a mapping of dotted `data` keys (plus `entity`, `test`, `correlation`) |
| `yard.state` | `path` (the `state/` directory), `read(entity)` (parsed YAML, after flushing every sink and waiting for the projector), `wait(entity, predicate=, timeout=)`, `file(entity)`, `sync()`, `entity(entity)` and `entities(prefix)` through the admin API (strongly consistent; no files). An entity is `"ghes/repos/acme/app"` or raw parts `("ghes", "repos", "acme", "app")` |
| `yard.wait_until(probe, predicate=, description=, timeout=10, interval=0.1)` | returns the value; raises `WaitTimeout` (an `AssertionError`) with the description and the last value or exception |
| `yard.timings` | where the session's time goes: `session_setup` (attach or bring-up, port-forwards, health), `to_first_body`, `resets` (each with control's phases, the app's reset and quiet period), `reset_stats()`, per test `tests[<id>]` (`setup`, `body`, `teardown`, `waits` = time inside `wait_*` helpers during the body), `to_dict()`, `tree()` (docs/performance.md) |
| `yard.reset()`, `yard.epoch`, `yard.test_id`, `yard.unique_name(prefix)` | another reset mid-test; the current epoch; the pytest node id; `<prefix>-<hash of the test id>-<n>`, the same on every run |
| `yard.cluster(name)` | cluster backend: one cluster by topology key (`hub`, `target-a`): `apply`/`delete` (dict, list, YAML text or a Path), `wait_deployment`, `rollout(name, namespace=)` (a probe: `state()` with phase, paused, stable/canary/old ReplicaSets with ready counts and scale-down deadlines, VirtualService route weights; `wait_paused`, `wait_phase`, `promote`, `abort`), `wait_rollout`, `kubectl(*args)` (stdout), `get`, `undeclared_images()` (images a pod asks for that are not declared under `images:`, from the registry proxy's records: each has `pod`, `image`, `message()`), `egress_attempts()` (attempts to reach outside the environment: destination, kind, port, protocol, source namespace/pod, count, first/last seen, blocked; docs/offline.md), `unreachable()` (a context manager: the cluster's node is paused for the block, so its API server and pods stop answering; resumed on exit and on failure), `pause()`/`resume()`/`paused`, `kubeconfig`. Other backends raise `NotYetAvailable` |
| `yard.jenkins` | cluster backend with a `jenkins:` topology section: the real Jenkins. `run(job, parameters=, timeout=, expected_result="SUCCESS")` -> `JenkinsBuild` (`number`, `result`, `console`, `artifacts()`, `artifact(path)`), `wait_for_build(job, after=)`, `latest_build_number`, `create_branch_job(repo, branch, ...)`, `list_jobs`, `wait_for_job`, `inspect_job`, `assert_job`, `configure_library`, `list_libraries`, `create_credential`; see docs/jenkins.md. Elsewhere raises `JenkinsUnavailable` |
| `yard.spinnaker` | the Spinnaker emulator's Gate API (when `config/spinnaker/` or the topology's `spinnaker:` exists): `ensure_application`, `save_template`, `save_pipeline`, `trigger`, `execution(id)`, `executions(app, pipeline=)`, `wait_for_execution(app, pipeline=, excluding=, timeout=, expected_status=)` -> `SpinnakerExecution` (`status`, `stages()`, `stage(name or refId)`, `assert_stage`, `events()` = Echo deliveries, `applied()` = the ledger), `cancel`, `check(doc)`, `applied(account=)`, `echo(execution=)`, `fault(...)`, `clear_faults()`, `calls(method=, path=, status=)` ([Faults](#faults)), `gate` (the httpx client); docs/spinnaker.md |
| `yard.app` | cluster backend with a topology `app:` section: the application under test through a supervised port-forward to its Service. `url`, `get/post/put/patch/delete/request(method, path, **httpx kwargs)`, `json(method, path)` (parsed 2xx body, else `AppError`), `wait_healthy(timeout=)`, `reset()`, `in_cluster_url`. Elsewhere raises `BackendError` |

Use the admin API (`yard.events`, `yard.state.entity`) for assertions; read files
(`yard.state.read`) when the file is what you care about (what a person or agent will see).

## Reset order

`yard.reset()` (run before every test by the fixture) resets in this order, each step complete
before the next:

0. **Paused clusters** a test left paused (`yard.cluster(key).pause()` without `resume()`)
   are resumed, so Spinnaker's reset can delete what it applied there.
1. **Jenkins** (topology `jenkins:`): jobs, libraries and credentials back to baseline.
2. **Control's reset** (`POST /__admin/reset`, docs/serve.md): **Spinnaker first**: cancel
   running executions, delete every object they applied from the target clusters through the
   applied-objects ledger (namespaces only if the emulator created them) and wait until each is
   gone, re-seed; then **GHES** (back to the seed) and **mocks**; then the journal quiesces,
   the epoch is bumped (the old state tree moves to `state/history/epoch-<n>/`) and the
   baseline entities are written.
3. **The application under test** (topology `app.reset`): POST its reset path, wait
   `app.reset_quiet` seconds (default 2: Rollouts notifications and other calls of the old
   epoch that were already in flight land now), then POST the reset again so whatever arrived
   in between is discarded. The app's reset must therefore be idempotent. Mocks are not
   reset again: a call the application makes to a mock in this window gets the new epoch's
   answer (often a 501), and the end-of-test verification ignores it (it counts only calls
   after the last one recorded when the reset finished). State such a call changes in a mock
   is not undone.

Spinnaker goes first so no pipeline is still fetching manifests from GHES or calling the
application while those reset; the app goes last because the emulators' reset (deleting the
Rollouts) is what produces its late notifications.

## Faults

Every service takes the same faults (docs/runtime.md, "Service capabilities"; keys in
docs/mocks.md, "Faults"); each call returns an `InjectedFault` (a dict; `.clear()`,
`.refresh()`, a context manager); the next reset clears them:

```python
def test_trigger_is_not_repeated_when_the_answer_is_lost(yard):
    yard.spinnaker.fault(method="POST", path="/pipelines/{app}/{name}", drop=True, times=1)
    run_release(yard)                    # Gate starts the execution; the tool hears nothing
    assert len(yard.spinnaker.executions("shop")) == 1
    yard.ghes.fault(preset="bad_credentials", path="/api/v3/repos/**")   # 401
    yard.mocks.service("prometheus").fault(status=503, times=3)          # a 5xx burst
    with yard.cluster("target-b").unreachable():                         # region gone
        ...
```

Injected statuses look native (Gate's or GitHub's error JSON and headers; a mock's
`@mock.fault_response`). `yard.ghes.calls()` and `yard.spinnaker.calls()` list what was
called since the reset, like `yard.mocks.service(name).requests()`. `unreachable()` pauses
the cluster's node container (API server and pods stop answering; the hub is refused); a
cluster left paused is resumed by the next reset, the session end and the backend's start.

## Lifecycle and what is verified automatically

* **Before each test**: the test id is set to the node id (every journal event and mock record
  carries it), then `POST /__admin/reset` (`docs/serve.md`, "Reset sequence"): GHES back to
  its seed, mocks cleared, new epoch with only baseline entities. A reset failure fails the
  test's setup with the component named.
* **After a passing test**: global mock verification. Any unmatched call made after the reset
  finished (including a call to a hostname no mock claims) or an expectation whose call count
  is not exactly `times` fails the test with the list and a pointer to the ready-to-paste stub.
* **After a passing test, with `egress.fail_tests: true`** in the topology (cluster backend):
  attempts to reach outside the environment made while the test ran fail it, listed with
  their source pod (docs/offline.md, "Egress").
* **After a passing test** (cluster backend): an image the registry proxy refused while the
  test ran fails it, as `undeclared images requested while the test ran:` followed by
  `<cluster>: pod <ns>/<pod> asked for image <ref>, which is not declared: add it under
  images: in mockyard.yaml` (docs/topology.md, "Images and the registry proxy").
* **After a failing test**: no verification (it would mask the real failure). Instead the
  epoch's `state/` tree (without `history/`), the journal slice from this test's epoch bump on
  (`events.jsonl`) and `mockyard.json` (test id, epoch, seq, URLs, the mock verification
  result) are copied to `artifacts/mockyard/<test id>/`; the path is printed in the failure
  report and in a `mockyard` section of the summary.

Tests in one session share the stack and run one at a time (no `pytest-xdist` against one
stack).

**A workload taken over by `mockyard dev`** (docs/dev-bridge.md): the cluster backend refuses
to start when a takeover is stale (calls to that application would fail), and with any takeover
in CI (`CI`, `GITHUB_ACTIONS`, `GITLAB_CI`, `JENKINS_URL`, `BUILDKITE` or `TF_BUILD` set) or
offline, since the environment then depends on a laptop process:
`refusing to run in CI while a workload is taken over by mockyard dev (...)`. Locally it prints
the takeover's line and runs; `yard.app` then reaches the process on this machine (its forward
uses a free local port, never the application's), and `Endpoints.info["dev_takeovers"]` lists
the takeovers.

## Options

| Option | Env / ini | Default |
|---|---|---|
| `--mockyard-backend local\|attach\|cluster` | `MOCKYARD_BACKEND`, `mockyard_backend` | `local` (`attach` when a URL is given) |
| `--mockyard-config <dir>` | `MOCKYARD_CONFIG`, `mockyard_config` | none: empty config, GHES not started |
| `--mockyard-mocks <dir>` | `MOCKYARD_MOCKS`, `mockyard_mocks` | `./mocks` when it exists |
| `--mockyard-attach <control URL>` | `MOCKYARD_ATTACH` | |
| `--mockyard-keep` | `MOCKYARD_KEEP=1` | remove the workspace at the end (local: only what the backend wrote) |
| `--mockyard-workspace <dir>` | `MOCKYARD_WORKSPACE` | local: `.mockyard/pytest` (another folder must be new, empty or made by the local backend); cluster: the topology's folder (where `.mockyard/` and `.tools/` live) |
| `--mockyard-topology <file>` | `MOCKYARD_TOPOLOGY`, `mockyard_topology` | cluster backend: required |
| `--mockyard-no-up` | `MOCKYARD_NO_UP=1` | cluster backend: bring the environment up if needed |
| `--mockyard-env-name <name>` | `MOCKYARD_ENV_NAME` | cluster backend: the topology's `name` |
| `--mockyard-artifacts <dir>` | `MOCKYARD_ARTIFACTS` | `artifacts/mockyard` |
| `--mockyard-offline` | `MOCKYARD_OFFLINE=1` | cluster backend: bring the environment up with no network access (docs/offline.md) |
| `--mockyard-bundle <tar>` | `MOCKYARD_BUNDLE` | cluster backend: import this offline bundle first, then run offline |
| `--mockyard-timings` | `MOCKYARD_TIMINGS=1` | off: print a short `mockyard` section with where the session's time went (below) |

Relative paths are relative to pytest's rootdir. The boolean variables (`MOCKYARD_KEEP`,
`MOCKYARD_NO_UP`, `MOCKYARD_OFFLINE`, `MOCKYARD_TIMINGS`) take `1`, `true`, `yes`, `on` or `0`,
`false`, `no`, `off` (any case; empty is off); any other value is a usage error naming the
variable. A command-line flag always turns its option on.

**The fastest loop for what you change** (measured on a kept single-cluster environment,
docs/performance.md):

| You changed | Do | Cost |
|---|---|---|
| tests only | run pytest again (`--mockyard-backend cluster --mockyard-no-up` attaches) | about 3-4 s to the first test body, then 2.3-2.7 s per reset |
| project mocks | nothing: they hot-reload from the host folder (about 1 s) | 0 |
| emulator config (`emulators.config`) | `mockyard config push` | under 0.1 s plus the CLI start (0.4 s) |
| `hub_setup`, `expose`, `target_setup`, `kubeconfigs`, `egress` | `mockyard wire` | 3-7 s |
| Mockyard's own code (an emulator, the stand-in) | `mockyard wire` (or `up`): the emulator image tag hashes the source, so `wire` builds the new image, rolls the emulator Pod and the application (the node pulls the new image through the registry proxy), and records the tag in `env.json` (`derived images refresh` in `--timings`) | not measured |
| clusters, profiles, components, mounts, `istio` | `mockyard down` and `mockyard up` | 54-63 s (modern, one or three clusters; legacy 65-81 s, images in the host cache; `down` about 1.5 s), docs/performance.md |

Emulator-only tests on the local backend need no cluster at all: about 0.7 s to the first test
body and 0.1 s per reset.

**Timings.** `yard.timings` is always recorded (it costs nothing measurable); with
`--mockyard-timings` the summary gets a short section, for example on a kept single-cluster
environment:

```
session setup 0.8s (cluster backend), first test body after 3.2s
  environment status 0.5s, derived image 0.1s, port-forward app 0.1s, control healthy 0.1s
resets: 3, mean 2.41s, max 2.63s, total 7.2s
tests: 2, bodies 12.4s (waiting in wait_* helpers 9.1s), fixture overhead 4.6s
```

When the cluster backend brings the environment up, the `up` breakdown is nested in the session
tree (and written to `.mockyard/<env>/timings/` like any `mockyard up`). Measured iteration
loops for both backends: docs/performance.md.

**Local backend.** Runs `python -m mockyard.serve all` in a subprocess (isolated from the test
process: mocks and emulators never share its interpreter), with free ports, in a workspace laid
out like the cluster share: `<workspace>/share/config` (a copy of `--mockyard-config`, taken at
session start), `<workspace>/share/state`, `<workspace>/data` (journal, bare repositories),
`<workspace>/serve.log` (the structured log: look here when startup fails; the error shows its
tail) and `endpoints.json`, plus a marker file `.mockyard-local-backend`. The backend removes
only these (at start `share/` and `data/`; at the end, unless `--mockyard-keep`, all of them and
then the folder when it is empty). It refuses an existing folder with other content that it
did not make (`local backend workspace <dir> is an existing folder Mockyard did not create`), so
`--mockyard-workspace .` cannot delete a project; a kept workspace (marker present) and the
default `.mockyard/pytest` are reused. The mocks directory is used in place, so edits
hot-reload. Startup
waits until control's `/healthz` is ok (60 s limit). A GHES repository with `source:` needs
the bundle that `mockyard config export -f <topology> -o <folder>` writes: pass that folder as
`--mockyard-config` (the local backend has no lock or fetch cache of its own; the cluster
backend prepares it itself).

**Attach backend.** Uses a running stack: nothing is started or stopped, URLs and the state
directory come from `GET /__admin/info` (the state directory only if it exists on this machine;
otherwise use `yard.state.entity`).

**Cluster backend.** `--mockyard-backend cluster --mockyard-topology mockyard.yaml` runs the
same tests against the emulator Pod in the hub of a Kind environment (the topology needs an
`emulators:` section; docs/topology.md, "Emulators"):

* If the environment is up, the backend **attaches** (nothing is created or deleted). Otherwise it
  runs `mockyard up` first and deletes the environment at the end (`down --purge`), unless
  `--mockyard-keep`; with `--mockyard-no-up` a missing environment is a clear error naming the
  `mockyard up` command. When the session fails to start (the `up` it ran failed half-way, or a
  forward did not come up), the environment it created is deleted the same way before the error
  is reported. An environment whose last `up` did not finish (`env.json`) is finished with
  `mockyard up` first (with `--mockyard-no-up`: an error saying to run it).
* Calls to `127.0.0.1` and `localhost` (health checks, the port-forwards) ignore `HTTP_PROXY`,
  `HTTPS_PROXY` and `ALL_PROXY`; a remote `--mockyard-attach` URL still uses them.
* It opens one supervised `kubectl port-forward` to `deployment/emulators` for control and every
  component; the forward is restarted when kubectl exits (the Pod was replaced) or control stops
  answering through it (a container restarted). Local ports are the Pod's ports (7300, 7301,
  7302) when they are free, so a URL built on the host, such as `yard.mocks.url("receiver",
  "/hook")` handed to GHES as a webhook URL, also reaches the right container inside the Pod;
  when a port is taken, a free one is used and only host-side use of such URLs works.
* Component URLs control reports (`127.0.0.1:<port>` inside the Pod) are mapped to the forwards.
  `yard.state` reads the host side of the `share/state` mount, `state_dir` in `Endpoints`.
* `Endpoints.clusters` holds a `ClusterHandle` per topology key, which `yard.cluster(name)` wraps.
* **The application under test** (topology `app:`): a supervised port-forward to
  `service/<app.service>` (local port = `app.port` when free), waited for until its health
  path answers; `Endpoints.info["app"]` holds the URL, paths and the in-cluster URL
  (`yard.app`).
* **Spinnaker**: the emulator Pod's forward covers the `spinnaker` container's port (7303) like
  the others, so `yard.spinnaker` works from the host.
* **Jenkins** (topology `jenkins:`): a second supervised port-forward to `deployment/jenkins`
  (local port 8080 when free), waited for until `/api/json` answers; it is
  `Endpoints.components["jenkins"]`. Each reset first brings Jenkins back to its baseline (no
  jobs, libraries or credentials; no restart), each test's end removes what it created through
  `yard.jenkins`, and a failing test's artifacts include `jenkins/<job>/<n>.log`, the console
  of every build it started or observed (docs/jenkins.md).
* Mocks hot-reload from the host folder through the mount (about a second); GHES and mocks config
  changes are picked up from `share/config` (`mockyard config push`).

The worked example above passes unchanged on the cluster backend
(`tests/live/test_live_yard_cluster.py`). In a test, applications reach the emulators by name
(`http://ghes.acme.test`, `http://receiver/hook`) rather than by `yard.*.url(...)`.

The contract, `mockyard.testing.Backend`: `start() -> Endpoints(control, components, state_dir,
workspace, clusters, info, close)` and `stop()`; the facades only use `Endpoints`.

## Running the stack by hand and attaching

```sh
mkdir -p .mockyard/dev/share && cp -r config .mockyard/dev/share/config
mockyard serve all --config .mockyard/dev/share/config --state .mockyard/dev/share/state \
    --mocks mocks --data .mockyard/dev/data          # control :7300, ghes :7301, mocks :7302
pytest --mockyard-attach http://127.0.0.1:7300       # in another terminal, as often as you like
curl -s localhost:7300/__admin/healthz | jq .ok
ls .mockyard/dev/share/state                         # the projected state, live
```

Attached runs reset before every test like the local backend does, so the stack can stay up
across runs; edit `mocks/` freely (hot reload), and touch `share/config/.generation` after
changing config (polled every second). `Yard` also works without pytest:

```python
from mockyard.testing import AttachBackend, Yard, YardSession
yard = Yard(YardSession(AttachBackend("http://127.0.0.1:7300").start()), "scratch")
yard.begin()
```

## Packaging note

`mockyard.testing` itself does not import pytest; only `mockyard.testing.plugin` does, and only
pytest loads it. pytest stays a dev/test dependency of the consumer, not a runtime dependency of
mockyard.
