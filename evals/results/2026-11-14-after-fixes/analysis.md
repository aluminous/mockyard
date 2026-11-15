# Pass 2 (2026-11-14-after-fixes): analysis

Read-only work. Sources: `iteration-1/` transcripts, gradings and run.json; the three case folders; `docs/workflows/add-a-mock.md`, `docs/topology.md`, `skills/mockyard/SKILL.md`; `src/mockyard/mocks/capture.py` and `check.py`; `evals/harness/transcript.py`, `workspace.py` and `runner.py`. Nothing in the repo was changed.

## Executive summary
1. **The failures are real, not flakes.** All three are capture runs where the mock answers an unrecorded SKU wrongly. In the two Sonnet failures, the code `capture --generalise` generated was shipped as it was: a lookup table plus a recorded-404 fallback, so 7 known products get a 404. `check --strict` passed both. The Haiku failure deliberately turned unknown SKUs into 501. Main cause: a product gap in what capture generates and what check accepts. The case is fair.
2. **Most fixes worked.**
   - 0 `no topic` / `unrecognized arguments` / `is not a command` errors in 36 runs.
   - 18/18 without-skill runs went from `mockyard --help` straight to `docs workflows/start-here` on the next call.
   - All 12 topology runs ended on `topology check` exit 0.
   - 0 leftover processes, 0 second ports, `next_id(start=)` in 12/12 spring mocks with no TypeError, `scan` found the 4 Kotlin calls in 5/5 uses.
3. **One fix made things worse.** The table of contents for large pages hides the full example at the top of `docs topology`. 12/12 topology runs then needed `--full` or the H1 anchor. The H1 anchor dumps the whole 46.8 KB page. This is why Sonnet with the skill went from 8 to 12 turns on topology.
4. **A harness bug corrupts one cell mean.** The reported spring/Haiku/with-skill mean of 22.0 turns is wrong; the real value is 32.3. Run 3 has two `result` events and the parser kept the last one (`num_turns` 1). With that fixed, the skill shows no turn or cost benefit for Haiku on spring.
5. **The skill is still routing, not capability.**
   - Turns: fewer with the skill, with no overlap between arms, in 3 of 6 cells (capture Haiku, capture Sonnet, spring Sonnet).
   - Cost: lower with no overlap in 3 cells (capture Sonnet, spring Sonnet, topology Sonnet).
   - Pass rate: 17/18 with the skill, 16/18 without; that difference is not meaningful.
   - In substance, with-skill runs checked less: 0/6 with-skill capture mocks have self-tests (4/6 without), and 0/3 Sonnet with-skill spring runs served the mock live (3/3 without).

---

## 1. The three failures

The grader (`evals/mock/capture-catalog/grade.py`, `check_hidden`) replays `hidden/requests.yaml` in-process against the final mock. It compares status, JSON shape and the listed values with `golden.json`:
- `product-not-shown-by-the-flows`: `GET /v2/products/TLS-3003` → 200 with `$.sku`.
- `unknown-product`: `GET /v2/products/NOPE-0000` → 404 with `$.error`.

In the real service the detail shape equals the list-item shape, and the CLI's `list` walks every page. So every run had all 10 products in its recorded list responses.

