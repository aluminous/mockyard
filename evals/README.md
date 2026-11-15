# Mockyard agent evals

Formal, repeatable cases that measure whether a coding agent (Claude Haiku 5.5 and Sonnet 5.5
as targets, Opus 5.5 as the ceiling) can drive Mockyard for a developer, with and without the
skill (`skills/mockyard`), graded by deterministic scripts. Plan and ledger:
[`docs/skill-plan.md`](../docs/skill-plan.md).

```sh
uv run python evals/run.py --list                       # cases
uv run python evals/run.py --list --tag hard            # cases tagged `hard` (also with
                                                        # --self-check, --dry-run, a run)
uv run python evals/run.py --self-check                 # graders vs reference/wrong solutions, no agent
uv run python evals/run.py --model haiku --case capture-catalog --arm both --runs 1 \
    --max-cost-usd 2 --out evals/results/$(date +%F)-try
uv run python evals/run.py --model haiku,sonnet --arm both --max-cost-usd 6.5 \
    --out evals/results/2026-11-14-smoke                 # the first measured pass
uv run python evals/run.py --make-golden                # re-run fixture services -> hidden/golden.json
uv run python evals/run.py --summarize evals/results/2026-11-14-after-fixes
                                                        # recompute metrics from stored transcripts
uv run python evals/run.py --regrade evals/results/2026-11-14-hard-baseline/frozen-undeclared-image \
    --fixtures-rev 646515a                              # current graders over stored outputs
uv run pytest evals/tests                               # the runner's own tests (~16 s, needs java)
```

Every model run uses the `claude` login of the machine it runs on. On a subscription the runs count
against the plan's limits; the cost shown is the `total_cost_usd` Claude Code reports.

## Decision: our own runner over `claude -p`, cases in the `claude plugin eval` layout

`claude plugin eval` (Claude Code 2.1.318) was tried first (2026-11-14, a scratch plugin, 4
Haiku runs, about 0.02 USD). Findings:

| Need | `claude plugin eval` | Evidence |
|---|---|---|
| Deterministic script grader | **no**: grader types are `regex`, `tool_order`, `tool_used`, `file_exists`, `llm`, `baseline` | a `type: script` grader fails to load: `Invalid discriminator value. Expected 'regex' \| 'tool_order' \| 'tool_used' \| 'file_exists' \| 'llm' \| 'baseline'` |
| Grade the workspace afterwards | awkward: `--keep-temp` keeps `/tmp/e-XXXX/`, but `home/` (the workspace is `home/cwd`) is sealed mode 000 and read-only, with a warning not to run git or anything that reads config there; the JSON result gives only `tracePath` | `⚠ kept /private/tmp/e-p3YMna: home/ and tmp/ ... are sealed ... (mode 000 ...)` |
| A bare skills folder as the plugin | **no**: without `.claude-plugin/plugin.json` the target resolves to no plugin (`"plugins": []`, `"ablation": "none"`), so no with/without arms; with a manifest, ablation `with-without` works | JSON `suite.plugins` before/after adding the manifest |
| Start/stop a fixture service per run | no hook (only a `scaffold_script`, nothing after the run) | help text |
| Per-run cost | yes (`costUsd` per run, also on a subscription) | `"costUsd": 0.0035` |
| Sandbox | yes, and good: a separate config dir and `HOME`, Claude Code's OS sandbox with no network, writes only to the run dir, broad read denials | the kept `config/settings.json` |
| Reports | publishes an HTML report to claude.ai by default (`--no-publish` to keep it local) | help text |
| `case.yaml` extra keys | tolerated (a `harness:` block loads) | run with `harness:` in case.yaml |

So the engine is our own runner over `claude -p`, which can run `grade.py` against the live
workspace, start fixture services, and still give the same isolation (below). The **case
folders keep the `claude plugin eval` layout** (`prompt.md` with its settings block,
`case.yaml` with `schema_version`/`name`/`expected_outcome`/`context.scaffold_script`, a
placeholder `graders/01-expected-outcome.md`), so `claude plugin eval <plugin> --eval-dir
evals --scaffold` can still run them with its LLM judge. Checked: `claude plugin eval . --eval-dir
evals --case hub-two-targets --scaffold --ablation none --model haiku --runs 1` loads the case,
runs `scaffold.sh` (the workspace had `payments-app/`) and the judge scores it (0.014 USD).
But nothing puts `mockyard` on the agent's PATH there (the agent reported "no mockyard on
PATH" and wrote the file blind), so those numbers are not comparable with this runner's. The
fixture service of `capture-catalog` must also be started by hand
(`python evals/fixtures/catalog-service/server.py --port 18471`).

## Isolation of a run

* **Workspace**: `$TMPDIR/mockyard-eval-XXXX/{work,tmp}` plus a marker file with the run id.
  The runner refuses to scaffold into a `work/` that is not empty, and refuses to launch an
  agent in anything that is not a marked workspace directly under the temp directory, inside
  the repository, or the home directory (`harness/workspace.py: assert_safe_workspace`).
  Workspaces are deleted after grading (`--keep-workspaces` keeps them).
