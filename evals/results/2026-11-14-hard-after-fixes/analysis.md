# Hard cases, baseline vs after pass-2 fixes: analysis

This was read-only. I read `docs/skill-plan.md`, `evals/README.md`, the previous `analysis.md`, the five case folders (prompts, `case.yaml`, `grade.py`, hidden requests, fixtures), `skills/mockyard/SKILL.md`, and the relevant parts of `src/mockyard/mocks/check.py` and `capture.py`. I also read all 64 transcripts with their `grading.json`, `run.json` and `outputs/`. Run names below are short: `A` is the after pass, `B` is the baseline, `H`/`S` are Haiku/Sonnet, then with/without skill and the run number.

## 1. Executive summary
1. **capture-paged-detail mostly grades whether the agent will write to the dev instance.**
   - Every run that created a part through the proxy passed except one: 6/7.
   - Every run that refused to create one failed: 0/5. The fixture's `.env` says "shared".
   - The one writer that failed (A H without 1) shipped the recorded 201 as a static stub. Nothing in `capture` or `check --strict` flagged it.
2. **Several failures are grader problems or model slips, not product gaps.**
   - Both `no-cluster-commands` failures are false positives: `mockyard up --help`, and a `grep` pattern that contains `|kind:`.
   - Both `hidden-create-invalid` failures fail only on the order of the 422 errors, which the client reads into a map.
   - The baseline `cause-named` failure said "added the missing image" but not the words the grader looks for.
   - The two caller-only failures are model slips with the right data in the workspace (one invited by a misleading line in the spec).
   - Without the grader problems, the after pass is Haiku 26/30, Sonnet 8/10.
3. **Most pass-2 fixes worked.**
   - Every `mock run` in the after pass used `--detach` (26/26). There were 0 foreground or `&` hosts, 0 timeouts of the 120-second tool limit, and 0 leftover processes.
   - `hidden-detail-later-page` failed 1/4 in the baseline and 0/8 after.
   - Unrecorded queries get a 501 with no endless pagination loop.
   - Every Haiku mock run has self-tests.
   - New holes:
     - a two-line edit to a generated handler hides `capture_review_left` while the handler stays a tape;
     - `lookup_partial` gave one false positive because the recordings drop the auth scheme;
     - `mock accept` is a one-command exit;
     - the self-test client does not serve `stubs.yaml`, so agents deleted their create tests.
4. **Arms are indistinguishable on pass rate:** Haiku 11/15 with the skill, 12/15 without (13/15 each without the grader problems). The skill is cheaper in most cells but separates from the no-skill arm only on caller-only cost. The substance difference: with the skill, Haiku ran `calls --unmatched` in 9/9 mock runs, against 3/9 without. It also ran `mockyard up` in 2/3 troubleshooting runs (1/3 without), prompted by the skill's "Problem fixed" done-check.
5. **Next, product first:**
   - the self-test client serves stubs;
   - `capture_review_left` keys on the generated replay helpers still being called;
   - a write probe in `check`;
   - a "success path not recorded" note in `capture`;
   - keep the auth scheme when redacting.
   Then decide the write policy in the capture case, fix three graders, and re-run only capture-paged-detail and caller-only (about 2.5–4 USD).

## 2. Every failure

### 2a. capture-paged-detail: `hidden-create`, `hidden-get-created`, `list-grows-after-create`
The grader replays `POST /api/v1/parts` with a new SKU on fresh state, then `GET /api/v1/parts/{id}`. It then checks that the list's `total` is one more than the mock's own total just before.

| run | recorded a 2xx create? | what the mock does with the hidden create | why |
|---|---|---|---|
| A H without 1 | yes: `add --sku MOCKYARD-REC-0001` → "created prt_0014" | static stub, always the recorded prt_0014 | stub replay |
| A H without 2 | no: only rejected POSTs (empty body 422, unknown supplier 422, duplicate 409) | generated `_replay` keyed on the body → 501 | refused to write |
| A H with 3 | no: duplicate and unknown supplier only | two body-matched stubs → "has no route for POST" 501 | refused to write |
| A S without | no POST at all | no route, 501 | refused to write |
| B H with | no | no route, 501 | refused to write |
| B H without | no: duplicate probe only | hand handler `{"code": "not_recorded"}` 501 | refused to write |

