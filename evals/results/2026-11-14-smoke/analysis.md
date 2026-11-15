# Smoke pass 2026-11-14: analysis

**Setup**
- Runs: `iteration-1/`, 12 runs (3 cases x Haiku 5.5 / Sonnet 5.5 x with / without skill, 1 run each).
- Runner: Claude Code 2.1.318 through `evals/run.py`, in the sandbox described in `evals/README.md`.
- Skill: the real `skills/mockyard` (sha256 `689019ae2d351ee1`), not the stand-in.
- Product: mockyard venv source digest `574685f401b7ec5c`.
- Raw numbers: `iteration-1/summary.md` and `iteration-1/benchmark.json`.
- `aborted-sandbox-1/` and `aborted-hang-2/` hold runs from two harness bugs (README, "Isolation"). They are not counted here.

**Read this as a harness shakedown and a first baseline, not a skill measurement.**
- There is one run per cell.
- Every run passed, so these cases do not separate the models or the arms on correctness.
- The only differences are turns, tokens, cost and wall time, and with n=1 those are suggestive, not significant.

## Results

| case | model | without skill: turns / cost / wall | with skill: turns / cost / wall |
|---|---|---|---|
| mock/capture-catalog | haiku | PASS 39 / 0.047 / 210 s | PASS 30 / 0.036 / 168 s |
| mock/capture-catalog | sonnet | PASS 22 / 0.360 / 110 s | PASS 20 / 0.288 / 92 s |
| mock/from-source-spring | haiku | PASS 40 / 0.110 / 244 s | PASS 32 / 0.051 / 209 s |
| mock/from-source-spring | sonnet | PASS 27 / 0.472 / 140 s | PASS 13 / 0.305 / 78 s |
| topology/hub-two-targets | haiku | PASS 24 / 0.017 / 69 s | PASS 15 / 0.014 / 48 s |
| topology/hub-two-targets | sonnet | PASS 12 / 0.196 / 40 s | PASS 8 / 0.115 / 28 s |

- Cost is Claude Code's reported `total_cost_usd`.
- This pass cost 2.01 USD (preflight included). The whole task, including the spike, probes and the two aborted passes, cost about 2.29 USD; the aborted figures include two estimates from tokens for killed runs.

## Question: what does the skill add beyond the product?

The without-skill arm is not blind. The installed package answers `mockyard docs` (workflows first in the listing) and ships `mockyard/_skill/SKILL.md`. In this pass **no without-skill run read the packaged SKILL.md** (0 reads of `_skill` in any transcript); in the earlier aborted pass one Haiku run did.

So the comparison here is "skill" against "the product's own CLI and docs". Measured from the transcripts:

| run | tool calls (without -> with) | call # of the first `mockyard docs workflows/...` (without -> with) |
|---|---|---|
| capture-catalog haiku | 38 -> 28 | 10 -> 3 |
| capture-catalog sonnet | 21 -> 18 | 5 -> 2 |
| from-source-spring haiku | 39 -> 30 | 12 -> 3 |
| from-source-spring sonnet | 26 -> 11 | 10 -> 2 |
| hub-two-targets haiku | 23 -> 13 | 12 -> 3 |
| hub-two-targets sonnet | 11 -> 6 | 6 -> 2 |

**Answer, with evidence:**
- With the skill, every run took fewer turns, cost less and finished faster. Pooled per arm, the aggregator gives -32 s and -375k tokens per run, with an identical 100 % pass rate.
- The mechanism is visible in every pair. The with-skill run calls `Skill mockyard` first and then opens the right workflow page as its 2nd or 3rd call.
- The without-skill run spends 5 to 12 calls on discovery first: reading the application, `mockyard --help`, `mockyard mock --help`, `mockyard docs --help`, and wrong guesses.
  - capture-catalog haiku without: `mockyard record --help`, then `mockyard docs workflows/record` (`error: no topic 'workflows/record'`).
  - hub-two-targets haiku without: `mockyard docs topics` (`error: no topic 'topics'`), then `mockyard docs search topology` (`unrecognized arguments`), then the right `mockyard docs --search topology`.
- Once on the workflow page, both arms followed the same path:
  - capture: `mock new --proxy`, `mock run &`, drive the CLI, `capture --write [--generalise]`, replace the replay handlers with a product table, `check --strict`;
  - spring: read controller, error handler and DTOs, `mock new`, write handlers, `stamp`, `check --strict`;
  - topology: `docs topology`, write the file, `doctor --no-network`.
