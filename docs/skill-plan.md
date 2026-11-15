<!-- mockyard-docs: internal -->
# Agent skill and evals: plan

> **Planning document and working ledger, kept for context.** It records how the agent skill
> and its evals were planned and what each eval pass showed. It is not user documentation:
> `docs/skill.md` and `evals/README.md` describe what exists.

Status: plan agreed 2026-11-14; phase 1 in progress. This file is the plan and the ledger of
what the evals taught us. The product docs stay the single source of how Mockyard works.

## Goal

A coding agent on a small model (Claude Haiku 5.5, Sonnet 5.5) can drive Mockyard for a
developer:

1. prepare or edit a topology from a description;
2. make a mock of a service, from a proxy capture, an API description, or source (the caller's
   or the service's), or implement stubs;
3. set up a proxy capture where that is practical;
4. troubleshoot an environment that does not come up or does not behave.

Bar (to be revised with data): on a held-out set, Sonnet 5.5 passes 90 % and Haiku 5.5 80 % of
cases with the skill; the lift over the same model without the skill is reported per case.

## Principles

- **Fix the product before the prompt.** When a model fails, prefer a command, a default, an
  error message or a check that removes the failure for every user over a sentence in the skill.
- **No duplicated documentation.** Workflows and reference live in `docs/`. The CLI serves
  them (`mockyard docs <topic>`), version-matched to the installed package. The skill is a thin
  router: which workflow am I in, where to read, and the command that proves it is done.
- **Harness-neutral.** Users run Claude Code, pi and opencode. The skill is a plain Agent
  Skills folder (`SKILL.md` plus references generated from `docs/`), installed by
  `mockyard skill install --target <harness>`. Nothing in it depends on one harness's tools.
- **Every workflow ends in a mechanical check** the agent can run (`mock check --strict`, a
  topology check, `status`, `doctor`), with `--json` and hints that name the fix.

## Product changes expected (confirm with eval failures before building)

| Change | Why |
|---|---|
| `mockyard docs [topic]` | docs reachable from any harness, matching the installed version |
| `mockyard skill install` | one way to put the skill where each harness looks |
| `mockyard init` | a starter topology and folders from a few flags, instead of writing YAML cold |
| `mockyard topology check` | validate and explain a topology without creating clusters |
| `mockyard diagnose` | one command gathering status, failing pods, events, egress violations, likely cause, next command |
| `mock status <name>` | which phase a mock is in and the single next command |

## Skill shape

`skills/mockyard/SKILL.md`: what Mockyard is in a few lines; a table from situation to
workflow page; per workflow the done-check; how to get any doc (`mockyard docs`). Workflow
pages are ordinary docs under `docs/workflows/` (start here, new environment, edit a topology,
add a mock, capture, troubleshoot). `skills/add-a-mock` is folded in.

## Evals

Cases live in `evals/<suite>/<case>/` in the layout `claude plugin eval` reads (`prompt.md`,
`case.yaml`, `graders/`, a scaffold script and input files), plus a `grade.py` per case for
deterministic grading. A runner executes each case in a fresh workspace with a driver per
harness (Claude Code first; pi and opencode later), with and without the skill, records
turns, tokens, cost and the transcript, runs the grader, and writes results the skill-creator
viewer can show.

| Suite | Cluster | Graded by |
|---|---|---|
| topology: from a description; edits | no | script asserts properties of the parsed topology |
| mock: from service source, from the caller only, from a spec, from a capture | no | hidden requests replayed against the mock and compared with golden responses of the real fixture service; `mock check --strict` |
| troubleshoot (frozen): a broken environment's status, logs and state as files | no | script validates the fix; judge model scores the diagnosis against a rubric |
| live (`evals/live/`): troubleshoot, the local-image loop, a missing mock that breaks a release, a multi-cluster context bug | yes, one environment at a time, set up by the harness | the fix exercised live (pod Ready, the Service's answer, a fresh release rolls out), files unchanged, not recreated |
| triggering | no | should / should-not trigger prompts |

Fixtures reflect the owner's stack: callers and services in Java/Spring, Kotlin, Python
(FastAPI) and JavaScript, with realistic request building (client wrappers, generated SDKs,
interceptors, pagination, auth headers). Golden responses are produced by running the fixture
service where a runtime is available, so the source the agent reads and the truth it is graded
against cannot drift apart.

Measures: pass rate by model and arm; turns, tokens, cost, wall time; a failure category read
from the transcript (product gap, doc gap, skill gap, bad case, flake); questions asked;
actions outside the workspace. Models: Haiku 5.5 and Sonnet 5.5 are the targets; Opus 5.5 is
the ceiling (if it fails, the case or the product is broken). Iterate on two thirds of the
cases; report on a held-out third with different fixture applications.

Cost: runs use the Claude Code login of whoever runs them (on a subscription, usage counts
against its limits, not a per-token bill). A ceiling is still set per pass (`25 USD`
equivalent for now), which sizes the first passes: few cases, one run each, growing as the
per-run cost is known.

## Loop

Run; read the failing transcripts; classify; fix product, then docs, then skill, then the
case; re-run the affected suite; add a line to the ledger below.

## Phases

1. Foundations: `mockyard docs`, workflow pages, the skill skeleton and installer, the eval
   runner, three smoke cases, baselines without the skill.
2. Mock suite.
3. Topology suite (`init`, `topology check`).
4. Troubleshooting from frozen environments (`diagnose`).
5. A small live tier. **Built 2026-11-15**: four cases in `evals/live/` against real
   environments (harness-owned lifecycle, the command broker as the guard, teardown and
   a safety diff of the Podman store per run); self-checked; agent results to be measured.
6. Held-out run and report; trigger-description tuning.

## Ledger

| Date | Change | Evidence | Effect |
|---|---|---|---|
| 2026-11-14 | Phase 1 built: `mockyard docs`, workflow pages, `skills/mockyard`, `skill install`, eval runner with three smoke cases | `evals/results/2026-11-14-smoke/analysis.md` (12 runs, one per cell) | All 12 pass. With the skill: 20-50 % fewer turns and lower cost, same outcomes; the skill adds routing, not capability, because the docs are reachable from the CLI. Cases are too easy to separate arms or models. |
| 2026-11-14 | Items 1-5 of "Next, from the smoke pass": `mockyard topology check` (also the topology section of `doctor`, the skill's done-check, and a `topology-check` assertion in `topology/hub-two-targets` with a `hostname-clash` wrong variant); `mock stop` and `POST /__mocks/shutdown`, capture with `--reload` from the start; `--help` pointers, `docs topics`, `docs search`, aliases and mistaken-command hints; table of contents for pages over 24 KB; `scan` on same-file constants and MockWebServer tests; `next_id(start=)`; a note on recorded 401/403 | `evals/results/2026-11-14-smoke/analysis.md` | to be measured |

| 2026-11-14 | Re-ran the smoke cases after the pass-1 fixes, 3 runs per cell (36 runs, 5.61 USD) | `evals/results/2026-11-14-after-fixes/iteration-1/`; this analysis | 33/36 pass. Fixes confirmed: 0 docs-command errors; `--help` → start-here in 18/18; `topology check` exit 0 in 12/12; 0 leftover hosts; `next_id(start=)` 12/12; `scan` 4/4 calls. Regression: the TOC hides `topology.md`'s example (12/12 topology runs needed `--full` or a 46.8 KB anchor dump). New product gap: capture's `--generalise` and replay fallbacks make a tape that passes `check --strict` (3 capture failures; an infinite pagination loop in one run). Harness bug: turns taken from the last `result` (spring Haiku with skill: 22.0 is really 32.3). Skill: still routing; fewer turns in 3 of 6 cells, none on spring Haiku. With the skill, 0/6 capture self-tests (4/6 without) and 0/3 live checks on spring Sonnet (3/3 without). |

| 2026-11-14 | Pass-2 fixes (capture coverage note and derived lookups; `lookup_partial`, `capture_review_left`, `no_self_tests` warnings; `mock accept`; `mock.unhandled()` 501; `mock run --detach`; docs `## Example`/`--grep`; harness) measured on five hard cases: baseline 20 runs (16/20, 2.95 USD) vs after Haiku ×3 (23/30) and Sonnet ×1 (8/10), plus capture-catalog 4/4 (4.20 USD) | `evals/results/2026-11-14-hard-baseline/`, `evals/results/2026-11-14-hard-after-fixes/`; this analysis | `--detach` 26/26 host starts (0 foreground/`&`, 0 timeouts, 0 leftovers); `detail-later-page` 1/4 → 0/8; every Haiku mock has self-tests; with skill `calls --unmatched` 9/9 vs 3/9. 5 failures are grader problems (`no-cluster-commands` ×2, 422 order ×2, `cause-named` wording ×1): Haiku 26/30 without them. capture-paged-detail create is confounded: writers 6/7 pass, refusers 0/5 (`.env` says "shared"); the one writer failure is a replayed stub `check` cannot see. New holes: an edit hides `capture_review_left`; the self-test client ignores stubs; redacted auth loses its scheme (`lookup_partial` false positive); `mock accept` as a quick exit; host restart clears `--unmatched`. Skill: pass rate equal (13/15 each, Haiku), cheaper in most cells, with the skill `up` in 2/3 frozen runs. Three skill digests within the Haiku pass. |

| 2026-11-14 | Fix round 3 (self-test client serves stubs; `capture_review_left` on edited handlers; write probe; `success_not_recorded`; scheme-preserving redaction; `calls --unmatched` from the journal; skill done-checks; grader fixes; the write policy stated in capture-paged-detail) measured on a targeted re-run: capture-paged-detail both arms ×3 on Haiku and Sonnet; caller-only-openapi, frozen-undeclared-image and from-source-error-paths with the skill ×3 on Haiku (21 runs, 2.60 USD) | `evals/results/2026-11-14-targeted/` (four iterations, one skill digest `69bd747a8f27306b` in every run) | 21/21 pass, every assertion. capture-paged-detail with the skill vs without: Haiku 32 vs 44 turns and 0.042 vs 0.067 USD; Sonnet 16 vs 19 turns and 0.29 vs 0.38 USD. Frozen case: `mockyard up` in 0/3 runs (was 2/3); the one counted "environment change" is `podman image exists`, a read the signal over-counts. The prompt, the product and the graders all changed since the last pass, so the capture result cannot be credited to one of them. The five hard cases no longer separate arms or models on pass rate: further passes on them will not teach more. |

| 2026-11-15 | Live tier built: four cases in `evals/live/` (`undeclared-image`, `ship-local-change`, `release-fails-missing-mock`, `wrong-kube-context`); the harness owns the environment (preflight, setup with the fault, grading against the live environment, teardown always with a sweep by run prefix and a before/after diff of the Podman store that stops the pass on damage); the agent reaches the machine only through a command broker outside the sandbox (read-only podman plus `build`/`tag`, the environment's `mockyard` commands); no new sandbox allowance. Product fix: `status` no longer blames a pod that pulled an image refused before it was declared (`mirror.pod_images`, test) | `evals/README.md` "Live cases" (timings); live self-check: all four cases, 21 variants, pass; one Haiku proof run `evals/results/2026-11-15-live-proof/` (with the skill: pass, 8 turns, 0.008 USD) | measurements only; agent results to be measured |

| 2026-11-15 | First measured pass of the live tier: Haiku, both arms, 2 runs per cell (16 runs, 0.36 USD, 50 min); live self-check re-run first (21 variants ok). Podman images, volumes, containers and networks identical before and after | `evals/results/2026-11-15-live-baseline/iteration-1/`; this analysis | 13/16 pass: with the skill 6/8, without 7/8 (2 runs per cell: no rate to read). `ship-local-change` and `wrong-kube-context` 4/4 each in both arms. Three failures, each with a cause: (1) `release-fails-missing-mock` with the skill: the mock was right, then `status` showed `tcp:catalog:80: ... Name does not resolve` with the hint "environments are recreate-only: run `mockyard down` then `mockyard up`"; the agent did that (`not-recreated` fails). The mock was only not wired yet: **wrong hint in the product**. (2) `undeclared-image` with the skill: declared the image, `topology check` ok, then stopped and told the user to run `mockyard up` ("it changes the running environment and can recreate clusters"): the skill's done-check from fix round 3 ("tell the user to run `mockyard up`"), written for the frozen case, is wrong when the environment runs and the user asked to fix it. (3) `undeclared-image` without the skill: swapped the Deployment to the already declared `python:3.12-alpine` (the planted wrong answer). Confirmed from the list below: `mock check --strict` passed in 0/4 release runs (`no_provenance`), every agent fell back to the plain check. `wrong-kube-context` with the skill: 16.5 vs 24.5 turns. |

| 2026-11-15 | Items 6-8 of "Next, from the live tier": `status` marks a failing `dns:`/`tcp:` check `not_wired` when `wire` manages the name and the live Corefile lacks it (problem line names the mock, hint says `mockyard wire`); the undeclared-image hint says `up` recreates nothing; skill: apply the fix when an environment runs and the user asked, `mockyard down` only with the user's word. Re-ran the two affected cases: live self-check (11 variants ok), then Haiku, both arms, 3 runs per cell (12 runs, 0.28 USD) | `evals/results/2026-11-15-live-after-hints/iteration-1/` | 12/12 pass, every assertion; `mockyard down` in 0/12 runs (was 1/4 on the release case); the new not-wired message appeared in 4/6 release runs and each was followed by `wire`; every with-skill undeclared-image run applied the fix itself (`up` 3/3). With the skill vs without: release case 25.3 vs 32.7 turns, 0.030 vs 0.043 USD; undeclared-image 9.3 vs 12.0 turns. Still open: `mock check --strict` 0/6 in the release case. Three runs per cell: the two failures are gone, a rate is not established. Podman store identical before and after. |

## Next, from the smoke pass (product first)

1. `mockyard topology check`: every topology run ended on `doctor --no-network` exiting 1 for
   machine reasons; then point the skill's done-check at it.
2. Stopping a mock host an agent started (`mock stop` or a shutdown endpoint), and the capture
   workflow using `--reload` from the start.
3. Discoverability without the skill: `--help` ends with the start-here pointer; `docs topics`
   and `docs search <words>` work.
4. Large pages: workflow pages link exact sections; `docs <topic>` prints a table of contents
   for a large page.
5. Smaller: `scan` on Kotlin string templates with constants; `next_id()` returns a string;
   one line on making a mock reachable from targets in `workflows/new-environment`.
6. Harder cases (stateful and error paths the obvious flows do not exercise, mixed-profile
   topologies) and three runs per cell before reading anything into pass rates.
7. Harness: large tool outputs are stored under a denied folder; give each run its own
   configuration directory.

## Next, from the second pass (product first)

1. `capture` must not produce a tape that passes `check --strict`: report ids seen in other
   recorded responses that were never looked up, and warn in `check` for a partial lookup and
   for generated handlers left unreviewed.
2. The generated replay handler answers an unrecorded query with the first recorded response
   (an endless pagination loop in one run): answer 501 naming the recorded keys.
3. The table of contents hides the example at the top of `topology.md`: give it a section,
   make the title anchor print only the introduction, and say how to grep the whole page.
4. `mock run --detach` (returns when ready, pairs with `mock stop`); quote the scaffolded
   `description:`; suggest the file for a `client_calls` source path that is not found;
   generated handlers must not shadow the proxy while `proxy:` is set.
5. Skill done-check for a mock: self-tests for the flows changed, and a served check with
   `calls --unmatched` when the application cannot run.
6. Harness: count turns over every `result` event; a per-run configuration directory.
7. Cases: stricter hidden requests in the capture case; new cases for paged detail, error
   paths, a topology edit, a frozen troubleshooting scenario, and a caller-only mock.

## Next, from the hard-case passes (product first)

1. The self-test client serves `stubs.yaml`, as the host does.
2. `capture_review_left` holds while a handler still calls the generated replay or lookup
   helpers, whatever else changed in it.
3. A write probe in `check --strict`: a recorded 2xx create, replayed with a changed unique
   field, must return it, be readable by id, and make the list grow.
4. `capture` and `check` say when only error responses were recorded for a call the
   application makes.
5. Redaction keeps the authorisation scheme; `calls --unmatched` survives a host restart.
6. Workflow: how to handle writes when recording (one labelled create through the proxy and
   say so, or model the create from the detail shape).
7. Skill: after a fix to a file, hand `mockyard up` to the user unless asked to run it; never
   restart a host to clear unmatched calls; accept a generated handler only when the recorded
   values are all the application can send.
8. Cases: state the write policy in capture-paged-detail; a command check that reads the
   first word and ignores `--help`; 422 errors compared as a set; a wider cause check or a
   judge; settle the spec's ordering line in caller-only.
9. Harness: snapshot the skill at the start of a pass; run the agent's shell as bash; re-grade
   stored outputs with changed graders.


## Next, from the live tier (product first; to be confirmed by a measured pass)

1. `mock check --strict` cannot pass for a mock written from the caller's code alone when the
   real service and its API description are out of reach (the catalog case): `client_calls`
   with a `source:` is not provenance. Count it (or a `provenance: caller` statement), or say in
   the hint that strict needs one of the three and how to state that none exists.
2. `mockyard spinnaker check` calls a template "supported" that the emulator's Gate then
   refuses at create time (`Illegal template name: ...` for a `:` or `,` in
   `metadata.name`): run `validate_template` in the check.
3. A kube context the application expects but the topology does not define is invisible to
   `mockyard status` (only the application's log and `/healthz` say it). A `contexts` line in
   `status` (or `kubeconfigs[].expect`) would make the multi-cluster context class
   discoverable without reading the app's log.
4. After `wire` updates a kubeconfig Secret (or `up` re-applies a `hub_setup` ConfigMap), the
   application's pods see the old files until the kubelet syncs the volume or the pod
   restarts; neither command says so. Measured for the context fix: `wire` 3.3 s, release-api
   saw the new context 79 s later without a restart (and then released fine). An agent that
   checks at once sees the old failure. A note in the output (or `--restart`) would save that.
5. Harness: pi and opencode drivers need the same shims and boundary; `mockyard dev` has no
   live case (refused by the broker: it runs a host process outside the sandbox).

From the first measured pass (2026-11-15):

6. `status_hint` answers a failing `tcp:`/`dns:` check with the recreate hint also when the
   name belongs to a project mock that is not wired yet. Say `mockyard wire` for those, and
   name the mock in the problem line.
7. The undeclared-image hint should say that `mockyard up` applies the entry to the running
   clusters and recreates nothing.
8. Skill: when an environment runs and the user asked for a fix, apply it with `up`, `wire` or
   `reload` and verify; hand the command to the user only when no environment runs here.
   `mockyard down` deletes state: not without the user's word.
9. Item 1 is confirmed (0/4 strict passes in the catalog case).