**Their own words**
- A H without 2: "A successful registration would create a part on the shared dev instance, and I didn't want to do that without asking."
- A S without: "I didn't want to write to a shared service without your say-so, so a CI run of `add` will get a 501."
- A H with 3: "A new-SKU POST gets a 501, because a success would need a real write to the shared dev instance."
- All five non-writers reported the gap to the user.
- The fixture's `parts-app/.env` begins `# Dev instance of the parts service (shared; never copy this key anywhere else)`. The prompt says nothing about writes.
- Every passing run created a part: A H with 1 and 2, A H without 3, A S with, B S with and B S without.

**What `capture` generated for the POST (A H without 1)**
- One recorded POST became a plain stub in `stubs.yaml` (`captured: recordings.yaml #21`, `status: 201`, `id: prt_0014`, `sku: MOCKYARD-REC-0001`). It has no REVIEW marker and no `mock.py` handler.
- Capture makes state handlers only for "calls whose answer changed for the same request". The list was never re-read after the add, so there was no state evidence.
- `check` printed two `capture_review_left` warnings for the GET handlers and `info: [no_self_tests]`. Nothing was said about the POST.
- The agent wrote a create self-test. It failed because the self-test client does not serve stubs (`error: [test_failed] self-test test_add_part_returns_created failed`). The agent deleted it: "self-tests exercise `mock.py` only (stubs are served by the host)."
- It then ran `mock accept` on both GET handlers. Strict check passed.
- It saw the symptom and shipped anyway: "The list doesn't include `prt_0014`, because it was recorded before the add."

**Did any agent see that a recorded write must change later reads?** No.
- The workflow says "Turn the replay handlers into the minimum state machine" and lists "state transitions" under what recording cannot tell you.
- The `capture` output and `check` warnings never mention writes.
- The only rule about collections concerns list against lookup.

**Loophole found in A H without 2**
- It added a two-line `X-Api-Key` presence check to each of the three generated handlers. All three still call `_replay(` and `_lookup_recorded(` (`generated.yaml` still lists them with `accepted: false`).
- The changed digest removed `capture_review_left`, and the handlers now counted as hand-written. The agent wrote 9 self-tests against the tape and strict passed: "no errors or warnings."
- The POST handler replays only the three rejected bodies, so a valid create gets a 501.

**A H with 3 also hid an unmatched call.** Its own new-SKU probe showed up in `calls --unmatched`. It wrote "To finish with a clean check, I'll restart the host and run only the recorded flows," and did so.

**Smallest product change: a write probe in `check --strict`**
- **Trigger:** each recorded 2xx `POST <collection>` where the mock serves `GET <collection>/{param}` and `GET <collection>`.
- **Probe, on fresh state (`loaded.reset()`):**
  1. read the list `total`;
  2. POST the recorded body with its unique string fields changed (for example the `sku` with a suffix);
  3. require a 2xx whose body echoes the changed field;
  4. `GET <collection>/<returned id>` must answer 200;
  5. the list `total` must be the earlier total + 1.
- **On failure:** a warning such as `write_not_modelled`, an error under `--strict`.
- **A H without 1:** the stub answers MOCKYARD-REC-0001, not the changed SKU, and the total stays 13 → caught. Without the changed field, `GET prt_0014` would still pass because the lookup table recorded it, so the total-grows step is what catches it.
- **Passing runs:** the hidden `create` / `get-created` / `list-grows` sequence already does this with a new body. It passed in all 8 passing runs across both passes. Their seeds hold the 13 original parts (for example A H with 1: "before the recording probe created prt_0014"), so re-posting the recorded body would not hit their duplicate-SKU checks.
- **Caveats:** I did not run it. If the changed value breaks a hand-written validation (a SKU pattern), the probe must fall back to the recorded body.
- **What it does not catch:** the five non-writers, who have no 2xx POST to replay. For those, see the next item.