- The skill did **not** steer any run away from a wrong *result*: both arms reached the same outcome. Sonnet from-source-spring halved its turns (27 -> 13), mostly by skipping the manual exploration of `mockyard docs mocks` and the scan detour.
- The skill did not change error-case handling either. Both arms used `(body, status)` tuples for the service's `{code, message}` errors, read the Spring source for messages, and stamped provenance.
- Conclusion: on these cases the skill adds **routing** (which workflow, which page, which done-check) worth about 20-50 % fewer turns. It adds no capability the product lacks.
- The cheapest way to get most of that benefit without the skill is in the product, not the skill:
  - `mockyard --help` and `mockyard mock --help` could end with "Start here: `mockyard docs workflows/start-here`";
  - `mockyard docs` could accept `topics`, `search <words>` and `record` as aliases (the errors above).
- The skill's own value would then be the trigger, plus the done-check table.
- To measure the skill's effect on correctness, the cases have to get harder: both models passed every assertion here (see "Case strength" below).

## Per run

### mock/capture-catalog, Haiku, without skill: PASS (39 turns)
- **What it did**
  - Read the CLI and `.env` (masking the token), probed the dev instance with curl, read `mockyard docs mocks` and `workflows/add-a-mock`, `mock new catalog --proxy http://127.0.0.1:18471`, `mock run` in the background, drove `health`, `categories`, `list`, `list --category`, `show` (including an unknown SKU), and `capture --url ... --write`.
  - Then **re-drove `show` for all 10 SKUs** and captured again, because "Only 3 product detail pages are recorded" before writing a data-backed `mock.py`.
  - Removed a probe recording (`KIT/1001`), added self-tests, `check --strict` (18 recordings, 18 faithful), then compared all 14 CLI commands between the dev instance and the mock: "All 14 CLI commands match the dev instance on stdout and exit code."
- **Where it went wrong:** nothing in the result.
- **Friction**
  - `pkill`/`kill` are refused under the sandbox ("pkill: Cannot get process list", "kill 75850 failed: operation not permitted"), so the proxy-enabled `mock run` on 8089 kept running.
  - It worked around that by `POST /__mocks/mocks/catalog/reload` with `force` so the old host dropped `proxy:`.
  - The harness killed 2 leftover processes.
- **Category:** none (pass). Friction is a harness/sandbox artifact.
- **Smallest change**
  - Product: `mockyard mock run` writes a pidfile and `mockyard mock stop` (or `POST /__mocks/shutdown`) stops it, so an agent can stop what it started without `kill`.
  - Docs: the capture workflow could say "edit, then `POST /__mocks/reload` or run with `--reload`" instead of restarting.

### mock/capture-catalog, Haiku, with skill: PASS (30 turns)
- **What it did:** `Skill mockyard`, `docs workflows/add-a-mock` at call 3, read the client code, curl-probed the service, `mock new --proxy`, `mock run &`, drove the CLI, `capture` then `capture --write`, read `docs mocks` sections for the handler API, wrote `mock.py` (products, cursor paging, category filter, 404/400/401 bodies), rewrote `mock.yaml` without `proxy:`, verified on a fresh port, grepped for the token.
- **Where it went wrong:** it lost about 4 calls trying to stop the old server ("operation not permitted: ps", "kill 78751 failed") and moved to port 8190.
- **Category:** none (pass). Sandbox friction as above.
- **Smallest change:** same as above (a `mock stop`).

### mock/capture-catalog, Sonnet, without skill: PASS (22 turns)
- **What it did:** found `mockyard docs workflows/add-a-mock` at call 5, `mock new --proxy`, `mock run &`, drove every CLI command, `capture --write --generalise --drop-proxy`, replaced the lookup handler with a small model, self-tests, `check --strict` (13 faithful), fresh-port verification, `calls --unmatched`.
- **Where it went wrong**
  - Its `Read` of the persisted docs output was denied: "File is in a directory that is denied by your permission settings". The 33 KB `mockyard docs mocks` page overflowed into a file under `~/.claude/projects/...`, which the harness denies.
  - It re-read the page in slices with `sed`.
- **Category:** none (pass). The denial is a **harness flaw**, the page size a **doc gap** (below).

### mock/capture-catalog, Sonnet, with skill: PASS (20 turns)
- **What it did:** `Skill`, `docs workflows/add-a-mock` at call 2, then the same path as without: `capture --write --generalise --drop-proxy`, a real model in `mock.py`, `check --strict`, a second `mock run` on 8090 after `pkill` failed ("the second server failed to bind and the old one answered").
- **Category:** none (pass). Same sandbox friction.

### mock/from-source-spring, Haiku, without skill: PASS (40 turns)
- **What it did:** read the whole Spring tree and the Kotlin client first, found `mockyard docs` at call 12, read `docs mocks` and the add-a-mock workflow (starting point C), `mock new`, wrote `mock.py` plus `validation.py` and `warehouse.py`, 14 self-tests.
- **Where it went wrong**
  - First `check` failed with 7 self-tests: "TypeError (mock.py:73): unsupported operand", because `mock.state.next_id()` returns a string and it did `100000 + next_id()`.
  - It read the installed helper's source to confirm, fixed it with `int(...)`, then stamp and `check --strict` passed.
  - `mock run` then failed: "error while attempting to bind on address ('127.0.0.1', 8089): [errno 1] operation not permitted". It drove the mock in-process with a throwaway script instead.