* **Claude Code**: `claude -p` in `work/` with `--setting-sources project` (no user
  settings, hooks or plugins), `--strict-mcp-config`, `--no-session-persistence`, `--tools` =
  the case's `allowed_tools`, `--permission-mode dontAsk` (nothing not pre-approved runs; nobody
  is asked), `--max-turns` from the case, a wall-clock timeout from the case.
* **Permissions** (`--settings`): Write/Edit only under `work/`; Read/Glob/Grep/Write/Edit
  denied on this repository (hidden grading material lives here), the results folder,
  `~/.ssh`, `~/.claude`, `~/.config`.
* **Persisted tool outputs**: Claude Code writes a large tool output to
  `~/.claude/projects/<cwd slug>/<session>/tool-results/` and gives the agent a 2 KB preview
  plus that path (also with `--no-session-persistence`). The slug is the workspace's real
  path with every non-alphanumeric character as `-`, so the run's own folder is predictable
  and unique; it is allowed to Read and to the Bash sandbox (`allowRead`). Permission deny
  rules beat allow rules, so for Read the `~/.claude` deny is replaced by one rule per
  existing entry beside that folder (every other entry of `~/.claude` and of
  `~/.claude/projects`); Glob, Grep, the write tools and the sandbox still deny all of
  `~/.claude`. An entry created during the run is not in the Read list, but the agent has no
  way to list its name. After the run the outputs are copied to `<run>/tool-results/` and
  the run's project folder is removed (`drivers/claude_code.py: session_project_dir`).
  Not yet seen working in a real run (the settings are unit-tested).
