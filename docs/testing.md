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
| `yard.github` | GHES: `create_repo("owner/name", files)` (mapping or directory: the first commit), `commit(repo, files, branch=, message=)` (`None` deletes a path; a missing branch starts from the default branch), `create_branch`, `branch_sha`, `open_pr`, `pull`, `merge_pr`, `close_pr`, `comment`, `installation_token(app_id, installation_id)`, `set_app_webhook`, `deliveries(event=, action=, app_id=, status=)`, `wait_for_delivery(...)`, `drain_webhooks`, `redeliver`, `ping`, `create_hook("org" or "owner/name", url=, events=, secret=)` (an org or repository webhook), `protect_branch(repo, branch="main", required_checks=, strict=, required_reviews=, enforce_admins=, **settings)`, `unprotect_branch`, `review_pr(repo, n, event="APPROVE", token=)`, `api(method, path)`, `api_url`, `clone_url(repo, token=)`, `url`; `.admin` is the underlying `GhesAdmin` |
| `yard.ghes` | the GHES admin client (`GhesAdmin`): `fault(...)` (`preset="rate_limited"`, ...), `clear_faults()`, `calls(...)`, `repos()`; [Faults](#faults) |
| `yard.mocks` | `MocksClient` (`service(name).expect(...)`, `proxy(...)`, `requests()`, `verify()`, faults; `docs/mocks.md`) plus `url(name, path)`, `base_url`, `ca_file` (the environment CA on this machine; cluster backend: the one in ConfigMap `mockyard-ca`) and (local and attach backends) `proxy_url` (the serve proxy port) |
| `yard.env(java=False)` | local and attach backends: `os.environ` plus what `mockyard serve exec` sets (the same code): start the application under test with `subprocess.Popen(cmd, env=yard.env())` and it reaches mocks and emulators by their real `http://`/`https://` hostnames (docs/tls.md). `java=True` adds `JAVA_TOOL_OPTIONS`. Cluster backend: raises, pointing at ConfigMap `mockyard-ca` (the application runs in the cluster) |
| `yard.events` | the journal: `wait_for(kind=, source=, where=, since=, timeout=)` returns the first matching `Event` (long-poll), `list(...)`, iteration, `since()` (a marker: pass it as `since=` to ignore earlier events). Default start: this test's reset. `kind`/`source` take globs (`ghes.pull_request.*`); `where` is a callable on the event or a mapping of dotted `data` keys (plus `entity`, `test`, `correlation`) |
| `yard.state` | `path` (the `state/` directory), `read(entity)` (parsed YAML, after flushing every sink and waiting for the projector), `wait(entity, predicate=, timeout=)`, `file(entity)`, `sync()`, `entity(entity)` and `entities(prefix)` through the admin API (strongly consistent; no files). An entity is `"ghes/repos/acme/app"` or its raw parts as separate arguments: `entity("ghes", "repos", "acme", "app")` (not a tuple) |
| `yard.wait_until(probe, predicate=, description=, timeout=10, interval=0.1)` | returns the value; raises `WaitTimeout` (an `AssertionError`) with the description and the last value or exception |
| `yard.timings` | where the session's time goes: `session_setup` (attach or bring-up, port-forwards, health), `to_first_body`, `resets` (each with control's phases, the app's reset and quiet period, the reset hook), `reset_stats()`, per test `tests[<id>]` (`setup`, `body`, `teardown`, `waits` = time inside `wait_*` helpers during the body), `to_dict()`, `tree()` (docs/performance.md) |
| `yard.reset()`, `yard.epoch`, `yard.test_id`, `yard.unique_name(prefix)` | another reset mid-test; the current epoch; the pytest node id; `<prefix>-<hash of the test id>-<n>`, the same on every run |
| `yard.cluster(name)` | cluster backend: one cluster by topology key (`hub`, `target-a`): `apply`/`delete` (dict, list, YAML text or a Path), `wait_deployment`, `rollout(name, namespace=)` (a probe: `state()` with phase, paused, stable/canary/old ReplicaSets with ready counts and scale-down deadlines, VirtualService route weights, canary step; `wait_for` (watched), `wait_paused`, `wait_phase`, `promote(full=)`, `abort`, `retry`, `undo`, `set_pods_ready`; see [Rollouts in tests](#rollouts-in-tests)), `wait_rollout`, `kubectl(*args)` (stdout), `get`, `undeclared_images()` (images a pod asks for that are not declared under `images:`, from the registry proxy's records: each has `pod`, `image`, `message()`), `egress_attempts()` (attempts to reach outside the environment: destination, kind, port, protocol, source namespace/pod, count, first/last seen, blocked; docs/offline.md), `unreachable()` (a context manager: the cluster's node is paused for the block, so its API server and pods stop answering; resumed on exit and on failure), `pause()`/`resume()`/`paused`, `kubeconfig`. Other backends raise `NotYetAvailable` |
| `yard.rollouts` | cluster backend: the real Argo Rollouts. `rollout(cluster, name, namespace=)` (the probe above), `record("<cluster>/<ns>/<name>", ..., out=, normalised=, times=)` (status timeline fixtures), `time_scale` / `scaled(x)` / `actions` (timed pauses and analysis intervals at a fraction of their duration), `verdict(key, "pass"\|"fail"\|"inconclusive"\|"hang", value=)` / `verdict_values(template)` / `verdicts()` (the analysis-verdict mock); [Rollouts in tests](#rollouts-in-tests) |
| `yard.credentials(entry=None)` | cluster backend: a `kubeconfigs` entry by `<namespace>/<secret>` (docs/topology.md, "Least-privilege credentials"): `can_i(context, namespace=)` (`kubectl auth can-i --list` as its service account), `rotate()` (new token; the old one gets 401 within about 10 s; hub Secrets and host files rewritten), `revoke()`, `files()` (host folder of `<context>.token`/`.ca.crt`/`.server`), `token(context)`, `kubeconfig()`. Other backends raise `NotYetAvailable` |
| `yard.jenkins` | cluster backend with a `jenkins:` topology section: the real Jenkins, as Mockyard's admin user. `run(job, parameters=, timeout=, expected_result="SUCCESS")` -> `JenkinsBuild` (`number`, `result`, `console`, `artifacts()`, `artifact(path)`, `stages()`, `failed_stage`, `restart_from(stage)`), `start(job, parameters)` (a running build: `wait_for_input()`, `proceed(parameters)`, `abort_input()`, `stop()`, `wait()`), `wait_for_build(job, after=)`, `latest_build_number`, `create_branch_job(repo, branch, parameters=)` (typed: `str`, `bool`, list = choice, `Param.password`), `list_jobs`, `wait_for_job`, `inspect_job`, `assert_job`, `configure_library`, `list_libraries`, `create_credential` / `create_secret_text` / `create_secret_file` / `create_ssh_key`, `set_env`, `set_executors`, `user(name)` / `as_user(name)` (`jenkins.security`), `observe()`, `agents()` / `agent(name)` (`jenkins.agents`: `offline(reason)`, `online()`, `disconnect()`, `kill(hold=)`, `scale(n)`, `wait_online()`; each change is restored by `with`, every reset and the session's end; docs/jenkins.md, Agents); `JenkinsBuildFailed.stage` names the failed stage; see docs/jenkins.md. Elsewhere raises `JenkinsUnavailable` |
| `yard.spinnaker` | the Spinnaker emulator's Gate API (when `config/spinnaker/` or the topology's `spinnaker:` exists): `ensure_application`, `save_template`, `save_pipeline`, `trigger`, `execution(id)`, `executions(app, pipeline=)`, `wait_for_execution(app, pipeline=, excluding=, timeout=, expected_status=)` -> `SpinnakerExecution` (`status`, `stages()`, `stage(name or refId)`, `assert_stage`, `events()` = Echo deliveries, `applied()` = the ledger), `cancel`, `check(doc)`, `applied(account=)`, `echo(execution=)`, `fault(...)`, `clear_faults()`, `calls(method=, path=, status=)` ([Faults](#faults)), `gate` (the httpx client); docs/spinnaker.md |
| `yard.app` | cluster backend with a topology `app:` section: the application under test through a supervised port-forward to its Service. `url`, `get/post/put/patch/delete/request(method, path, **httpx kwargs)`, `json(method, path)` (parsed 2xx body, else `AppError`), `wait_healthy(timeout=)`, `reset()`, `in_cluster_url`. Elsewhere raises `BackendError` |

Use the admin API (`yard.events`, `yard.state.entity`) for assertions; read files
(`yard.state.read`) when the file is what you care about (what a person or agent will see).

## Reset order

`yard.reset()` (run before every test by the fixture) resets in this order, each step complete
before the next:

0. **Paused clusters** a test left paused (`yard.cluster(key).pause()` without `resume()`)
   are resumed, so Spinnaker's reset can delete what it applied there.
1. **Jenkins** (topology `jenkins:`): jobs, libraries, credentials and global env vars back
   to baseline, then the project's Configuration as Code, Mockyard's settings (executors)
   and the Job DSL seeds again: declared jobs come back, with no builds.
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
4. **The project's reset hook** (topology `reset_hook`, then `pytest_mockyard_reset`; see
   [Reset hook](#reset-hook)): your Python, called with this `yard`, for the application's
   own database, caches and configuration. It runs last, so late calls of step 3's quiet
   period are in the application before it cleans; calls it makes to mocks are not verified.

Spinnaker goes first so no pipeline is still fetching manifests from GHES or calling the
application while those reset; the app goes last because the emulators' reset (deleting the
Rollouts) is what produces its late notifications.

## Reset hook

`yard` cannot know the state your application keeps for itself, so the project provides the
code that resets it; `mockyard docs workflows/reset-the-app` is the step-by-step, with the
patterns (truncate through `kubectl exec`, re-seed, re-apply a ConfigMap, restart) and a worked
Postgres example.

```yaml
# mockyard.yaml: a Python file relative to this file, and the function in it (default `reset`)
reset_hook: tests/reset_app.py:reset_app
# or: reset_hook: {path: tests/reset_app.py, function: reset_app, timeout: 120}
```

```python
# tests/reset_app.py
def reset_app(yard):                      # the Yard doing the reset: the one the test gets
    yard.cluster("hub").kubectl("exec", "-n", "shop", "deploy/postgres", "--", "psql", "-U",
                                "shop", "-c", "TRUNCATE orders RESTART IDENTITY CASCADE")
```

* **When**: every `yard.reset()`: the fixture's before each test and a test's own, as the last
  step of the [reset order](#reset-order), before the reset returns. There is no quiet period
  of its own: without `app.reset`, a hook that must outwait late calls sleeps itself.
* **Where it is found**: the topology's `reset_hook` (cluster backend) is part of the session
  (`YardSession.reset_hooks`), so it also runs for a `Yard` built without pytest.
  `def pytest_mockyard_reset(yard)` in a `conftest.py` is the pytest-side form and works on
  every backend, the local one included (which has no topology); it runs after the topology's
  hook. Without pytest, `session.add_reset_hook(fn, timeout=)` adds one.
* **Checked at load**: `mockyard topology check`, `up` and the session start refuse a
  `reset_hook` whose file is missing, is not Python or does not define the function. The file
  is imported at the first reset, by path, once per session.
* **Failure**: an exception fails the reset (`ResetFailed`): the test errors with `reset hook
  <file>:<function> failed: ...` and the hook's traceback. A hook still running after
  `timeout` seconds (default 60) fails the reset too, with the line it is at; it runs in a
  worker thread, which Python cannot stop, so the next reset fails at once while it is still
  running.
* **Timings**: `yard.timings.resets[n]["reset_hook"]` (seconds), a `reset hook` span in
  `yard.timings.tree()`.
* **Not run** by a reset from outside `yard`: `POST /__admin/reset` with `curl` (docs/serve.md)
  resets the emulators only. Mockyard has no reset command of its own.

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

Relative paths given on the command line or in a variable are relative to the directory pytest
was started in; those from the ini file, to pytest's rootdir. The boolean variables (`MOCKYARD_KEEP`,
`MOCKYARD_NO_UP`, `MOCKYARD_OFFLINE`, `MOCKYARD_TIMINGS`) take `1`, `true`, `yes`, `on` or `0`,
`false`, `no`, `off` (any case; empty is off); any other value is a usage error naming the
variable. A command-line flag always turns its option on.

**Config that was not pushed stops the session.** Attaching to a running environment does not
apply your files, so the cluster backend first compares the `emulators.config` and Jenkins
folders with what `up`, `wire` or `config push` last applied. On a difference every test errors
with the changed files and `run mockyard config push`. It reads only local files that changed
(6 ms for 1,000 files, 0.1 s for 20,000 on Linux; at most about 0.5 s) and shows as
`config pushed` in `--mockyard-timings`. An updated lock or an edited topology is not noticed.

**The fastest loop for what you change** (measured on a kept single-cluster environment,
docs/performance.md):

| You changed | Do | Cost |
|---|---|---|
| tests only | run pytest again (`--mockyard-backend cluster --mockyard-no-up` attaches) | about 3-4 s to the first test body, then 2.3-2.7 s per reset |
| project mocks | nothing: they hot-reload from the host folder (about 1 s) | 0 |
| emulator config (`emulators.config`) | `mockyard config push` | under 0.1 s plus the CLI start (0.4 s) |
| emulator config that the emulator rejects (a YAML error, a seed bundle that is not one) | fix it and push again: `config push` and `wire` print the emulator's reason and exit 1, and the emulator keeps its last good config | as above |
| `hub_setup`, `expose`, `target_setup`, `kubeconfigs`, `egress` | `mockyard wire` | 3-7 s |
| Jenkins folder (`jenkins.config`: `casc/*.yaml`, `jobs/*.groovy`, `secrets/`) | `mockyard config push` (or `wire`): CasC reload, settings, seeds, in place | not measured |
| Jenkins settings in the topology (`jenkins.security`, `executors`, `labels`, `env`, `hostnames`, `agents`; the first file in `casc/` or `secrets/`) | `mockyard wire` (or `up`; `config push` does not): the Jenkins manifests are applied again, and the Jenkins pod restarts as a clean Jenkins when its init script, users or environment changed | a Jenkins start, not measured |
| `jenkins.plugins` | `mockyard lock update -f <topology>`, then `mockyard wire` (without the lock update `wire` stops with that hint): new image, the Jenkins pod rolls | an image build and a Jenkins start, not measured |
| Mockyard's own code (an emulator, the stand-in) | `mockyard wire` (or `up`): the emulator image tag hashes the source, so `wire` builds the new image, rolls the emulator Pod and the application (the node pulls the new image through the registry proxy), and records the tag in `env.json` (`derived images refresh` in `--timings`) | not measured |
| `runtime`, clusters, profiles, components, mounts, `istio` | `mockyard down` and `mockyard up` | 54-63 s (modern, one or three clusters; legacy 65-81 s, images in the host cache; `down` about 1.5 s), docs/performance.md |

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
  when a port is taken, a free one is used and only host-side use of such URLs works. The local
  ports are the backend's own and relay to kubectl's: while kubectl restarts (a workload scaled
  to 0 and back, a replaced Pod), a connection waits up to 60 s instead of being refused.
* Component URLs control reports (`127.0.0.1:<port>` inside the Pod) are mapped to the forwards.
  `yard.state` reads the host side of the `share/state` mount, `state_dir` in `Endpoints`.
* `Endpoints.clusters` holds a `ClusterHandle` per topology key, which `yard.cluster(name)` wraps.
* **The application under test** (topology `app:`): a supervised port-forward to
  `service/<app.service>` (any free local port), waited for until its health
  path answers; `Endpoints.info["app"]` holds the URL, paths and the in-cluster URL
  (`yard.app`).
* **Spinnaker**: the emulator Pod's forward covers the `spinnaker` container's port (7303) like
  the others, so `yard.spinnaker` works from the host.
* **Jenkins** (topology `jenkins:`): a second supervised port-forward to `deployment/jenkins`
  (local port 8080 when free), waited for until `/api/json` answers (as Mockyard's admin user,
  so a secured Jenkins works); it is `Endpoints.components["jenkins"]`, and
  `Endpoints.info["jenkins"]` carries the admin token and the `jenkins.security` users. Each
  reset first brings Jenkins back to its baseline (no jobs, libraries, credentials or global
  env vars; no restart), then re-applies the project's CasC, settings and seeds; each test's
  end removes what it created through `yard.jenkins` and reports every build that started
  during the test to the state folder (`state/jenkins/jobs/...`); a failing test's artifacts
  include `jenkins/<job>/<n>.log`, the console of each of those builds (docs/jenkins.md).
* Mocks hot-reload from the host folder through the mount (about a second); GHES and mocks config
  changes are picked up from `share/config` (`mockyard config push`).

The worked example above passes unchanged on the cluster backend
(`tests/live/test_live_yard_cluster.py`). In a test, applications reach the emulators by name
(`http://ghes.acme.test`, `http://receiver/hook`) rather than by `yard.*.url(...)`.

The contract, `mockyard.testing.Backend`: `start() -> Endpoints(control, components, state_dir,
workspace, clusters, info, close)` and `stop()`; the facades only use `Endpoints`.

## Rollouts in tests

Argo Rollouts is real in every target cluster (1.8.3 on `modern`, 1.4.1 on `legacy`). These
helpers drive it, record what it reports and shorten its timed waits, on the cluster backend
(`yard.rollouts`, `yard.cluster(name).rollout(...)`) and from the command line
(`mockyard rollouts ...`, against a running environment).

```python
def test_canary_is_promoted(yard):
    main = yard.cluster("main")
    ro = main.rollout("checkout", namespace="checkout")          # RolloutProbe
    with yard.rollouts.record("main/checkout/checkout", out="tests/fixtures/rollouts"):
        trigger_my_tool()                                         # the tool under test deploys
        ro.wait_for("Paused", step=1)                             # every write is watched
        ro.promote()                                              # or let the tool do it
        ro.wait_for("Healthy")
```

### Driving a Rollout

`RolloutProbe` (`yard.rollouts.rollout(cluster, name, namespace=)` or
`yard.cluster(cluster).rollout(name, namespace=)`) sends the patches `kubectl argo rollouts`
sends; the plugin is not needed. Source read: `pkg/kubectl-argo-rollouts/cmd/*/` in
argoproj/argo-rollouts at v1.8.3 and v1.4.1 (the probe picks the version of the cluster's
profile).

| Method | What it sends | Who does this in production |
|---|---|---|
| `promote()` | `getPatches` default case: `{"status":{"pauseConditions":null}}` on the status subresource while paused (plus `{"spec":{"paused":false}}` if `spec.paused`); in the middle of an analysis or experiment step, `currentStepIndex + 1`; paused on an inconclusive analysis (1.8 only), also `controllerPause: false` and the next step. On NotFound from the status subresource, the unified patch on the main resource | the tool under test, or a person (`kubectl argo rollouts promote`) |
| `promote(full=True)` | `{"status":{"promoteFull":true}}`, only while the canary is not the stable ReplicaSet | the tool / a person |
| `promote(skip_current_step=True)`, `promote(skip_all_steps=True)` | `currentStepIndex` + 1 / = number of steps (refused for blue-green and step-less canaries, as the plugin does) | a person |
| `abort()` | `{"status":{"abort":true}}` (status subresource, NotFound fallback) | the tool / a person |
| `retry()` | `{"status":{"abort":false}}` | the tool / a person |
| `undo(to_revision=0)` | JSON patch `replace /spec/template` with the previous (or given) revision's ReplicaSet template, hash label removed; a new revision. `workloadRef` Rollouts are refused | a person (tools usually re-apply the old manifest) |
| `wait_for(phase, step=, paused=, aborted=, predicate=, current=True, timeout=300)` | nothing: watches the Rollout (`kubectl get -w`), so a status that lasts 50 ms is not missed; `current` requires `observedGeneration == generation`, so the stale `Healthy` reported right after a spec change does not match; `predicate` gets the full `RolloutState` (ReplicaSets with ready counts, weights) | test only |
| `state()`, `wait_phase`, `wait_paused`, `wait(predicate)` | as before (polling every 2 s); `RolloutState` also has `step`, `steps`, `aborted`, `generation`, `observed_generation`, `current` | test only |
| `set_pods_ready(False/True, role="canary", wait=True)` | see below | **test lever** (an outage, a bad build) |
| `yard.rollouts.verdict(key, ...)` | see Analysis verdicts | **test lever** (a metric going bad) |
| `yard.rollouts.time_scale`, `scaled(x)` | see Time scale | **test lever** (the clock) |

A tool that promotes or aborts itself should do it itself in the test; the probe's methods are
for the person or system the test plays (an approver, an on-call aborting by hand).

### Pod readiness

`set_pods_ready(False, role="canary")` makes the Rollout's canary pods (or `stable`, `all`)
fail their readiness probes without anything in the image and without changing an object:
in the Kind node, an iptables rule rejects the node's own TCP connections to each pod's probe
port (`OUTPUT -d <pod IP> --dport <port> -j REJECT`, comment `mockyard-unready <ns>/<pod>`).
The kubelet probes from the node, so its probes fail and the pod turns NotReady after the
probe's `failureThreshold x periodSeconds`; traffic from other pods to the app still works.
`set_pods_ready(True)` deletes the rules; with `wait` (default) both wait until each pod's
Ready condition matches.

Limits: the pod needs an `httpGet`, `tcpSocket` or `grpc` readiness probe (an `exec` probe, or
no probe, is refused with that reason: a pod without a probe is Ready whenever it runs); it
applies to the pods that exist at the call (call it again after the canary scales up; **under a
time scale** a skipped pause moves the canary on, to new pods, before the old ones turn
NotReady, so hold the step: `with yard.rollouts.scaled(1):` around the call and its wait); a
liveness probe on the same port fails too, and the kubelet restarts the container. Rejected
alternatives: patching the pod's `Ready` condition (the kubelet owns it and writes it back on
its next status sync, about 10 s) and readiness gates (`spec.readinessGates` must be in the
Rollout's template: a change to the manifest under test and a new revision).

### Recorder

`yard.rollouts.record("<cluster>/<namespace>/<name>", ..., out=folder)` (a context manager; or
`.stop()`) and `mockyard rollouts record <cluster>/<namespace>/<name>... [-o DIR] [--for S]
[--until Healthy] [--raw] [--no-times]` watch each Rollout, its AnalysisRuns and its ReplicaSets
(three watches per namespace; nothing is polled) and write one file per Rollout,
`<cluster>.<namespace>.<name>.json`, after every new entry. Both modern and legacy controllers
work the same way.

An **entry** is written for every distinct combination of: the Rollout's `status`,
`metadata.generation`, a spec summary (`replicas`, `paused`, container `images`, `strategy`,
number of `steps`), each owned AnalysisRun's phase, message and per-metric counts, and each
owned ReplicaSet's `hash`, `revision`, `replicas`, `ready`, `available` and whether a
scale-down deadline is pending. `cause` says which watch event produced it. A real sample,
trimmed (`...`): the live test's canary `setWeight 50, pause 5m, setWeight 100, analysis`
updated to v2 on Rollouts 1.8.3 under `time_scale: 0.01`, 32 entries, Healthy after 6.5 s; the
entry where it reached the pause:

```json
{
  "format": "mockyard.rollout-timeline/1",
  "cluster": "main",
  "namespace": "timed",
  "name": "demo",
  "controller": "1.8.3",
  "time_scale": 0.01,
  "normalised": true,
  "volatile": "[...]",
  "entries": [
    "... 13 entries ...",
    {
      "seq": 13,
      "t": 1.5,
      "cause": "rollout MODIFIED demo",
      "generation": 4,
      "spec": {
        "replicas": 2,
        "paused": false,
        "images": ["docker.io/library/python:3.12-alpine"],
        "strategy": "canary",
        "steps": 4
      },
      "status": {
        "availableReplicas": 2,
        "conditions": [
          {
            "message": "Rollout has minimum availability",
            "reason": "AvailableReason",
            "status": "True",
            "type": "Available"
          },
          "... 3 more, sorted by type"
        ],
        "controllerPause": true,
        "currentPodHash": "865b5f49c4",
        "currentStepIndex": 1,
        "message": "CanaryPauseStep",
        "observedGeneration": "4",
        "pauseConditions": [{"reason": "CanaryPauseStep"}],
        "phase": "Paused",
        "readyReplicas": 2,
        "replicas": 2,
        "stableRS": "7ff988b55c",
        "updatedReplicas": 1
      },
      "analysis_runs": [],
      "replica_sets": [
        {
          "name": "demo-7ff988b55c",
          "hash": "7ff988b55c",
          "revision": "1",
          "replicas": 1,
          "ready": 1,
          "available": 1,
          "scale_down_pending": false
        },
        {
          "name": "demo-865b5f49c4",
          "hash": "865b5f49c4",
          "revision": "2",
          "replicas": 1,
          "ready": 1,
          "available": 1,
          "scale_down_pending": false
        }
      ]
    },
    "... 18 more: Progressing 2..4, the AnalysisRun Running -> Successful, Healthy ..."
  ],
  "time_scale_actions": [
    {
      "action": "pause_skipped",
      "cluster": "main",
      "namespace": "timed",
      "rollout": "demo",
      "scale": 0.01,
      "after": 3.1,
      "reason": "CanaryPauseStep",
      "duration": 300.0,
      "started": "2026-11-19T15:16:43Z",
      "step": 1,
      "start_time_moved_to": "2026-11-19T15:11:45Z",
      "t": 4.5
    },
    "... analysis_scaled ..."
  ]
}
```

**Normalised** (the default): timestamps are removed from `status` at any depth
(`lastUpdateTime`, `lastTransitionTime`, `startTime`, `abortedAt`, `restartedAt`, `startedAt`,
`finishedAt`, `resumeAt`; listed in the file's `volatile`), conditions are sorted by type, and
AnalysisRun measurements are left out. What remains (order, names, pod-template hashes,
AnalysisRun names, messages, counts, generations) is the same on every run of the same
manifests, so re-recording gives a small diff. `t` (seconds since the recording started, 0.1 s)
differs between runs: `--no-times` / `times=False` leaves it out for a byte-stable fixture that
keeps only the order. `--raw` / `normalised=False` keeps every field and measurement and adds
`time` (epoch seconds) per entry. Consecutive writes that differ only in removed fields make no
entry. A deleted Rollout gives `{"deleted": true}`.

**Loading**: the file is plain JSON (`json.load`); no Mockyard import is needed. Optional
helpers: `mockyard.cluster.rollout_record.load_timeline(path)` (checks `format:
mockyard.rollout-timeline/1`) and `statuses(doc)` (the `status` objects in order), so a unit
test can feed the real sequence to the tool's status interpreter:

```python
doc = json.load(open("tests/fixtures/rollouts/main.checkout.checkout.json"))
for entry in doc["entries"]:
    assert interpret(entry["status"], generation=entry["generation"]) in KNOWN_STATES
```

**Under a time scale** the file says so: `time_scale` is the smallest scale seen (from the
accelerator, or the Rollout's `mockyard.io/time-scale` annotation when the recorder runs in
another process), and `time_scale_actions` lists what the accelerator did to this Rollout
(`pause_skipped` with the step, duration and when, `analysis_scaled`,
`scale_down_delay_scaled`). Durations between entries in such a file are not the real ones.

The only gap: when kubectl's watch ends (the API server closes long watches), it is restarted
after a second and the relist repeats the current objects; a write made and overwritten within
that second is not seen. An unreachable cluster (`unreachable()`) ends its watches after about
45 s; they are restarted until the API server answers, and the relist catches up.

### Analysis verdicts

`mockyard rollouts verdict-mock [mocks]` writes a project mock, `mocks/analysis-verdict/`
(`mock.py`, `mock.yaml`, `test_mock.py`; `mockyard mock check` passes it), and
`analysistemplate.yaml` with two AnalysisTemplates: `mockyard-verdict` (the `web` provider,
`http://analysis-verdict/verdict/{{args.key}}`) and `mockyard-verdict-prometheus` (the
Prometheus provider, `address: http://analysis-verdict`). Apply the templates where the Rollout
runs (`target_setup`, or the test), reference one from a canary `analysis` step or background
analysis with the argument `key`, and add `analysis-verdict` to `emulators.expose_to_targets`
(not needed in single-cluster mode). Then, in a test:

```python
yard.rollouts.verdict("checkout", "fail")          # the next measurement fails
yard.rollouts.verdict("checkout", "inconclusive")  # neither condition: Inconclusive (paused)
yard.rollouts.verdict("checkout", "hang")          # 503: each measurement is an Error
yard.rollouts.verdict("checkout", value=0.07)      # a raw value for your own conditions
yard.rollouts.verdicts()                           # what every key answers now
yard.rollouts.verdict_values("k8s/analysis.yaml")  # verdicts that fit YOUR template
```

`pass` answers value 1, `fail` 0, `inconclusive` 0.5: right for Mockyard's templates
(`result == 1` / `result == 0`), **wrong for an error-rate template** (`result[0] < 0.02`
fails at 1). With your own template, call `verdict_values(template, metric=)` first: it reads
the metric's `successCondition`/`failureCondition` (comparisons of `result`/`result[0]` with
numbers, joined by `&&`) and picks a value per verdict the way Argo evaluates them
(`utils/evaluate/evaluate.go`), e.g. pass 0 and fail 1 for `< 0.02`; or give
`values={"pass": 0.001, "fail": 0.5}`. Per `key=` (default: every key). Without a
`failureCondition` no value is inconclusive (Argo fails what misses the success condition),
so `verdict(k, "inconclusive")` is refused. Unknown keys get key `default`'s verdict, `pass`;
mocks reset with every test, so each test starts at `pass` with the built-in values. `hang`
keeps the AnalysisRun `Running` only with Mockyard's `consecutiveErrorLimit: 100000`; under
your template (default limit 4) the fifth errored measurement ends the run `Error`. Argo
retries an errored measurement every 10 s (its fixed `DefaultErrorRetryInterval`, not changed
by the time scale). The Prometheus
endpoint answers `GET` and `POST /api/v1/query`: **Argo's Prometheus provider POSTs its
queries** (form-encoded), so a mock that only answers `GET` sees an unmatched call. It returns
an instant vector whose value is that of the longest key that appears in the query
(`mockyard_verdict{key="checkout"}`), else `default`. To keep your own Prometheus template
unchanged, add its server's hostname with the port to the mock's `hostnames`
(`prometheus-operated.monitoring.svc:9090`; docs/mocks.md, "Ports").

### Time scale

The controllers run in real time and Mockyard does not patch them. To get a canary with a
10-minute pause through in seconds **without editing the manifests under test**, set
`rollouts: {time_scale: 0.01}` in the topology (default 1: untouched), or per test
`yard.rollouts.time_scale = 0.01` / `with yard.rollouts.scaled(0.01):` (back to the topology's
value at the next test), or run `mockyard rollouts time-scale 0.01` next to a tool you run by
hand. A **harness-side accelerator** (in the test process, or that command) watches every
Rollout, AnalysisRun and ReplicaSet in the clusters with Argo Rollouts and does three things:

| Timed wait | What the accelerator does | What the tool under test can observe |
|---|---|---|
| canary `pause: {duration: D}`, blue-green `autoPromotionSeconds: D` | `scale x D` after the pause condition's `startTime` it moves that `startTime` back to `now - D - 1 s` (a merge patch on the status subresource, guarded by the resourceVersion it decided on); the controller then finds the pause expired and ends it itself, through the same branch as a real expiry ("has waited the duration", rollout/pause.go `CompletedCanaryPauseStep`) | no spec change, no new generation; the pause condition's `startTime` is earlier than the real one by `D x (1 - scale)` (so "startTime + duration" is already past, consistent with an expired pause); the status sequence is the controller's own (verified below); one annotation write on the Rollout |
| AnalysisRun `interval`, `initialDelay` | multiplies them by `scale` (interval at least 1 s) in the AnalysisRun's spec, once, when it first sees the run unfinished; the originals in `mockyard.io/time-scale-original` | the AnalysisRun (made by the controller, not by the tool) has the shorter intervals; the AnalysisTemplate and the Rollout are untouched; measurement counts, limits and verdicts unchanged |
| `scaleDownDelaySeconds`, `abortScaleDownDelaySeconds` | moves the old ReplicaSet's `scale-down-deadline` annotation to `now + scale x remaining`; the original in `mockyard.io/time-scale-original-deadline` | the old ReplicaSet goes away sooner (unit-tested; the live test's canaries have no traffic routing, so no delay) |

Every action is visible: the Rollout gets `mockyard.io/time-scale: "<scale>"` (once), the
AnalysisRun and ReplicaSet the annotations above, each action is a journal event
(`rollouts.time_scale.pause_skipped`, `.analysis_scaled`, `.scale_down_delay_scaled`, source
`rollouts`; `yard.events.wait_for(kind="rollouts.time_scale.*")`) and in
`yard.rollouts.actions`, and the recorder marks the timeline. Indefinite pauses (`pause: {}`,
`spec.paused`, a pause after an inconclusive analysis, a pause with other pause conditions) are
never ended: they stay for the tool or the test to promote.

**What is not real under a time scale:** the wall-clock length of timed pauses, analysis
intervals and scale-down delays (and anything a tool derives from them, such as "remaining
pause = startTime + duration - now", which now ends early); the pause condition's
`startTime` (backdated when the pause is ended); the AnalysisRun's spec intervals;
the extra annotation writes (one `MODIFIED` watch event each on the Rollout, AnalysisRun and
ReplicaSet). Not scaled, so still real-time: `progressDeadlineSeconds` (pods take as long as
they take), the analysis error retry (10 s), `minReadySeconds`, Experiment durations, and
everything outside Argo (pod start, readiness).

**Verified live** (tests/live/test_live_rollouts_tools.py, Rollouts 1.8.3 and 1.4.1): a 20 s
pause that expired on its own and one ended after 2 s (`scale 0.1`) give the same sequence of
`(phase, currentStepIndex, pauseConditions set, controllerPause)` in their recorded timelines,
and a canary with a 5-minute pause and an analysis every minute is Healthy within seconds at
`0.01`. Ending the pause with the plugin's promote patch (`pauseConditions: null`) was tried
first and is **not** equivalent: the controller then takes its "has been unpaused" branch, and
two statuses appear that a real expiry never shows (`Paused` with no pause condition and
`controllerPause: true`, then `Progressing` still at the pause step). Events and notifications
were not compared; since the controller ends the pause through its own expiry branch, they are
expected to be those of a real expiry. Blue-green `autoPromotionSeconds` and the scale-down
deadline are unit-tested only.

**Mechanisms compared** (the choice above is (a), plus the AnalysisRun and ReplicaSet patches):

| | (a) harness-side skipper (built) | (b) admission webhook rewriting durations (not built) | (c) Spinnaker emulator's deployer rewrites at apply (not built) |
|---|---|---|---|
| spec the tool reads back | unchanged | durations differ from what it applied (a diff or drift check sees it; `last-applied-configuration` keeps the original) | differs, for objects deployed through the emulator only |
| generation | unchanged | unchanged (rewritten before storage) | unchanged |
| status fields | the controller's own sequence (pauses expire through the controller's expiry branch); the pause condition's `startTime` is backdated | the controller's own; pauses expire naturally | as (b) |
| events and notifications | the controller's own (not compared live) | the controller's own | the controller's own |
| extra writes | one annotation per object it changes, and the patches themselves (`MODIFIED` events) | none after admission | none |
| covers | every Rollout in the cluster, however applied | every object, however applied, while the webhook runs | only `deployManifest` through the emulator; `kubectl apply` by the tool or a GitOps controller is untouched |
| moving parts | watches from the test process (or a CLI) | a TLS webhook server reachable from each target's API server, its CA, a `MutatingWebhookConfiguration`, a failure policy when the harness is down | none beyond the emulator |

(b) leaves the pause timestamps real but changes the spec the tool reads back and needs a
webhook server in each target; (c) misses every deploy path but Spinnaker's. (a) leaves every
object the tool applied as it applied it, changes only the controller-owned timestamps and
AnalysisRun intervals, and is visible in every place a test looks.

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