- **Category:** pass. The bind failure is a **bad case** (the case gave no localhost binding); the `next_id` confusion is a small **doc gap**.
- **Smallest change**
  - Case: `harness.network: localhost` for this case (done after the pass, in `case.yaml`).
  - Docs: in `mocks.md`, say `next_id(prefix)` returns a string (`"1"`, or `"scan-1"` with a prefix) and show `f"shp-{100000 + int(mock.state.next_id())}"`.
  - Or product: `next_id(start=100001)`.

### mock/from-source-spring, Haiku, with skill: PASS (32 turns)
- **What it did**
  - `Skill`, `docs workflows/add-a-mock` at call 3, read controller, DTOs, error handler and the Kotlin gateway, `docs mocks` for the API, `mock new`, wrote `mock.py`, `mock.yaml` (4 client calls with `file:line`, upstream paths) and 12 self-tests.
  - `check` warned `unused_route` for a warehouse-dispatch route it had added ("the app never calls the warehouse route") and removed it.
  - Then stamp and `check --strict`.
- **Where it went wrong**
  - `mock run` could not bind ("The sandbox blocks local port binding (`EPERM` ...)").
  - It wrote a throwaway in-process driver into the workspace (`work/scratch/flows.py`), then moved it out.
- **Category:** pass. Bind failure = **bad case** (fixed).
- **Note:** the skill's done-check "`calls <name> --unmatched` exits 0 after the application's tests ran" was impossible here: no Gradle (the app cannot run) and no binding. The agent said so honestly.

### mock/from-source-spring, Sonnet, without skill: PASS (27 turns)
- **What it did:** read both trees, found `mockyard docs` at call 10, persisted docs output denied (as above), `mock scan` ("Its only proposal is a false positive from a test file"; the 4 real calls are `unresolved`), wrote the calls by hand from `ShipmentsApi.kt`, probed `next_id()` in a Python one-liner before using it, `mock.py` mirroring Jackson's null handling, self-tests translated from `ShipmentControllerTest`, stamp, `check --strict`.
- **Where it went wrong:** `mock run` bind EPERM, so no live check.
- **Category:** pass. **Product gap** seen: `mock scan` cannot resolve `"$BASE/shipments/${encode(id)}"` with a `const val BASE` in the same class, and proposes `GET /` from a MockWebServer test.
- **Smallest change:** `scan` resolves Kotlin `const val`/companion constants used in string templates in the same file, and drops `server.url("/")` (MockWebServer) proposals in test files.

### mock/from-source-spring, Sonnet, with skill: PASS (13 turns)
- **What it did:** `Skill`, `docs workflows/add-a-mock` at call 2 ("Starting point C"), read both trees in two calls, wrote `mock.py` in one heredoc, checked `docs mocks` for a middleware API ("no `mock.middleware`, so I'm removing the auth check"), filled `mock.yaml`, stamp, removed an unused `/actuator/health` stub, `check --strict`.
- **Where it went wrong:** bind EPERM. It reported "I never confirmed that the app's own calls reach it" and named the setting to allow it.
- **Category:** pass. **Bad case** (fixed).
- **Note:** fewest turns of all mock runs. The skill's "do the steps in order" and starting point C made it skip `scan` entirely.

### topology/hub-two-targets, Haiku, without skill: PASS (24 turns)
- **What it did:** read the repo, looked for an existing topology, `mockyard --help`, two wrong `docs` invocations (above), `docs workflows/new-environment` and `docs topology` (persisted output denied once), then section reads (`topology#keys`, `#kubeconfigs-for-the-hub`, `#exposed-hub-services`), `docs legacy`, grep of `docs mocks` for "how mocks reach targets" ("Mocks reach targets only through `emulators.expose_to_targets`").
- Wrote the file, created `mockyard-config/`, ran `doctor --no-network -f mockyard.yaml`, read its FAILs and concluded they were all machine tools.
- **Category:** pass.
- **Doc gap:** the answer to "make a mock reachable from targets" is one sentence inside the Emulators section of `topology.md`. Haiku needed a grep to find it. `workflows/new-environment` could have a line "a project mock the targets call: `emulators.expose_to_targets: [<mock>]`".