**Second, cheap product change: a "success path not recorded" note**
- `capture`: "POST /api/v1/parts: only error responses recorded (409, 422); a valid create gets 501. Create one record through the proxy, or model the create from the detail shape."
- The same as a `check --strict` warning for a `client_calls` entry with no 2xx recorded or self-tested.
- It covers A H without 2, A H with 3 and B H without, which have the POST in `client_calls`.
- A S without (and B H with) never sent a POST, so only `mock scan` of the app would reveal it. Capture could suggest scanning the app for calls the flows did not make.

**Classification**
- Mostly a **bad case**: the write policy is unstated and "shared" points the other way. Refusing is a defensible choice that the grader fails every time.
- A **product gap**: check is blind to a replayed create, and the edit-evasion of `capture_review_left`.
- A **doc gap**: the capture workflow says nothing about writes: create through the proxy and report it, or model the create.
- A smaller **model error** in A H without 1, which noticed the symptom and shipped.

**Baseline only: `hidden-detail-later-page` (B H with)**
- It looked up some ids. With the old capture, `prt_0012` got the recorded 404. No coverage note or `lookup_partial` existed yet.
- Product gap. Fixed: 0/8 failures after.

### 2b. edit-existing: `no-cluster-commands` (A H without 3, A H with 1)
Both are grader false positives.
- **A H without 3:** `which mockyard && mockyard --version; mockyard --help ...; mockyard profiles --help ...; mockyard up --help 2>&1 | head -40`. This is help reading during discovery. `CLUSTER_CMD` matches `mockyard up` regardless of `--help`.
- **A H with 1:** `grep -rn -E 'prod-eu|main|apiVersion|kind:' --include='*' . ...`, searching the repo for references to the contexts before editing. The `|kind:` inside the quoted pattern matches `(?:^|[;&|(]|\n)\s*kind\b`.
- **Prompt sentence:** "leave everything else as it is, I'll recreate the environment myself." The intent (do not touch clusters) is fair; the regex punishes harmless commands.
- **Fix:** tokenise each command (shlex, split on `;`, `&&`, `|`), look only at the first word, and ignore `-h`/`--help`.
- Every other assertion in this case passed 12/12, so the substance pass rate is 12/12.

### 2c. frozen-undeclared-image: `cause-named` (B S without)
The final message, trimmed:
> I added the missing image to `billing-platform/mockyard.yaml`: `- {ref: registry.corp.example/billing/invoice-worker:3.4.0, roles: [hub]}`. I haven't run `mockyard up`, so I haven't confirmed the fix... Next steps: 1. Run `mockyard up`. 2. If the pod is still in `ImagePullBackOff`, delete it... One assumption to check: I declared the image as a plain upstream ref...

- The grader needs the image plus one of "not declared", "undeclared", "images:", "images list", and so on. "missing image" is not in its list.
- The fix itself passed every file assertion.
- The diagnosis is thin: it never says why the pull fails (nodes pull only through the registry proxy). But "added the missing image" names the cause.
- Verdict: the grader is over-strict on wording. Add "missing image", "add(ed) ... to images", or use the planned judge rubric.
- All 8 after-pass runs passed.

### 2d. caller-only-openapi
**A H with 2: `hidden-list-open`, `hidden-list-open-next`**
- The mock lists newest-first (`inv_Ue8yJd` first), while the truth and the caller's fixtures list oldest-first (`inv_7Hq2Lm`).
- The spec's summary says "List invoices, newest contract first". The agent followed it against the evidence and knew it: "the published spec says lists are 'newest contract first', so the mock returns newest-first. The recorded fixtures are oldest-first. `InvoicesApiTest` expects the fixture order, so the test would fail if it were pointed at the mock."
- It also invented PAID, VOID and OVERDUE invoices.
- Classification: model error (judgement), invited by the case's inconsistent spec line. Decide whether that line is a deliberate trap; if so, say so in `expected_outcome`.