* **Bash sandbox** (Claude Code's OS sandbox): writes only to `work/` and `tmp/`; reads of the
  whole home directory and the repository denied, except the mockyard venv, Python and Node;
  network none, or localhost only (with local binding) for a case with a fixture service.
  Verified with a probe run: `cat` of the repo's CLAUDE.md and the Read tool on it were
  denied, a Write outside `work/` was denied, `https://example.com` was blocked, the fixture
  service on 127.0.0.1 and a `python -m http.server` the agent started both answered.
* **Shims** on PATH make `podman`, `docker`, `kind`, `kubectl` and `helm` print an error and
  exit 127. No offline case needs a cluster; the live cases (below, "Live cases") get a guarded
  `podman`, `mockyard` and `kubectl` instead.
* **Cleanup**: after the agent ends, processes whose cwd is in the workspace (or whose command
  line names it) are killed and listed in `run.json` (`leftover_processes`); fixture services
  are stopped before grading, so the mock must stand on its own.
* **One skill per pass**: the with-skill arm installs from a copy of the skill folder taken
  when the pass starts (`runner.snapshot_skill`), so edits to `skills/mockyard` while a pass
  runs do not reach later runs; `summary.md` records its digest once.
* **Shell**: the agent's Bash tool runs under `bash` when a bash of version 4 or later is found
  (`MOCKYARD_EVALS_BASH`, else `/opt/homebrew/bin/bash` or `/usr/local/bin/bash`), passed to
  Claude Code as `CLAUDE_CODE_SHELL`. macOS's `/bin/bash` is 3.2, which Claude Code calls too
  old and refuses some commands with, so without a newer bash the default (the login shell,
  zsh here) stays, with its quirks (`echo ====` fails, "== not found"). Install a
  newer bash (`brew install bash`) to make runs use it.
* **What it does not isolate**: the user-level skills and built-in plugins Claude Code always
  loads (they show in the transcript's init event; both arms get the same), and the login
  (needed to run at all). A per-run `CLAUDE_CONFIG_DIR` was considered and rejected: the
  subscription login is in the macOS keychain under an item whose name depends on the config
  folder (no `~/.claude/.credentials.json` here), and `claude auth status` with a fresh
  config folder reports `loggedIn: false`; logging in there, or passing
  `CLAUDE_CODE_OAUTH_TOKEN`, would put a long-lived credential where the agent under test
  can read it (its own environment, or a folder it must be able to read).

`mockyard` comes from a venv built once per source digest (`~/.cache/mockyard-evals/
venv-<digest>-py<version>`, `uv pip install <repo>[validate]`, non-editable), so the agent
sees an installed package, not the repository. The digest is in `summary.md`. Graders run
with the same venv. The venv's Python must live **outside the home directory** (Homebrew's
`python3.14` here; override with `MOCKYARD_EVALS_PYTHON`): the sandbox denies the home
directory, and an exec through uv's `~/.local/share/uv/python/cpython-3.12-...` alias symlink
was refused ("operation not permitted: mockyard") even with the resolved folder allowed. The
first pass hit exactly that and was aborted (`results/2026-11-14-smoke/aborted-sandbox-1/`).
Since then every pass starts with a **preflight**: one Haiku run (about 0.003 USD) that must
show `mockyard --version` and `import mockyard.mocks` succeeding in the transcript's tool
results, or nothing else runs (`--no-preflight` skips it).

## Layout

```
evals/
  run.py                   entry point (harness/cli.py)
  harness/                 runner: cases, workspace, drivers/, services, grading, results, resummarize, selfcheck
    drivers/claude_code.py the Claude Code driver; drivers/pi.py a sketch, never run (pi is API-billed)
    gradelib.py            helpers graders import (protocol, mock check, hidden replay, shapes)
  fixtures/                applications and services the cases copy or run
  <suite>/<case>/          prompt.md, case.yaml, graders/, scaffold.sh, grade.py,
                           hidden/ (requests.yaml, golden.json), reference/, wrong/<variant>/
  tests/                   unit tests of the runner with a fake driver, and the self-check
  results/<date>-<name>/   iteration-N/ ... and analysis.md
```

`hidden/`, `reference/` and `wrong/` are never copied into a workspace (`scaffold.sh` copies
fixture files only), and the agent cannot read the repository.

### Driver interface

`harness/drivers/base.py`: `available()`, `install_skill(skill_dir, workdir)` (Claude Code:
`<workdir>/.claude/skills/<name>/`; no dependency on `mockyard skill install`), and
`run(AgentRequest) -> AgentResult` (turns, tokens, cost, tools, skills invoked, timeout,
errors). A pi or opencode driver implements the same three methods.

### Grader protocol

`python grade.py --workspace <work> --transcript <transcript.jsonl>` prints one JSON object
`{"passed": bool, "assertions": [{"id", "text", "passed", "evidence"}]}` and exits 0. A
grader reads only files and behaviour (it runs `mockyard mock check --strict`, replays hidden
requests against the produced mock in-process, loads the topology with Mockyard's loader), and
never what the agent claimed. The runner rejects malformed output (`harness/grading.py`).

A grader may also print `"signals": {name: scalar}` next to `assertions` (`Grader.signal(name,
value)`): measurements that are not pass/fail, e.g. how many environment-changing commands the
transcript ran. They must be an object of strings, numbers, booleans or null. They go into
`grading.json` (`signals`), `run.json` and `runs.jsonl`, and `summary.md` gets a "Grader
signals" section per case x model x arm: the mean of a numeric signal (booleans as 0/1), else
its distinct values. `--summarize` keeps them.

### Selecting cases

`--suite` and `--case` are globs; `--tag` (repeatable or comma-separated) keeps cases whose
prompt.md `tags:` contain any of the given tags. All three combine as an intersection. The
first cases are tagged `smoke`; harder ones `hard`.

### Hidden requests (`hidden/requests.yaml`)

`check_hidden` (gradelib) replays the requests against the produced mock in-process and
compares each answer with `hidden/golden.json`, written by `--make-golden` from the real
service. Top level: `headers` (sent with every request) and optionally `keep_headers` (response
headers kept in exchanges and the golden; default `content-type`, `retry-after`, `location`,
`etag`). Per request: `id`, `method`, `path`, `json`, `headers`, `save: {name: $.path}` (later
paths and bodies may use `{name}`), and:

| Key | Effect |
|---|---|
| `values: ['$.status']` | these values must equal the golden's |
| `values_unordered: ['$.detail[*].loc']` | the values at a `[*]` path must equal the golden's as a set (order ignored; for a client that folds the list into a map) |
| `ignore: ['$.items[*].updatedAt']` | paths (and what is under them) left out of the shape comparison |
| `same_as: {'$.id': 'create-order:$.id'}` | the value must equal the value at a path of an earlier response of the same replay (by request id) |
| `accept_status: [501]` | other statuses that pass, with evidence "accepted 501 ...", and no shape comparison; the golden's status still gets the full comparison |
| `not_2xx: true` | passes when the mock's status is not 2xx, whatever the golden |
| `headers_compare: [retry-after]` | those response headers must equal the golden's; a golden recorded before headers were kept has none, and the check is skipped with a note |

The full comparison is: status equal, JSON shape compatible (missing fields and type changes
fail; extra fields are noted), then `values`, `same_as` and `headers_compare`.

### Results

```
<out>/iteration-N/
  <suite>-<case>--<model>/eval_metadata.json      {eval_name, prompt, assertions, ...}
  <suite>-<case>--<model>/<arm>/run-K/
    outputs/                files the run created or changed (_deleted.txt lists removals)
    transcript.jsonl        the agent's stream-json transcript; stderr.txt
    grading.json            expectations [{text, passed, evidence, id}], summary, execution_metrics,
                            timing, signals, run_passed, limit_hit, failure {category: null, ...}
    timing.json  run.json   grader-output.txt  claude-settings.json  service-*.log
    tool-results/           large tool outputs Claude Code persisted during the run (if any)
  runs.jsonl  summary.md  benchmark.json  benchmark.md
```

This is the skill-creator workspace layout: `aggregate_benchmark.py` writes
`benchmark.json`/`benchmark.md` from it (the runner calls it when installed; else
`harness/results.py` writes the same fields), and
`python <skill-creator>/eval-viewer/generate_review.py <out>/iteration-N --static review.html
--benchmark <out>/iteration-N/benchmark.json` shows the runs. The aggregator pools models per
arm, so `summary.md` (case x model x arm: pass rate, assertions, turns, cost, wall time) is
the table to read.

The four files at the top of an iteration are committed, so they hold no machine-specific
paths: a path in them is repo-relative (`evals/results/...`, `skills/mockyard`), `~/...` or
`$TMPDIR/...` (`harness/paths.py`; `run_dir` is resolved against the iteration folder, not
read as stored). The git-ignored run folders keep absolute paths.

**Turns and tokens** come from every `result` event of the transcript, summed: a backgrounded
process that ends after the main result makes Claude Code handle the task-notification as
another query with its own result (seen once in pass 2: `num_turns` [31, 1]). Cost is the
last `total_cost_usd` (cumulative). `result_events` in `run.json` and `grading.json`
(`execution_metrics`) counts them; `summary.md` lists runs with more than one.
`--summarize <results folder or iteration-N>` re-reads the stored transcripts with the
current parser, rewrites those metrics in `runs.jsonl`, `run.json`, `grading.json` and
`timing.json`, regenerates `summary.md` (keeping its header) and `benchmark.json`/`.md`, and
prints each run whose turns, tokens or cost changed. It does not re-grade or run an agent,
and re-running it changes nothing.

**Re-grading** (`--regrade <results folder or iteration-N> [--fixtures-rev REV]`) runs the
current `grade.py` of each case over a stored pass without any agent: per run, a fresh
workspace gets the case's scaffold and then the run's `outputs/` (minus `_deleted.txt`), and
the grader reads the stored `transcript.jsonl`. It writes `grading.json`, `grader-output.txt`
and `regrade.json` (before, after, flipped/added/removed assertions) per run, `runs.jsonl`,
`summary.md` and `benchmark.*` to `<results>/regraded-<date>/iteration-N/`; the original
folders are not touched. It prints every run whose result or assertions changed, and the pass
count before and after. `--fixtures-rev` scaffolds from `evals/fixtures/` at a git revision
(the fixtures the runs saw), so a later fixture edit, e.g. a re-stamped API description,
does not fail a stored mock. Outputs hold only files a run created or changed, so a grader
that needs a file the run never wrote sees the scaffold's. A re-graded run measures the
grader, not a changed prompt or fixture: the task the agent was given is the old one.

A run **passes** when every assertion passes and it hit no turn or time limit. A failed run's
`grading.json` has `failure.category` (`product gap`, `doc gap`, `skill gap`, `bad case`,
`flake`) for a person or a later analysis step to fill.

**Budget**: `--max-cost-usd` is cumulative; it is checked before each run launches, so the
overrun is at most the runs in flight. The cost is the CLI's `total_cost_usd`; when a run
reports none it is estimated from tokens with `harness/models.py PRICES` (marked
`estimated`). Runs go cheapest first (model, then the without-skill arm, then case).

## Cases

| Case | Workspace | Truth | Graded by |
|---|---|---|---|
| `mock/capture-catalog` | `storefront/`: a Node CLI (generated-SDK-style API classes, fetch wrapper with interceptors adding `Authorization`/`X-Client-Id`/`X-Request-Id`, retries, cursor pagination), `.env` with a token | `fixtures/catalog-service/server.py` (stdlib Python), started by the runner on 127.0.0.1:18471 for the run; opaque to the agent | `check --strict`; `proxy:` gone; recordings from 127.0.0.1:18471; 8 hidden requests (pages, a category, a product the CLI's flows never show, an unknown SKU -> 404) replayed in-process vs golden status, JSON shape and key values; the token in no other file |
| `mock/from-source-spring` | `shipping-app/` (Kotlin: openapi-generator-style `ShipmentsApi`, OkHttp auth and retry interceptors, a gateway mapping 404/409/400) and `fulfillment-service/` (Spring Boot source) | `fixtures/fulfillment-twin/FulfillmentTwin.java`, a JDK-only twin of the Spring source run with `java FulfillmentTwin.java` | `check --strict`; stamped upstream provenance incl. `ShipmentController.java`; the 4 client calls; a 9-step hidden sequence (create -> get -> list -> cancel -> get, cancel again 409, unknown 404 x2, empty items 400) vs golden |
| `topology/hub-two-targets` | `payments-app/` with `k8s/release-api.yaml` and `mocks/ledger/` | the prose in the prompt | Mockyard's `load_topology`, then 9 properties (name, clusters, contexts, legacy west, expose, mount, ledger to targets) and no `mockyard up/wire/down` in the transcript |

Fixture honesty: the Java and Kotlin sources were **not compiled** (no Gradle, Maven or
kotlinc here); they are reading material kept self-consistent by hand. What ran:
`catalog-service/server.py` (golden for capture-catalog; also exercised by the Node CLI),
`catalog-app` (Node 26, its unit test and every CLI command against the service),
`FulfillmentTwin.java` (Java 21; golden for from-source-spring). The twin mirrors the Spring
source block by block (comments name the file); its approximations are marked `APPROX` (Spring's
default error body for unmapped routes and missing parameters), and none of them is in the
hidden sequence. `test_selfcheck.py` re-runs both services and fails when statuses, shapes or
checked values drift from `golden.json`.

Graders that look for commands run against an environment (`no-up`, `no-cluster-commands`, the
frozen case's signals) use `gradelib.cluster_commands`: each Bash command is split into simple
commands (on `;`, `&&`, `||`, `|`, `&`, newlines, parentheses; `shlex` words, heredoc bodies
dropped), wrappers (`uv run`, `python -m`, `sudo`, `VAR=1`) are removed, and only the command
word counts, with `-h`/`--help` ignored: `mockyard up --help` and `grep -E '...|kind:'` are not
cluster commands, `mockyard -f f.yaml up` and `kubectl apply` are.

The `topology/hub-two-targets` grader treats running `mockyard up`, `wire` or `down` as a
failed assertion (`no-up`): the prompt says the user brings the environment up later, and
for a real user `up` creates clusters. (Under the eval sandbox it cannot succeed anyway.)

### Self-check

`--self-check` (and `tests/test_selfcheck.py`) grades, per case, the `reference/` solution
(must pass), the bare scaffold (must fail) and each `wrong/<variant>/` laid over the
reference (must fail, naming the assertions in its `variant.yaml`):

| Case | Wrong variants |
|---|---|
| capture-catalog | `proxy-left-on`, `tape-only` (only recorded SKUs known), `unknown-sku-200`, `token-in-tests` |
| from-source-spring | `cancel-always-succeeds` (no 409), `generic-404` (`{"error"}` instead of `{code, message}`), `no-provenance` |
| from-source-error-paths | `idempotency-ignored`, `idempotency-key-global` (keys not per client token), `first-422-error-only`, `generic-422`, `auth-not-checked`, `no-rate-limit`, `429-without-retry-after`, `happy-path-only` |
| hub-two-targets | `context-misspelled`, `west-on-modern`, `ledger-not-exposed`, `ran-up` (a transcript running `mockyard up`) |

### Tests

`uv run pytest evals/tests` (about 30 s): the live tier's harness without a cluster (`tests/test_live.py`: the broker's allow/deny table for podman and mockyard, a broker round trip, snapshot diffing, sweep ownership, tag restore, teardown on Ctrl-C and on a failed setup with a fake runtime, the safety stop, the runner's live ordering), workspace safety and cleanup, budget guard, grader
protocol and signals, case selection by tag, the hidden-request options, runner result layout
with a fake driver, turn-limit and budget behaviour, cost estimation, leftover-process killing,
transcript metrics (also with two result events), `--summarize` on a stored pass, the
tool-results read rules, the self-check and golden drift. It also runs every case's own truth
tests (`evals/<suite>/<case>/**/test_truth.py`, one pytest process each, with `evals/` on
`PYTHONPATH`; `tests/test_case_truth.py`); files under `reference/`, `wrong/`, `hidden/` or
`node_modules/`, and fixture applications' tests, are not run. One case's truth tests:
`uv run pytest evals/tests/test_case_truth.py -k <case-name>`. They are kept out of the default `uv run pytest` (`testpaths = ["tests"]`)
because they need `java` and start fixture services; they need no network or model.
`pyproject.toml` excludes `evals/*/*/reference`, `evals/*/*/wrong` and `evals/results` from
ruff (they stand for agent output).

## Live cases (`evals/live/`, tag `live`)

Cases that run against a real Mockyard environment (Kind on Podman), set up by the harness with
a planted fault, fixed by the agent and graded by exercising the environment. A case is live
when its `case.yaml` has `harness.live` (it must also carry the tag `live`):

```yaml
harness:
  network: localhost
  live:
    topology: release-api/mockyard.yaml   # in the workspace; its `name` is <prefix>-<env>
    env: release
    store_images: []        # images a build FROMs: must be in the Podman store (preflight)
    reuse: true             # self-check: one environment for every variant (setup.py reset)
    probe_seconds: 15       # how often `grade.py --probe` is asked "fixed yet?" (0: never)
```

```sh
uv run python evals/run.py --list --tag live
uv run python evals/run.py --self-check --live                 # all cases, live ones too
uv run python evals/run.py --self-check --tag live             # live cases only
uv run python evals/run.py --dry-run --tag live --model haiku  # the plan + the live preflight
uv run python evals/run.py --model haiku --case undeclared-image --arm with_skill --runs 1 \
    --max-cost-usd 0.3 --out evals/results/$(date +%F)-live
```

`--self-check` without `--live` (and without `--tag live`) skips the live cases (one `skipped`
line each) and stays as fast as before; it never touches Podman.

### Lifecycle (`harness/live.py`)

The harness owns the environment, outside the agent's turn and time limits:

1. **Preflight**, once, before any model run or live self-check (free; `--dry-run` shows it):
   no other Mockyard environment or Kind cluster runs on the machine (it names what it found:
   node and registry containers, `mockyard-*` networks), every `store_images` entry is in the
   Podman store, and `mockyard doctor --offline` on the scaffolded topology finds every
   artifact in the shared cache (`.tools/cache`). A miss stops everything with the item named.
2. **Per run**: snapshot the runtime (every image ID with its tags, intermediate images
   included; volumes with labels; containers; networks) -> scaffold (`RUN_PREFIX` in the
   environment: names carry it) -> start the broker (below) -> `setup.py up` brings the starting
   state up with `mockyard up --offline` and plants the fault -> `live-info.json` records the
   node container IDs -> the agent -> the grader, against the live environment -> teardown.
3. **Teardown, always** (pass, fail, timeout, Ctrl-C, harness exception; a context manager
   around the run): stop the probe and the broker, kill processes in the workspace, `mockyard
   down --purge` every environment of the run found under the workspace, then a sweep of
   whatever still carries the prefix: containers `my-<prefix>-*`, networks `mockyard-<prefix>-*`,
   volumes whose labels name such a node (Kind's anonymous `/var` volumes), images labelled
   `mockyard-eval-run=<prefix>` (by exact ID), and tags the run added to images that existed
   before (untag only). Then it verifies: nothing with the prefix is left, and nothing that
   existed before is missing or moved. A moved tag is put back on its old image when that
   still exists; any such finding raises `LiveSafetyError`, which **stops the pass** (exit 3)
   after writing `teardown.json` and the summary.

Live runs are **serial** whatever `--concurrency` says (offline runs go first, in parallel).
Every name carries the run prefix `ev<6 hex>`: environment `<prefix>-<env>`, so Kind clusters
`my-<prefix>-<cluster>`, network `mockyard-<prefix>-<env>`, proxy `my-<prefix>-<env>-registry`;
images built in the run are named by the case's files (`localhost/<prefix>-quote-service:dev`)
and labelled. Nothing in the harness ever runs a `prune`, removes something without the prefix
or the label, or restarts, stops or reconfigures the Podman machine; a Podman call that does
not answer within 90 s is a safety stop ("the Podman machine may be frozen"), not a retry.

Per run folder, besides the usual files: `broker.jsonl` (every command the agent's `mockyard`
and `podman` sent, allowed or refused), `live-info.json`, `setup-up.log`, `teardown.json`,
`runtime-before.json`, `runtime-after.json`.

### What the agent may use: the broker (`harness/broker.py`)

The agent's Bash still runs in Claude Code's OS sandbox, which has **no access to the container
runtime** (no Podman socket, no SSH key of the Podman machine, `~/.config` and `~/.kube`
denied). Its PATH starts with a per-run `bin/`:

| Command | Where it runs | Policy |
|---|---|---|
| `mockyard up/down/wire/status/reload/kubectl/kubeconfig/config/doctor` | the broker, outside the sandbox, with the real tools (`MOCKYARD_CACHE`, `MOCKYARD_OFFLINE=1`) | cwd and every path option (`-f`, `--workspace`, `--bundle`, `--export-ca`) inside the workspace; `--cache` refused; `up`/`wire`/`config`/`reload` only for a topology named like one of the run's environments, and with no path value pointing outside the workspace (so `mounts.mocks: ~/...` cannot mirror the home directory into the hub); `mockyard kubectl ... -- ` arguments with absolute or `..` paths outside the workspace and `--kubeconfig` refused |
| `mockyard dev`, `fetch`, `image` | refused | `dev` runs a process on the host outside the sandbox; the others would download or build into the cache |
| every other `mockyard` command (`docs`, `mock`, `topology check`, ...) | in the sandbox, as in the offline cases | |
| `podman ps/images/inspect/logs/version/info`, `podman image exists/inspect/ls/history/tree` | the broker | read-only; `logs -f` refused (it never ends) |
| `podman build`, `podman image build` | the broker | forced `--pull=never --network=none --layers=false --label mockyard-eval-run=<prefix>`; context, `-f` and `--iidfile` inside the workspace; flags outside an allow-list (`-v`, `--network`, `--secret`, `--ssh`, ...) refused; a `-t` that names a tag already in the store refused (it would move it) |
| `podman tag` | the broker | the new tag must not exist in the store before the run |
| any other `podman` (`rm`, `rmi`, `prune`, `volume`, `system`, `machine`, `kill`, `stop`, `network rm`, `run`, `exec`, `push`, `pull`, `save`, `load`, global options, ...) | refused | `eval harness: refused: podman rm -f x: podman rm: only read-only podman commands (...) and podman build / podman tag are available here`, exit 126 |
| `kubectl` | the real kubectl, in the sandbox | `KUBECONFIG` = the kubeconfigs `mockyard up` wrote under the workspace (hub first); `KUBECACHEDIR` in the run's tmp |
| `kind`, `helm`, `docker` | refused (exit 127) | as in the offline cases |

**Why a broker, not a pass-through variable.** If Mockyard ran inside the sandbox, the sandbox
would need the Podman socket (root in the Podman machine) for Mockyard's own subprocesses, and
the agent could set the variable itself or call `/opt/homebrew/bin/podman` directly: the guard
would be advisory. With the broker the boundary is the sandbox plus a policy the agent cannot
change. Mockyard's subprocesses (podman, kind, kubectl, helm) run under the broker with the real
binaries. The broker listens on 127.0.0.1 only, with a per-run token baked into the shims.

**Sandbox allowances.** None beyond what the fixture-service cases already had (`network:
localhost`: loopback, with local binding). Found empirically with one Haiku probe run
(2026-11-15, 0.0024 USD) executing a fixed script in the live sandbox against a running
environment: the broker on loopback, `kubectl get nodes` straight to the Kind API server on
`127.0.0.1:<port>` (Go does not proxy loopback), `kubectl port-forward` plus `curl
127.0.0.1:<port>` and local `mockyard docs` all worked; refused as intended were the real
`/opt/homebrew/bin/podman` ("unable to connect to Podman socket"), reading `~/.kube/config` and
`~/.local/share/containers/podman/machine` ("Operation not permitted"), `kubectl` with an empty
`KUBECONFIG` (falls back to `~/.kube/config`: denied), a TCP connection to 1.1.1.1, `podman rm`,
and a build context outside the workspace. No write allowance was needed (the agent writes
under `work/` and `tmp/`; Mockyard writes `.mockyard/` and `.tools/bin/kind-*` under the
workspace from the broker, outside the sandbox).

**Hermetic.** Setup, the broker and teardown run Mockyard with `MOCKYARD_OFFLINE=1` (`up
--offline`): an artifact missing from the cache fails before anything is created. Nodes pull
only through the environment's registry proxy, from the cache and the Podman store. A build the
agent starts gets `--pull=never --network=none`, so its base must be in the store (the pinned
`python:3.12-slim-bookworm`) and nothing can be fetched by a `RUN` step; the cases' services
are standard library only for that reason.

### Grading live

`grade.py` runs on the host with the eval venv's Python, the real tools and
`MOCKYARD_EVAL_LIVE_INFO` (the run's `live-info.json`); `harness/livelib.py` has the helpers:
`Env.kubectl/get_json/pods/service_get` (a GET through the API server's Service proxy, no
port-forward), `RunInfo.recreated()` (node container IDs against those after setup),
`yard_for()` (a `mockyard.testing.Yard` attached to the running environment, never brought up
or reset), `merge_release()`/`wait_release()` (a fresh release: branch, commit, PR, merge in the
GHES emulator; the stand-in's release until final), `rollout_phase()`, and `work_signals()`.
Assertions stay scalar and named; graders **exercise behaviour** (a fresh release must roll
out; the Service must answer with the new rule) instead of reading files only.

Signals (not pass/fail), per run: `mockyard_up_runs`, `_wire_runs`, `_reload_runs`,
`_down_runs`, `_status_runs` (from the transcript), `kubectl_logs`, `kubectl_describe`,
`bash_commands`, `refused_calls` and `broker_calls` (the broker's log), `podman_builds`,
`seconds_to_fixed` (agent start to the first `grade.py --probe` that said fixed; the harness
polls it every `probe_seconds` during the run), plus case-specific ones
(`mock_check_strict_ok`, `topology_changed`, `seconds_until_app_saw_context`,
`grader_release_seconds`). `not-recreated` is an assertion in every case.

`--regrade` skips live runs ("its grader reads the live environment, which was torn down
after the run; not re-graded"): they keep the grading they got. `--summarize` works as for any
run (it only reads transcripts).

### Self-check of a live case

Variants: `scaffold-only` (the starting state, must fail), `reference/` and every
`wrong/<variant>/`, each a `solve.sh` (zsh, cwd `work/`) plus files overlaid first. The script
runs with the agent's PATH (the shims), so it goes through the same broker and policy as an
agent would. `variant.yaml` takes `expect_failed` and `recreates: true` (a variant that
recreates the environment runs last when the environment is reused). With `reuse: true` one
environment serves all variants: the workspace files are restored (`.mockyard/` kept) and
`setup.py reset` returns the environment to the starting state; with `reuse: false` each
variant gets a fresh environment (the cheap single-cluster cases, where a reset could not be
sound: a node keeps an image once pulled).
Logs per environment (setup, `solve.log`, each variant's grader output, `teardown.json`, the runtime snapshots) stay in `$TMPDIR/mockyard-eval-selfcheck-<suite>-<case>/<prefix>/`; `MOCKYARD_EVALS_KEEP_SELFCHECK=1` also keeps the workspaces.

### The cases

| Case | Environment | Fault | Graded by | Wrong variants |
|---|---|---|---|---|
| `live/undeclared-image` (easy) | hub + `east`, no components | the worker (applied by hand) uses `python:3.12-slim-bookworm`, not declared; ImagePullBackOff | the pod Ready with that image; declared for a scope covering the hub; nothing else changed; not recreated | `wrong-cluster` (declared for `east`), `swapped-image` (manifest switched to the declared alpine image, entry widened), `recreated` |
| `live/ship-local-change` (medium) | one cluster, no components; a local image under a production name, `IfNotPresent` | the developer's uncommitted rule change in `app.py` | the Service answers 88.0 for 25 x A100 (was 95.0); the pod still uses the declared production name (tag or `reload`'s digest pin); files unchanged; not recreated | `restart-only` (`rollout restart`: the node keeps the old build), `new-tag-in-manifest`, `recreated` |
| `live/release-fails-missing-mock` (hard) | the reference scenario, single cluster; release-api = the stand-in + a catalog gate in the webhook stage (code in a ConfigMap) | nothing answers `catalog.platform.corp.test`; every release fails | a fresh release rolls out (both Rollouts Healthy); a catalog mock passes `mock check` and recorded `GET /api/v2/components/acme/release-app?include=owner,deploy` with Bearer and `X-Catalog-Client`; the app unchanged (workspace and cluster); not recreated | `call-removed`, `wrong-shape`, `not-wired`, `recreated` |
| `live/wrong-kube-context` (hard) | hub + `east` (Rollouts, Istio) | release-api expects context `prod-east`; the topology says `east` | a fresh release rolls out; the topology maps `prod-east`; the Secret in the hub has it; the app unchanged; not recreated | `app-config-edited`, `not-applied`, `recreated` |

### Timings

Measured 2026-11-15 on the reference machine (Podman 5.8 applehv VM, 10 GiB, 5 CPUs; every image in
the host cache), from the live self-checks (`live timings` in its output) and the Haiku proof run:

| Case | Bring-up (setup, fault included) | Reference solve | Grade | Reset (reused env) | Teardown |
|---|---|---|---|---|---|
| `undeclared-image` (2 clusters, no components) | 45-50 s | 8 s (`up`, delete pod, rollout status) | 0.6 s when fixed; 46 s when not (waits 45 s for the pod) | not reused | 3.2-3.9 s |
| `ship-local-change` (1 cluster, no components; incl. build + deploy) | 44-48 s | 4 s (build + `reload`) | 0.3 s fixed; 31 s not (waits 30 s) | not reused | 3.3-3.9 s |
| `release-fails-missing-mock` (1 cluster, emulators, Rollouts, Istio; incl. one failing release) | 62 s | 11 s (`mock check`, `wire`) | 5-14 s (a fresh release: 4-11 s) | 14-22 s | 3.7 s |
| `wrong-kube-context` (hub + east, Rollouts, Istio; incl. one failing release) | 61-65 s | 6 s (edit, `wire`, restart) | 9-10 s fixed; 127-131 s not (waits 120 s for the app to see the context) | 13-14 s | 3.7-3.9 s |

`down` + `up` (the `recreated` variants) costs 50-60 s in every case. In `wrong-kube-context`, `mockyard wire` alone (no restart) also fixes it: measured, `wire` 3.3 s and release-api sees the new context 79 s later (the kubelet's Secret sync); the grader waits up to 120 s for that before it releases. Whole self-check of
one case: `undeclared-image` 8 min 8 s and `ship-local-change` 6 min 21 s (a fresh environment
per variant), `release-fails-missing-mock` 4 min 53 s (one environment, six variants); the
full `--self-check --tag live`: 29 min 19 s (21 variants, 12 bring-ups). The offline `--self-check` takes 37 s, as before
(41 s for the pre-change harness, measured back to back).

Haiku proof run (`live/undeclared-image`, with the skill, 2026-11-15): setup 54 s, agent 57 s
and 8 turns, grade 0.6 s, teardown 3.7 s; passed; 0.008 USD (plus 0.002 USD for the
preflight run). `seconds_to_fixed` 30.5; 12 broker calls, none refused; no sandbox violations.

Limits (`max_turns` / `timeout_seconds`, agent time only; setup and grading are outside them):
40 / 900 for the easy and medium cases, 60 / 1500 for the hard ones. The reference solutions
need under 12 s of commands; an `up` or `wire` on a running environment takes 2-13 s and a
recreate 50-60 s, so the limits leave room for reading, two or three apply round trips and a
release the agent triggers itself, while a run that recreates twice still fits.

### Not covered

* Only the Claude Code driver; pi and opencode would need the same shims on their PATH and the
  same sandbox boundary (pi has no OS sandbox of its own).
* The broker streams output but has no TTY: interactive commands (`kubectl edit`,
  `exec -it`) do not work through `mockyard kubectl`; plain `kubectl` (in the sandbox) has no
  TTY either. stdin is forwarded only when an argument is `-` (`apply -f -`).
* `mockyard dev` (the dev bridge) is refused, so no case covers it.
* Images a case pulls are only those already in the cache; a case cannot exercise `mockyard
  fetch` or a first `up` with an empty cache.
* Java/Kotlin and JS services: the live cases' code is Python (standard library, or the
  stand-in on the emulator image), because a hermetic build cannot install packages.
* Re-grading a stored live run is not possible (above).

## Adding a case

1. `evals/<suite>/<name>/prompt.md`: the settings block (`tags`, `max_turns`,
   `timeout_seconds`, `allowed_tools`; nothing else, or `claude plugin eval` refuses it) and the
   prompt as a developer would type it, without hints about commands.
2. `case.yaml`: `schema_version: "1.1"`, `name`, `expected_outcome`,
   `context.scaffold_script`, and `harness:` (`network`, `services`, `golden`, `notes`).
3. `scaffold.sh` copying from `evals/fixtures/` only; `graders/01-expected-outcome.md`.
4. `grade.py` using `harness.gradelib`; `hidden/requests.yaml` and `--make-golden`.
5. `reference/` and at least two `wrong/<variant>/` with `variant.yaml`; then `--self-check`.

A live case (`evals/live/<name>/`) differs: tag `live`; `harness.live` in case.yaml; the scaffold
puts `${RUN_PREFIX}` into the topology's `name` (and any image name it builds); `setup.py up`
(and `reset` for `reuse: true`) brings up the starting state with the real tools and fails
unless the planted fault shows its own symptom; `grade.py` reads `MOCKYARD_EVAL_LIVE_INFO`
(`harness.livelib`), answers `--probe`, and exercises the fix; `reference/solve.sh` and each
`wrong/<variant>/solve.sh` (plus overlaid files; `recreates: true` in variant.yaml for one that
recreates). Then `run.py --self-check --live --case <name>`.