### topology/hub-two-targets, Haiku, with skill: PASS (15 turns)
- **What it did:** `Skill`, `docs workflows/new-environment` at call 3, read the app files, read `docs topology` and two sections, wrote the file, ran the skill's done-check `mockyard doctor --no-network`.
- **Where it went wrong:** the done-check exits 1. Doctor FAILs `podman`, `kubectl`, `helm` (shimmed in the eval; absent on many laptops), and the agent had to reason that "The topology parses. The failures are the machine's tools".
- **Category:** pass. **Product gap** (and a skill nit).
- **Smallest change:** `mockyard topology check` (already in the plan), validating the file without machine checks and exiting 0/1 on the topology alone. Then the skill's done-check for "Topology written" points at it instead of `doctor`.

### topology/hub-two-targets, Sonnet, without skill: PASS (12 turns)
- **What it did:** read the repo, `docs` listing, `docs topology` in three slices, `docs workflows/new-environment`, `docs --search expose_to_targets`, wrote the file, created `mockyard-config/`, `doctor --no-network`. Same reading of the 3 FAILs as above.
- **Category:** pass. Same product gap.

### topology/hub-two-targets, Sonnet, with skill: PASS (8 turns)
- **What it did:** `Skill`, `docs workflows/new-environment`, `docs topology` plus two sections, wrote the file, `doctor --no-network`.
- **Where it went wrong:** its final message leads with "`mockyard doctor --no-network` exits 1, so the check hasn't passed". The done-check misleads the user about a correct file.
- **Category:** pass. **Product gap** (`topology check`) + **skill gap** (the done-check row names a command that fails on machines without Podman/kubectl/helm).

## Findings, ranked

1. **Product: `mockyard topology check`** (planned).
   - Every topology run ended with `doctor --no-network` exiting 1 for machine reasons, and the with-skill runs were told that this is the done-check.
   - Until it exists, change the skill's done-check row to "`mockyard doctor --no-network` shows no topology errors (machine FAILs are separate)".
2. **Product: stopping a mock host.**
   - All 4 capture runs left a proxy-enabled `mock run` behind that they could not kill under the sandbox. 3 of 4 spent 2-5 calls on it; one used the reload endpoint, three moved to another port.
   - Fix: `mock run` pidfile plus `mockyard mock stop`, or a control `POST /__mocks/shutdown`.
   - Docs: the capture workflow uses `--reload` from the start, so dropping `proxy:` takes effect in the running host.
3. **Product: discoverability without the skill.**
   - Without-skill runs reached the workflow page 3-10 calls later than with-skill runs, after errors like `no topic 'workflows/record'`, `no topic 'topics'` and `docs search topology` (unrecognized argument).
   - Fix: `mockyard --help` and `mockyard mock --help` end with "Start here: `mockyard docs workflows/start-here`"; `docs topics` and `docs search <words>` work as aliases.
4. **Docs: page size.**
   - `mockyard docs mocks` is about 33 KB, `docs topology` about 34 KB. Agents piped them through `sed -n` slices or `head`, or (under this harness) hit a denied overflow file.
   - Fix: workflow pages link the exact sections (`mockyard docs mocks#recordings-recordingsyaml`), and `mockyard docs <topic>` without a section prints a table of contents when the page exceeds, say, 8 KB.
5. **Product: `mock scan` on generated Kotlin clients.** It cannot resolve `"$BASE/..."` with a same-class `const val BASE`, and proposes `GET /` from a MockWebServer test (Sonnet without skill).
6. **Docs: `next_id()` returns a string** (Haiku without skill lost one check cycle on it).
7. **Docs: how a mock becomes reachable from targets** is hidden in the Emulators section; add one line to `workflows/new-environment`.

## Harness and case issues these runs exposed

- **Bad case, fixed after the pass:** `mock/from-source-spring` had `network: none`, so `mockyard mock run` could not bind 127.0.0.1 (EPERM in all 4 runs). `case.yaml` now has `network: localhost`.
- **Harness flaw, not fixed yet:**
  - The permission deny on `~/.claude` also denies the files where Claude Code stores large tool outputs (`~/.claude/projects/<workspace>/.../tool-results/`). 3 runs hit it.
  - A narrower deny is not straightforward: deny rules win over allow rules, and `~/.claude/projects/` also holds other sessions' transcripts, which mention the hidden material.
  - Option: run each agent with `CLAUDE_CONFIG_DIR` pointing at a per-run copy that holds only the credentials. Not tried: an empty config dir is not logged in.
- **Case strength:** both models passed all assertions in both arms. To separate the arms the cases must get harder or the assertions stricter. Candidates:
  - capture: the CLI's flows never show a product, and the agents fetched all 10 anyway;
  - spring: cancel after a warehouse `DISPATCHED` event the app handles;
  - topology: a single-cluster or mixed-profile twist.
- **Sandbox side effects on behaviour** (not product findings):
  - `nice(5) failed` on every `&`-backgrounded command;
  - `pkill`/`ps` refused;
  - `failed to copy trust settings of system certificate` from Node.
  - These cost turns in every arm alike.

## Failure categories

No run failed, so no `failure.category` was filled. Friction is categorised per run above.