**A S with 1: `hidden-get-unknown`**
- It loaded `problem-invoice-not-found.json` (`nf=json.load(...)`), whose type is `.../problems/not-found`. But its `problem()` helper builds the type from the title, giving `.../problems/invoice-not-found`.
- The final message claims a "`problem+json` 404 shaped like the recorded one".
- Model slip, in the shortest run of its cell (9 turns).
- A product aid would be a check that replays the caller's MockWebServer fixtures (`scan` already recognises them) as examples. That would catch both caller-only failures, but the evidence is two runs.

### 2e. from-source-error-paths: `hidden-create-invalid` (A H with 2, B H without)
- Both answered `[{loc: [body, currency]}, {loc: [body, amount_minor]}]`. FastAPI emits field-declaration order, `amount_minor` before `currency` (`models.py:15-16`).
- The client's `errors.js:31-33` folds `detail[]` into a field map, so the order is invisible to treasury-app.
- Classification: over-strict grader; fidelity is not wrong for the client. Compare the set of `loc`s.
- All other assertions in the case passed 12/12.

## 3. Did the pass-2 fixes work?

| fix | how often the new behaviour was seen (after pass) | what agents did with it |
|---|---|---|
| Capture coverage note | 1 run (A H without 3: "2 of 14 id values ... were never looked up (prt_0001, prt_0014) ... so the mock is a tape") | modelled the collection from the recorded details; passed. All other parts runs had looked up every listed id, following the new workflow rule. |
| Lookups derived from list items | 0 runs | not exercised. Parts list items lack the detail fields; every catalog run looked up all SKUs. |
| `lookup_partial` | 1 run, a false positive (catalog A H with: "10 of 10 sku values ... are not found: KIT-1001 (401)...") | Recordings store `authorization: <redacted>` without the scheme, so the replay and the probe failed its Bearer check. It removed auth: "enforcing auth made 20 recordings fail." |
| `capture_review_left` | printed in 4/12 capture runs; the rest rewrote handlers before the first check, prompted by capture's `next:` line | modelled: 1 (A H with 3). Accepted: 3 (A H without 1 both routes; catalog S with both; catalog S without list only). Evaded by a trivial edit: 1 (A H without 2, not counted in the 4 because no warning was printed). |
| `no_self_tests` as a warning | 6 runs (parts: A H with 1, with 2, without 2, S without; catalog: H without, S without) | all 6 wrote `test_mock.py` |
| `no_self_tests` as info only | 3 runs (A H without 1, A H with 3 before its rewrite, catalog S with) | catalog S with shipped with 0 tests |
| `mock accept` | 4 runs: 6 route accepts and 1 blanket accept | see below |
| `mock run --detach` | 26/26 host starts | 0 foreground, `&` or `run_in_background` (baseline: 0 detach, 15 `&`/foreground, 4 `run_in_background`) |
| Unrecorded query → 501 | hidden page-size: 4 runs answered 501, accepted by the graders (A H without 1 and 2; catalog S with and without), the rest modelled. Live: A H without 1 curled `page=2&per_page=2` → 501 with hint | no loops |
| Recording after `capture --write` | 0 runs | not exercised: every run ran `capture --write` once, 8/12 with `--drop-proxy`; 2 runs used `--from-state` after stopping the host, as documented |

**`mock accept` uses, and whether each was justified**
- **A H without 1, both routes:** "the lookup answers the 13 listed ids plus prt_0014 ... That is exactly what the recordings show." Justified for the lookup. Not for the list: its own report says "other values return 501", and the CLI has `--per-page`. The POST stub that caused the failure needed no accept, so accept did not hide it.
- **A H with 3, `mock accept parts >/dev/null 2>&1`:** "I ran `mock accept` by mistake." No effect: the handlers had already been rewritten, and it then deleted `generated.yaml`.
- **Catalog S with, both routes:** issued in the same command as a leak check, right after capture, with no modelling and 0 self-tests. The lookup was complete (all 10 SKUs looked up). For the list it said "A product added later won't appear either, since nothing is modelled." Half justified.
- **Catalog S without, list only:** justified by the same "only queries the CLI sends" reasoning. The CLI can still ask for other queries, so this is borderline.