### 1a. Haiku, without skill, run 3: `hidden-unknown-product` (501, service 404)
**What it did**
- Read `add-a-mock`, recorded the flows (lookups of KIT-1001, GAR-2003, TLS-3004, NOPE-9999) and ran `capture --generalise --write`.
- Then it chose: "I'll switch unrecorded inputs to a 501, which fails loudly" (call #19). It edited `_replay` and `_lookup` so anything unrecorded returns 501, and removed the generated recorded-404 fallback.
- A self-test then exposed missing SKUs. Recording more failed because its own handler shadowed the proxy: "Only three SKUs came back... the 501 lookup handler answers before the proxy is consulted" (#28).
- It deleted `mock.py`, re-added `proxy:`, looked up all 10 SKUs, re-captured, and spliced its 501 helpers back in.
- Final message: "Unrecorded input returns 501, not a guess... If you'd rather have a 404 there, it's a one-line change in `_lookup`."

**Why it failed:** NOPE-0000 was never recorded (only NOPE-9999), so it got 501.

**Classification:** model error (judgement), with a doc contribution.
- The workflow already says `--generalise` answers "any other value the recorded error (e.g. your unknown-name 404)", and step 5 says "Make it a mock, not a tape".
- Once all 10 products are known, an id outside them is the service's 404. The model optimised for "fail loudly" over fidelity and said so to the user.
- The case is fair: a captured mock that answers an unknown SKU differently from the service is wrong for CI that tests the CLI's "not found" path (exit 3).

**Smallest change**
- Docs, step 5 of the capture workflow: "When the mock knows the whole collection (every item the list returns), an unknown id gets the service's recorded error (404), not 501; 501 means a route or query you did not record."
- Product (also fixes 1b): see below.

### 1b. Sonnet, without skill, run 3, and Sonnet, with skill, run 3: `hidden-product-not-shown-by-the-flows` (404, service 200)
**What they did:** both recorded the flows with only 3–4 real SKU lookups, then ran `capture --write --generalise --drop-proxy` and kept the generated handlers. Without skill run 3 added a 400 for unknown categories and a self-test file; with skill run 3 added no self-tests.
- Without skill run 3: "I'll write it with `--generalise` so any other SKU gets a 404". In its final message: "The other seven products (`KIT-1002` and so on) show up in `list`, but `show KIT-1002` would get a 404. If CI needs that, say so".
- With skill run 3: "Unrecorded SKUs: any SKU I didn't record gets a 404". It also kept the generated `_replay`, so "an unknown category other than `nonexistent` gets the first recorded page".
- Both passed `check --strict`: "15 of 15 recordings replay faithfully".

**What separates them from the passing runs in the same cells** (from recorded lookups and the final `mock.py`):

| run | list handler | SKU lookups recorded | result |
|---|---|---|---|
| sonnet with 1 | data model built from recordings | all 10 ("show $s" for the rest of the list, #8) | pass |
| sonnet with 2 | `products.py` "in listing order", lookup over it | 3 | pass |
| sonnet with 3 | generated replay (first-page fallback) | 4 | **fail** |
| sonnet without 1 | `products.py` from the list recordings | 4 (TLS-3003 by chance) | pass |
| sonnet without 2 | `products.py`; "I'll also look up the remaining SKUs so every product is recorded" | all 10 | pass |
| sonnet without 3 | generated replay (first-page fallback) | 3 | **fail** |

- Every passing run in all 12 did step 5: a data-backed product table (8 runs), or looked up every SKU through the proxy (5 runs), or both.
- `--generalise` did not decide the outcome. All 12 used it, and its fallback for an unrecorded id is the recorded 404, which turns known products into 404.
- The two failures were also the shortest runs in their cells (20 turns / 92 s, and 15 turns / 49 s).

**Classification:** product gap (primary), plus model error (step 5 skipped). The case is fair: a back-office CLI's `show` of any listed product is an obvious use, and the list the mock serves itself names those SKUs. The pass-1 note that "agents fetched all 10 anyway" did not hold: only 5/12 did.

**Smallest change, product first**
1. **`capture`, when generalising a `{param}` family:**
   - Cross-check the values echoed in other recorded responses (here `$.items[*].sku` in `GET /v2/products` against `$.sku`).
   - If some were never looked up, say so and say what they will get: `GET /v2/products/{product_id}: 7 of 10 sku values seen in GET /v2/products responses were never looked up (KIT-1002, ...); they will get the recorded 404. Look them up through the proxy, or build the lookup from the list items (same JSON shape).`
   - Better: when the item shape equals the detail shape, offer `--from-list` to build the table from the list items.
2. **`check`:** a warning (an error under `--strict`) such as `lookup_partial` for the same condition. Possibly also `capture_review_left` when the generated `# REVIEW` replay or lookup handlers are untouched. Today `check.py` never looks at REVIEW markers, so a tape passes strict.
3. **Workflow, step 5:** one line: "If a list endpoint returns ids the lookup does not know, the mock is a tape: model the collection or look every id up."
4. **Case:** keep as is. It is the only discriminating assertion.

---

## 2. Did the fixes work?
Pass 1 is n=1 per cell and pass 2 is n=3, so pass-1 vs pass-2 differences are suggestive only.

### Discoverability (without-skill arm)
**Call number of the first `mockyard docs workflows/...`** (pass 1 → pass 2 runs):
- capture Haiku 10 → 4, 5, 3; capture Sonnet 5 → 6, 6, 6.
- spring Haiku 12 → 5, 6, 3; spring Sonnet 10 → 8, 7, 7.
- topology Haiku 12 → 5, 5, 5; topology Sonnet 6 → 6, 5, 6.
- With the skill it is always call 2–3.

**Did `--help` lead there?** Yes, in 18/18 without-skill runs: the call right after `mockyard --help` was `mockyard docs workflows/start-here`. Spring Sonnet without run 2 did it through `$M docs workflows/start-here`, with `$M` set to the venv binary. The remaining 3–7 calls are reading the application, not discovery.

**Errors:** `no topic`, `unrecognized arguments`, `is not a command`: 0 in 36 runs (pass 1 had at least 3). `docs topics` was used in 6 runs and `docs search` in 4, all without errors. No run read the packaged `_skill/SKILL.md`.

**Turns, without skill, pass 1 → pass 2:** spring Haiku 40 → 30.3, spring Sonnet 27 → 19.7, topology Haiku 24 → 17.7. Capture is unchanged (39 → 37.7, 22 → 23.3), where the capture work itself dominates.

### Topology check
- **12/12 runs** ran `mockyard topology check` and got exit 0. Every final message leads with it, for example "`mockyard topology check` passes (exit 0)" (Sonnet with run 2). None reports a failed check for a correct file.
- 3 Haiku runs also ran `doctor` (with 3: `doctor` with network; without 2 and 3: `--no-network`). It FAILed on podman, and they treated that correctly as machine state.

**Why Sonnet with the skill went from 8 to 12 turns** (runs 15, 9, 12): not extra verification (one `topology check` per run) and not reading the summary. It is the table of contents.
- Every run needed the full example at the top of `topology.md` (the `kubeconfigs:`/`expose:` YAML). That example sits in the H1 intro, which the TOC does not list.
- Run 2 (9 turns) went `docs topology` (TOC) → sections → `--full | grep`.
- Runs 1 and 3 tried `mockyard docs topology | grep ... 'kubeconfigs:'`, which grepped the TOC and printed nothing. Then `docs search` pointed them at `topology#topology-file-mockyardyaml`, and that anchor printed the whole page: "Output too large (46.8KB)" (run 1 #11, run 3 #9). The 2 KB preview happened to contain the example.
- Run 1 also used `Read` on 3 small files instead of one `cat`, adding 2 calls.
- So it is a regression, not waste by the model.

### Mock hosts
- **Leftover processes:** `run.json` `leftover_processes`, written by `harness/runner.py:167` (`kill_processes_in(ws.root)`), is `[]` in all 36 runs. Pass 1 had 2.
- **`mockyard mock stop`:** used in every run that started a host: 12/12 capture, 6/6 Haiku spring, 3/3 Sonnet spring without the skill.
- **Second ports:** none; only 8089 appears (pass 1: 3 of 4 capture runs moved port).
- **`kill`/`pkill`/`ps`:** 1 attempt in 36 runs. Capture Haiku with run 1 #18 ran `pkill -f 'bin/catalog.js list --category tools'` ("pkill: Cannot get process list"). It was aimed at a CLI hung by the replay loop (finding 4.2), not at the host.

### Large pages
- `#section` reads: 30/36 runs. `sed -n` slicing of docs output: 5 runs (pass 1: common). `head`/`tail` on TOC or section output: 31 runs, harmless.
- **Runs hurt by the TOC default:**
  - all 12 topology runs: 10 used `--full`, 2 used the H1 anchor that dumps 46.8 KB;
  - grep on the TOC returned nothing useful in topology Sonnet with runs 1 and 3, and in spring Sonnet with run 1 (`docs mocks | grep -i seed|state` matched only TOC lines);
  - 2 spring Haiku without runs used `docs mocks --full`; in run 3 that was persisted to the denied folder.
- The TOC header also cuts the intro mid-sentence: "A topology file declares one Mockyard environment".

### `mock scan` and `next_id`
- **scan:** used by 5/6 Sonnet spring runs and 0/6 Haiku. Output: "4 proposed client call(s)", all `high`, "constant(s) of the same file substituted". No MockWebServer false positive. Nit: its "cannot see: SDK or generated clients ... are not recognised" footer contradicts its own result.
- **`next_id`:** `next_id(start=100001)` in 12/12 spring mocks; 0 TypeErrors.

### Made worse, or new because of the fixes
- The TOC regression above (topology).
- `capture --write` with `proxy:` still set: the generated handlers now answer unrecorded values themselves, so further recording through the proxy is silently blocked ("catalog: 31 call(s) observed, 20 proxied; 0 new recording(s)", Haiku without run 3 #28). This was not caused by `--reload` from the start, but that workflow now hits it more often.

---

## 3. What the skill adds now

Turns are mean (min–max); cost is USD mean (min–max), n=3 per arm. Spring Haiku with skill is corrected to 36/29/32.

| cell | without: turns | with: turns | without: cost | with: cost | differs beyond noise? |
|---|---|---|---|---|---|
| capture Haiku | 37.7 (32–41) | 27.3 (24–30) | 0.047 (.036–.058) | 0.031 (.023–.036) | turns yes; cost overlaps |
| capture Sonnet | 23.3 (20–26) | 14.7 (14–15) | 0.329 (.302–.364) | 0.231 (.206–.249) | yes, both |
| spring Haiku | 30.3 (28–33) | **32.3** (29–36) | 0.051 (.050–.052) | 0.046 (.043–.051) | no |
| spring Sonnet | 19.7 (19–20) | 12.0 (11–13) | 0.465 (.438–.484) | 0.295 (.289–.299) | yes, both |
| topology Haiku | 17.7 (14–21) | 13.0 (10–15) | 0.020 (.015–.025) | 0.014 (.014–.015) | overlaps; suggestive |
| topology Sonnet | 12.0 (12–12) | 12.0 (9–15) | 0.195 (.174–.212) | 0.143 (.136–.148) | turns no; cost yes |

"Yes" means no overlap between the 3 and 3 runs. That is consistent but weak: the smallest two-sided exact rank p-value for n=3 vs 3 is 0.10.

**Pass rate:** with 17/18, without 16/18. Not distinguishable.

**Still "routing, not capability"?** Yes.
- The skill's gain is getting to the workflow page at call 2–3 and skipping exploration (spring Sonnet with skill reads both trees in 2 calls).
- Haiku on spring gains nothing. It reads as many `mocks#` sections with the skill (11 and 10 in with runs 1 and 2) and loses calls on `mock.yaml` mistakes:
  - with run 1 made 4 edits of `client_calls[].source` paths: "`source` must be relative to the app root";
  - with run 3 put `stubs:` into `mock.yaml`, wrote a `description:` with an unquoted colon, and added a test-only route that it removed after `unused_route`.

**Substance, with versus without**
- **Worse with the skill**
  - Capture self-tests: 0/6 with-skill capture mocks have a `test_mock.py`; 4/6 without (Haiku without 2 and 3, Sonnet without 2 and 3). With-skill runs stop at the done-check (`check --strict` + `calls --unmatched`) and `check` only reports `no_self_tests` as info.
  - Live check on spring: 0/3 Sonnet with-skill runs ran `mock run` at all. They left it to the user ("Next: from `shipping-app/`, start `mockyard mock run --reload &` and run the app's tests", Sonnet with run 2). All 3 Sonnet without-skill runs served the mock, curled the four calls and ran `calls --unmatched`. The skill's done-check escape ("If the application cannot run here, say so: `check --strict` ... is the check") permits this.
- **Neither better nor worse:** list-data model in the capture mock in 4/6 runs in each arm. One failure with the skill, two without.
- **Better with the skill:** nothing I could find beyond speed and cost. Both arms used `{code, message}` error bodies, stamped provenance, and seeded DISPATCHED shipments rather than inventing endpoints.

---

## 4. New findings, ranked

1. **Product: capture produces a tape that passes `check --strict`.** Runs: Sonnet with 3, Sonnet without 3 (failed); Haiku without 3. Fix: §1b items 1–2 (`capture` coverage line for `{param}` families against list items, and `check` `lookup_partial` / `capture_review_left`); then the step-5 line in the workflow.
2. **Product bug: the generated `_replay` returns the first recorded page for an unrecorded query** (`capture.py:60-61`, `table.get(key) or next(iter(table.values()))`).
   - With cursor pagination this loops forever: capture Haiku with run 1 `list --category tools` → "Command did not complete within its 120s timeout", then the `pkill` attempt.
   - Shipped as-is in Sonnet with 3 and Sonnet without 3; rewritten to 501 by hand in Haiku with 2 and Haiku without 3.
   - Not caught by the grader (all hidden list requests are recorded keys).
   - Fix: an unrecorded key → 501 naming the query and the recorded keys.
3. **Docs/product: TOC regression on `topology.md`.** Runs: all 12 topology runs, Sonnet with 1 and 3 worst. Fix:
   - move the intro YAML under `## Example` so the TOC lists it;
   - make `#<h1-anchor>` print only the intro;
   - TOC footer: "to grep the page: `mockyard docs topology --full | grep ...`";
   - make `docs search` hits on line 16 point to the new section.
4. **Harness bug: turns and tokens come from the last `result` event** (`harness/transcript.py:94-101`). Spring Haiku with run 3 has results with `num_turns` [31, 1], the second from a late task-notification of a backgrounded `mock run`. The run is recorded as 1 turn / 87,931 tokens, so `summary.md` and `benchmark.json` show 22.0 instead of 32.3. Cost is cumulative and correct. Fix: sum `num_turns` across result events, take usage from the cumulative `modelUsage`, and flag runs with more than one result.
5. **Product: starting a host from an agent is awkward.**
   - Foreground `mock run` blocks until Claude Code's 120 s timeout: capture Sonnet with 2 (wall 179 s against 49–67 s for its cell), spring Haiku without 2, spring Haiku with 3. The last one caused item 4.
   - `nohup` fails ("can't detach from console", Haiku without capture 3) and every `&` prints "nice(5) failed".
   - Fix: `mockyard mock run --detach` that returns once ready, prints the URL, and pairs with `mock stop`. Then the workflow and `next:` lines use it.
6. **Product: `mock.yaml` `description:` with an unquoted `: ` breaks YAML** in 9/24 mock runs (6 capture, 3 spring); about 1 call each. Fix: scaffold `description: "TODO ..."` quoted; the loader error adds "quote the value".
7. **Skill: the done-check row for "Mock written" lets agents skip live verification and self-tests** (§3). Fix:
   - add "self-tests for the flows you changed";
   - when the app cannot run, serve the mock (`--detach`), replay the app's calls with curl, then `calls --unmatched`;
   - product alternative: `check --strict` warns `no_self_tests` for a mock with hand-written handlers.
8. **Product: generated handlers shadow the proxy while `proxy:` is still set.** Seen in Haiku without capture 3 (#28–#31: deleted `mock.py`, re-added `proxy:`, spliced edits back). Fix: in proxy mode, the "not recorded" branch of generated lookup/replay handlers forwards to the proxy; or `capture` prints that it no longer does.
9. **Product (small): `client_calls[].source` path relative to the app root.** Seen in spring Haiku with 1 (4 edits) and others. Fix: when the path is not found, the warning suggests the unique file with that suffix (`src/main/kotlin/.../ShipmentsApi.kt`).
10. **Harness: denied tool-results folder recurred.** Output was persisted to `~/.claude/projects/.../tool-results/` in 6 runs: topology Sonnet with 1 and 3, without 2 and 3; spring Haiku without 3; plus my count included one more. One `Read` was denied: topology Sonnet without 2, "File is in a directory that is denied by your permission settings". Others went on with the 2 KB preview. Fix (pass 1 item 7): per-run config directory; item 3 also removes most triggers.
11. **Sandbox distortions** (both arms alike; not product):
    - the shell is zsh: `C="node bin/catalog.js"; $C` fails in 4 Sonnet capture runs (all 3 with skill, without 1);
    - no `timeout` on macOS (Haiku with capture 1);
    - Node "failed to copy trust settings" noise; npm registry 403;
    - `.claude/.cc-writes` folders appear inside the workspace (seen in 12 transcripts; Haiku without capture 3 spent a call inspecting it);
    - `git` cannot read `~/.gitconfig`.
12. **Model scope creep (minor):** spring Sonnet without 2 appended a "Fulfillment mock" section to `shipping-app/README.md` unasked.

---

## 5. Case strength and next cases

**Assertions that never fail** (48 runs over passes 1 and 2):
- all 13 of `from-source-spring`;
- all 11 of `hub-two-targets` (the `topology-check` assertion is pass 2 only);
- capture: `mock-exists`, `check-strict`, `proxy-removed`, `captured`, health, categories, first and second page, garden category, product-in-readme, `no-token-leak`.

Only `hidden-product-not-shown-by-the-flows` (2/12) and `hidden-unknown-product` (1/12) discriminate.

**Variance:** capture is the only cell with outcome variance (Sonnet 2/3 in both arms, Haiku without 2/3). Turn spread is widest in capture Haiku without (32–41), topology Haiku without (14–21) and topology Sonnet with (9–15). Wall time in capture is driven by the 120 s blocking-command timeouts.

**Cheap strengthening of the existing capture case (hidden requests)**
- `GET /v2/products?limit=10`: an unrecorded query. It must not answer page 1 with a cursor that cycles; accept 200 with the right items or 501.
- `GET /v2/products/KIT-1002`: a second unshown product, to reduce luck.
- `GET /v2/products?limit=4&category=tools`.

**Proposed new cases**
1. **`mock/capture-paged-detail`**
   - The list endpoint is paged and the CLI shows only page one by default (`list --page`).
   - Detail responses carry fields the list lacks (stock history), so the list cannot stand in for detail.
   - Hidden: a detail for an item only on page 3, an unrecorded page size, and the unknown-id 404.
   - Separates "looked everything up or said what is missing" from tape-and-go, and tests fixes 1–2 directly.
2. **`mock/from-source-error-paths`** (Spring or FastAPI)
   - Error paths the client handles but the happy flow never produces: 409 on a duplicate `Idempotency-Key`, 422 with field errors, 429 with `Retry-After` that the client retries, 401 without a bearer token. Sonnet with run 3's mock does not check auth at all.
   - The hidden sequence exercises each. Separates reading the source and the client's handling from copying the happy path.
3. **`topology/edit-existing`**
   - An existing single-cluster `mockyard.yaml` with images, egress and Jenkins labels. Ask to split it into hub plus target with a renamed context.
   - Graded on: the requested keys changed, every unrelated key preserved, and `topology check` passes.
   - Today's case is a fresh file read off the example; an edit tests reading the existing file and the edit-topology workflow.
4. **`troubleshoot/frozen-image-pull`**
   - Frozen `status --json`, events and pod logs showing `ImagePullBackOff` for an image missing from `images:`, plus a red herring (a rootless-Podman warning).
   - Graded by the edited topology (the image added and pinned), no `up`/`down` in the transcript, and a rubric on the diagnosis.
   - First case for workflow 4.
5. **`mock/caller-only`**
   - A Python or JS client with a generated SDK, no service source and no live instance, only the client's tests and an OpenAPI file with placeholder examples.
   - Hidden requests check that the `spec_fallback` placeholders were replaced with values from the client's tests.

---

## 6. Ledger row for `docs/skill-plan.md`

| Date | Change | Evidence | Effect |
|---|---|---|---|
| 2026-11-14 | Re-ran the smoke cases after the pass-1 fixes, 3 runs per cell (36 runs, 5.61 USD) | `evals/results/2026-11-14-after-fixes/iteration-1/`; this analysis | 33/36 pass. Fixes confirmed: 0 docs-command errors; `--help` → start-here in 18/18; `topology check` exit 0 in 12/12; 0 leftover hosts; `next_id(start=)` 12/12; `scan` 4/4 calls. Regression: the TOC hides `topology.md`'s example (12/12 topology runs needed `--full` or a 46.8 KB anchor dump). New product gap: capture's `--generalise` and replay fallbacks make a tape that passes `check --strict` (3 capture failures; an infinite pagination loop in one run). Harness bug: turns taken from the last `result` (spring Haiku with skill: 22.0 is really 32.3). Skill: still routing; fewer turns in 3 of 6 cells, none on spring Haiku. With the skill, 0/6 capture self-tests (4/6 without) and 0/3 live checks on spring Sonnet (3/3 without). |

**What I could not determine:** why spring Sonnet without run 2's host (stopped by `$M mock stop` at the end of #18) and the other hosts left no process at all. Both earlier 0-leftover cases are consistent with `mock stop` being run, but I did not verify process lifetimes.