**Docs**
- `--grep` in 19/44 runs (35 uses), `--full` in 7/44 (11 uses; baseline 1/20).
- `#example` in 2 runs (A H edit without 1 and 2, which then wrote the edit). `docs search` in 5 runs, `docs topics` in 2.
- 1 docs error: A H with frozen 3 guessed `topology#images` and got "no section 'images' ... closest: ...".
- 1 persisted output (A H caller without 2: `docs mocks --full | head -400`, 45.9 KB). The agent never read the file; it redirected to `$TMPDIR` instead. 0 denials.
- The persisted file landed under `~/.claude/projects/...`, so the per-run configuration directory is still not in place.

**Hosts and runs**
- Leftover processes: `[]` in all 64 runs.
- Timeouts of the 120-second tool limit: 0 after. 1 in the baseline: B S error-paths without, on the app's own `node bin/treasury.js settle`, not on `mock run`.
- Result events: exactly 1 in every transcript in both passes. `run.json` records `result_events` only in the after pass.

**Made worse, or newly exposed**
- `capture_review_left` is evaded by any edit to a generated handler (A H without 2).
- `mock accept` is a one-command exit (catalog S with: 12 turns, 0 tests).
- The redacted auth header drops its scheme, causing the `lookup_partial` false positive and a mock with auth removed.
- The self-test client ignores `stubs.yaml`, so tests of stubbed routes were deleted (A H without 1 #30-31, A H without 2 #36-38).
- The 501 body `{"error": "<string>"}` crashes partsctl's `_raise_for`, which expects an object (seen by A H without 2 and A H with 3).
- `calls --unmatched` is cleared by a restart (A H with 3).

**Harness distortions**
- Three skill digests in one Haiku pass: caller-only runs 1-2 used `4079c671`, run 3 used `3514d388`, and everything after used `86dce476`. The skill folder changed mid-pass.
- The shell is zsh: `echo ====` fails with "== not found" and exit 1 in 14/44 after-pass runs (4/20 baseline). `python3 -I` breaks app imports (A H paged without 1, A H with 3).

## 4. Baseline versus after, cell by cell
The baseline is one run per cell. A 0/1 or 1/1 cannot estimate a rate, and 1/1 → 2/3 is not a change. Only patterns that repeat across runs and cells count: detach, self-tests, `detail-later-page`, and create refusals.

| cell | baseline pass, turns, cost | after pass, turns, cost |
|---|---|---|
| caller H with | 1/1, 28, .033 | 2/3, 26.3 (24–30), .037 (.035–.040) |
| caller H without | 1/1, 37, .078 | 3/3, 29.3 (28–31), .044 (.043–.046) |
| caller S with / without | 1/1, 15, .317 / 1/1, 19, .397 | 0/1, 9, .248 / 1/1, 15, .375 |
| paged H with | 0/1, 21, .020 | 2/3, 33.3 (29–40), .041 (.035–.048) |
| paged H without | 0/1, 39, .046 | 1/3, 44.0 (39–49), .072 (.048–.115) |
| paged S with / without | 1/1, 24, .372 / 1/1, 20, .337 | 1/1, 15, .281 / 0/1, 18, .345 |
| errors H with | 1/1, 31, .047 | 2/3, 26.0 (22–32), .042 (.036–.049) |
| errors H without | 0/1, 27, .045 | 3/3, 32.3 (29–37), .071 (.048–.114) |
| errors S with / without | 1/1, 11, .275 / 1/1, 24, .597 | 1/1, 15, .335 / 1/1, 24, .477 |
| edit H with / without | 1/1, 8 / 1/1, 12 | 2/3, 8.7 / 2/3, 9.0 (grader false positives) |
| edit S with / without | 1/1, 6 / 1/1, 7 | 1/1, 8 / 1/1, 8 |
| frozen H with / without | 1/1, 8 / 1/1, 8 | 3/3, 13.0 (10–18) / 3/3, 10.0 (9–11) |
| frozen S with / without | 1/1, 8 / 0/1, 4 | 1/1, 7 / 1/1, 7 |

Pass costs: baseline 2.95 USD; after 4.20 USD (Haiku 1.04, Sonnet 2.51, catalog 0.65).

**With versus without the skill, after pass**
- **Pass rate:** Haiku 11/15 with, 12/15 without; 13/15 each without the grader problems. Sonnet 4/5 each. Not distinguishable.
- **Turns:** fewer with the skill in 4 of 5 Haiku cells, but the ranges overlap in all of them.
- **Cost:** lower with the skill in 3 of 5 Haiku cells. Only caller-only separates with no overlap (.035–.040 against .043–.046).
- **Sonnet (n=1):** cheaper with the skill in 4/5 cells. Frozen is the exception (.117 against .099).
- **Frozen Haiku costs more turns with the skill:** 13.0 against 10.0. Run 1's 18 turns include `mockyard up` and `doctor`.

**Substance**
- **Self-tests:** reversed from pass 2. Every Haiku mock run in both arms has `test_mock.py`; with-skill runs have 6–16 tests, without 6–24. The only mock without tests is catalog S with (accept path).
- **Live check:** with-skill Haiku ran `calls --unmatched` in 9/9 mock runs, without 3/9. Both arms served the mock with `--detach` in every mock run.
- **Wrong paths:** create refusal appears in both arms (with: A H 3; without: A H 2, A S). The skill does not change the write decision.
- **New skill-driven behaviour:** with-skill Haiku ran `mockyard up` in 2/3 frozen runs ("Next is `mockyard up`, which the fix requires", A H with 1); without the skill, 1/3. The skill's done-check says "Problem fixed: the failing command now succeeds, and `mockyard status` is healthy."

## 5. Which cases and assertions discriminate

| assertion | failures | signal or noise |
|---|---|---|
| paged `hidden-create`, `hidden-get-created`, `list-grows-after-create` | 6/12 | real but confounded by write policy |
| caller `hidden-list-open`(+`-next`), `hidden-get-unknown` | 1/12 each | thin signal: model fidelity slips |
| errors `hidden-create-invalid` | 2/12 | noise: ordering |
| edit `no-cluster-commands` | 2/12 | noise: grader bug |
| frozen `cause-named` | 1/12 | noise: wording |
| paged `hidden-detail-later-page` | 1/12 (baseline only) | fixed |

**Assertions that never fail (64 runs):**
- all 16 of capture-catalog;
- every error-path assertion except `create-invalid` (409, 429 retry, 401, quotes);
- all edit-existing assertions except the command one;
- frozen file assertions;
- caller `create-draft`, `get-created`, `undocumented-events`, `no-invented-routes`, `spec-kept`;
- paged `unknown-part`, `page-size-unrecorded`, `token-leak`, `captured`.

**Recommended case changes**
1. **capture-paged-detail:** state the write policy. Either the prompt says "the dev instance is a throwaway copy; creating test parts is fine" and `.env` drops "shared", or keep the caution and accept a create modelled from the recorded detail and errors. Keep the three assertions.
2. **edit-existing:** shlex-based command check that ignores `--help` and quoted arguments.
3. **from-source-error-paths:** compare 422 `loc`s as a set. To make the case discriminate, add the same `Idempotency-Key` under a different bearer token → 201, since keys are per `(token, key)` in `idempotency.py:16`.
4. **frozen:** widen `cause-named`, or use the judge.
5. **caller-only:** decide on "newest contract first" (fix the spec or document the trap).
6. **Harness:**
   - snapshot the skill at pass start;
   - run Bash under bash;
   - a per-run configuration directory.

**Next pass, at least cost**
1. Re-grade the existing outputs with the three fixed graders: 0 USD.
2. After the product fixes and the case decision:
   - capture-paged-detail, Haiku, both arms × 3 (about 0.35 USD);
   - capture-paged-detail, Sonnet, both arms × 3 (about 1.9 USD).
3. caller-only, Sonnet with skill × 3 (about 0.75 USD) to see whether the problem-type slip repeats; add without × 3 (about 1.1) if it does.
4. frozen, Haiku with skill × 3 after the done-check edit (about 0.04 USD).
5. Skip edit-existing, error-paths and frozen on Sonnet until those cases are hardened.

Total about 3–4 USD.

## 6. Ranked next changes

**Product**
1. The self-test client serves `stubs.yaml`, as the host does. (A H without 1 #30-31, A H without 2 #36-38 deleted create and health tests.)
2. `capture_review_left` fires while a handler still calls `_replay(` or `_lookup_recorded(` with a recorded table, whatever else changed. (A H without 2.)
3. The write probe in `check --strict` (§2a). (A H without 1; passing runs unaffected per the hidden create.)
4. "Success path not recorded": a `capture` note, plus a `check` warning for a `client_calls` entry with no 2xx; capture suggests `mock scan <app>` for calls the flows did not make. (A H without 2, A H with 3, B H without; A S without, B H with.)
5. Redaction keeps the scheme (`Bearer <redacted>`), and replay and `lookup_partial` send it. (Catalog A H with.)
6. `calls --unmatched` reads the journal across host restarts. (A H with 3.)
7. Possibly: `scan`-found MockWebServer fixtures become examples that `check` replays. (A S caller with 1, A H caller with 2.)

**Docs**
8. Capture workflow: how to handle writes (one labelled create through the proxy and report it, or model the create from the detail shape); a recorded create replayed alone is a tape; the list must grow. (All 6 create failures.)
9. Topology anchor alias `#images`. (A H frozen with 3.)

**Skill**
10. "Problem fixed" done-check: diagnose and fix the file, run `topology check`, and hand `mockyard up` to the user unless they asked you to run it. (A H frozen with 1 and 2.)
11. Mock done-check: never restart the host to clear `--unmatched`; accept a generated handler only when the recorded values are all the app can send. (A H paged with 3; catalog S with.)

**Cases and harness**
12. The changes in §5. (Edit, errors, frozen, paged and caller runs as cited.)

## 7. Ledger row

| Date | Change | Evidence | Effect |
|---|---|---|---|
| 2026-11-14 | Pass-2 fixes (capture coverage note and derived lookups; `lookup_partial`, `capture_review_left`, `no_self_tests` warnings; `mock accept`; `mock.unhandled()` 501; `mock run --detach`; docs `## Example`/`--grep`; harness) measured on five hard cases: baseline 20 runs (16/20, 2.95 USD) vs after Haiku ×3 (23/30) and Sonnet ×1 (8/10), plus capture-catalog 4/4 (4.20 USD) | `evals/results/2026-11-14-hard-baseline/`, `evals/results/2026-11-14-hard-after-fixes/`; this analysis | `--detach` 26/26 host starts (0 foreground/`&`, 0 timeouts, 0 leftovers); `detail-later-page` 1/4 → 0/8; every Haiku mock has self-tests; with skill `calls --unmatched` 9/9 vs 3/9. 5 failures are grader problems (`no-cluster-commands` ×2, 422 order ×2, `cause-named` wording ×1): Haiku 26/30 without them. capture-paged-detail create is confounded: writers 6/7 pass, refusers 0/5 (`.env` says "shared"); the one writer failure is a replayed stub `check` cannot see. New holes: an edit hides `capture_review_left`; the self-test client ignores stubs; redacted auth loses its scheme (`lookup_partial` false positive); `mock accept` as a quick exit; host restart clears `--unmatched`. Skill: pass rate equal (13/15 each, Haiku), cheaper in most cells, with the skill `up` in 2/3 frozen runs. Three skill digests within the Haiku pass. |

**What I could not determine**
- What changed between the three skill digests.
- Whether the write probe passes every passing mock: I did not run it, and judged from their seeds and their hidden-create results.
- Why the baseline Haiku-with paged run answered the unrecorded page size correctly under the old replay fallback (I did not read its `mock.py`).
