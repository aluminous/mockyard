# Plan: the emulators as their own package

Status: stages 0 to 2 are done ([parity suite](../parity.md), [package](../../packages/emulators/README.md));
stage 3 is next. Decisions taken 2026-12-31 (see Decisions).
Figures were measured at `bb6d674` on a 4-core Linux machine.

## Goal

The Spinnaker and GHES emulators become a package that runs and is tested without the rest of
Mockyard. Four properties matter, in this order:

1. **Parity can be checked.** One command says which behaviours are proven, by what, and which
   are not.
2. **The code is simple and easy to read.**
3. **State is files.** What is in the folder is what the emulator knows.
4. **A test harness has the API it needs** to drive, wait for and query an emulator, over HTTP.

Not goals: project mocks, Jenkins, clusters, new emulated behaviour, publishing to PyPI, and
changing what `yard` offers to existing tests.

## Decisions

| Question | Decision |
|---|---|
| Starting point | Move today's code, then simplify it module by module behind a black-box suite. No rewrite. |
| Reference for parity | The real product. Today's emulator is the reference only where no recording or specification exists. |
| Storage | Files are the state. A restart continues from the folder. Edits by hand count after a reload or restart, not live. |
| Location | A second package in this repository (uv workspace). Its own repository is a later question. |
| GHES evidence | Record from a throwaway organization on github.com, labelled as github.com. This comes last. |
| Restart with an execution running | Waits, judgments, finished and queued executions continue; anything else running ends `TERMINAL`. |
| Name | `mockyard-emulators`, imported as `mockyard_emulators`. |

## Where things stand

| | Source lines | Test lines | Suite |
|---|---|---|---|
| Spinnaker | 17,800 | 8,200 | 176 s with files run 4 at a time; `test_conformance.py` alone takes 171 s |
| GHES | 14,200 | 6,200 | 42 s |
| `runtime` (events, faults, call journal, config) | 3,400 | 1,500 | 9 s |

**The code is nearly separable.** The emulators import `runtime`, `core/http.py`, one error class
from `core/errors.py`, two names from `serve/components.py`, and `serve_standalone` from
`serve/cli.py` for their `serve` commands. `runtime` imports one redaction helper from `mocks`.
Those are all the ties to cut.

**Parity is strong for Spinnaker, weaker for GHES.** Spinnaker has 1,795 recorded files and
replays them. GHES has no recording of a real server, only GitHub's 3.16 API description. In
`docs/FIDELITY.md`, about 1 in 7 Spinnaker rows and 1 in 3 GHES rows are `assumed`. Some of those
describe the emulator itself (501 answers, reset, seeding) and can never be recorded.

**The Spinnaker suite is not black-box.** GHES tests are almost entirely HTTP. The Spinnaker
harness replaces two store methods to see every state change, and its tests read
`store.executions`, set `clock.limit` and prepare the recording deployer in Python. Whatever they
reach in for is what an outside harness would miss too, so this list is the specification for the
missing API.

**State files are a copy today.** Memory is the truth (bare git repositories excepted), and
`state/` is written from events afterwards. Secrets are redacted in it, so it could not be loaded
back even if something tried.

## Design

### Layout

```
packages/emulators/
  pyproject.toml            own dependencies, own tests, no dependency on mockyard
  src/mockyard_emulators/
    core/                   records (files), events, faults, calls, config, server
    ghes/
    spinnaker/
    client/                 HTTP clients and pytest fixtures
  parity/                   cases, runner, report
  tests/                    unit tests of internals
```

`mockyard` depends on the package, never the reverse; a test fails if the package imports
`mockyard`. Project mocks and `serve` import events and faults from `core`. One package holds both
emulators, because splitting them would need a third package for `core`.

### Parity suite

A **case** is a folder of data: the configuration, the requests to send, the expected answers
and side effects, and any waivers with their reasons. The runner speaks only HTTP (and git), so
the same case runs against three targets:

| Target | What it proves |
|---|---|
| The emulator in the working tree | the everyday check |
| The emulator at the frozen baseline commit | a change altered nothing |
| The real thing: `pocs/golden/docker_stack.py` for Spinnaker (cases that deploy nothing), github.com for GHES | the case itself is right |

Every case carries its evidence, using the ledger's words plus one new one: `golden`,
`golden (github.com, <date>)`, `source`, `spec`, `assumed`, and **`baseline`**: recorded from
today's emulator. `baseline` proves that nothing changed, not that the behaviour is right, and the
report counts it apart.

`parity report` lists each ledger row with its evidence, its cases and its result, and prints the
totals. It fails when a `golden` row names no case, or a case names no row. That makes the ledger
checked instead of kept by hand. Waivers move from Python into the cases, and their number may only
go down without a stated reason.

### Storage

```
<state>/ghes/
  repos/acme/app/repo.yaml
  repos/acme/app/pulls/1.yaml          one record per thing, block-style YAML
  repos/acme/app/git/                  the bare repository
  counters.yaml                        next ids, so a deleted id is not reused
  secrets.yaml                         mode 0600: tokens, webhook secrets
  events.jsonl                         what happened, redacted
<state>/spinnaker/
  applications/release-app/pipelines/deploy.yaml
  executions/<id>.yaml
```

- One small module, `core/records.py`: `get`, `list`, `put`, `delete`. Everything goes through it.
- `put` writes a temporary file and renames it **before** the request is answered. Reads come
  from memory, loaded at start.
- One process owns a folder and takes a lock on it. A second one refuses to start.
- A change to several records is not atomic. The order is fixed (git first, then records), and
  loading reports what does not fit together instead of guessing.
- It survives a killed process, not a power cut (no `fsync`). That is enough for a test tool.
- Records name secrets instead of holding them, so a state folder without `secrets.yaml` can be
  attached to a bug report.
- **Reset** replaces the folder's contents with the seed. A **snapshot** is a copy of the folder.

Measured on the 172 recorded final executions: all of them survive YAML and back unchanged, key
order included (Spinnaker's key order is part of parity). Writing one takes 0.7 ms at the median
and 15 ms for the largest. So an execution is written at every status change, and context-only
changes are grouped as they are now (20 ms).

**Restart with an execution running** is the hard part. The JSON that Gate shows leaves out the
planned pipeline, each stage's configuration and its working state. The first version saves the
first two beside the execution, then:

- finished and queued executions, `wait` and `manualJudgment` stages continue;
- any other running task ends `TERMINAL` with a message naming the restart.

Real Orca redelivers the task instead. Copying that would repeat webhooks and deploys, so it
waits until someone needs it. The rule gets a ledger row (`assumed`).

### Harness API

Mostly there today under `/__ghes` and `/__spinnaker`. Events and entities are served only by
Mockyard's `control` process, so an emulator running alone has neither.

| Both emulators | Today | Change |
|---|---|---|
| `GET healthz`, `POST reset`, `POST reconcile` | yes | none |
| `faults`, `calls` | yes | none |
| `GET records?prefix=`, `GET records/<path>` | `control` only | serve from the emulator |
| `GET events?after=&wait=` | `control` only | serve from the emulator; include every status change |
| `GET`/`POST snapshots`, `POST snapshots/<name>/restore` | no | new |

| One emulator | Today | Change |
|---|---|---|
| Spinnaker `executions/<id>/wait`, `applied`, `echo`, `hosts`, `check`, `timing` | yes | none |
| Spinnaker `clock`: hold, advance, release | tests reach in | new; replaces `clock.limit` and `hold` |
| Spinnaker recording deployer (no cluster): its starting objects and job outcomes | chosen in configuration, but set up only from Python | set both through configuration or HTTP |
| GHES `deliveries`, `webhooks/drain`, `apps/...` | yes | none |

The package ships the clients and two pytest fixtures, `ghes` and `spinnaker`. `yard.ghes` and
`yard.spinnaker` become thin layers over those clients and keep their methods.

### Inside Mockyard during the experiment

Emulators keep sending events to `control`, so `state/`, epochs, test ids and `yard.state` stay as
they are. The emulator's own folder sits in its private data directory. In a cluster this means
two sets of files, a cost accepted only for the experiment (see stage 5).

## Stages

Each stage is useful by itself, and `main` works after each one.

**0. Clear the way.** Done: pull requests 20 to 24, which edited the same files, are merged. The
starting point for comparisons is `2474274` (to be tagged `emulators-baseline`).

**1. Black-box parity, before moving anything.** Build the case format, runner and report. Add
`clock`, set-up of the recording deployer and per-emulator events. Convert
`test_conformance.py` and the GHES schema checks. Record `baseline` cases for `assumed` rows that
have no test.
*Done when* the suite matches or beats today's pass and waiver counts over HTTP alone, a few
deliberately broken behaviours each fail it, and the cases that deploy nothing pass against the
real Spinnaker containers.

As built for Spinnaker, it differs from this plan in three ways:
- The recordings' own folders are the cases. One YAML file adds what a folder cannot say.
- `events` and `records` stay with stage 2, because `mockyard spinnaker serve` alone already serves
  both under `/__admin`. Only an event for every status change was added.
- There are no `baseline` cases. Four ledger rows had no test (45, 71, 140 and 353 of
  `FIDELITY.md`); they got ordinary tests, which do the same with less machinery.

As built for GHES:
- 31 cases use all 157 operations and all 33 webhooks the emulator has. Of the 138 ledger rows, 122
  name a case; ordinary tests check the others (seeding, timeouts, HTTPS, configuration errors).
- Their results are `baseline` recordings, normalised and checked against the 3.16 description.
- There is no `clock` for GHES. Nothing in a case waits for time to pass, so times are normalised.
- The report names each row's cases but not its evidence: the ledger says that itself.
- Nine behaviours broken on purpose each failed at least one case.
- Reading the recordings showed two faults of the emulator, left as they are and noted in the
  ledger: a pull request stays `behind` after `strict` is turned off, and a label whose name has a
  `/` cannot be read by name.

**2. Move.** Create the package, move the code and its tests, cut the ties listed above, and give
it a CI job. Files move unchanged, apart from imports, so that review is quick.
*Done when* the parity report is identical, Mockyard's full suite passes, and the reference
scenario passes on real clusters.
Known work: the emulator image is built from one source tree and from wheels listed in `uv.lock`
(`fetch/recipes.py`). A workspace package has no wheel there, so the recipe and its input hash
must take a second source tree. The Mockyard wheel must carry the package too.

As built:
- `mockyard.runtime` became `mockyard_emulators.core`; `mockyard.ghes` and `mockyard.spinnaker` kept
  their names. Mockyard's wheel holds both packages, so `mockyard` does not list the other as a
  dependency: it is not published.
- Alone, the package serves plain HTTP. HTTPS and the proxy port stay with `mockyard ... serve`,
  because they need Mockyard's certificate authority.
- Of the old import paths only `mockyard.spinnaker.plugins` still works: projects' plugins use it.
- `fixtures/` and `docs/` stayed where they are; both packages use them.
- The parity suite caught one mistake in the move: routing through a Starlette app answered 500
  where an injected fault must drop the connection.

**3. Files as state.** Start with Spinnaker's definitions (applications, templates, pipelines):
they live in one class, which proves `records.py` cheaply. Then executions, then GHES one service
at a time.
*Done when* a parity run that kills and restarts the emulator between requests gives the same
answers, and `reset` and `snapshot` are folder operations.

**4. Simplify.** One module per pull request, largest and most tangled first (`gate.py`,
`executor.py`, `auth.py`, `ghes/service.py`). The rule is that the parity report does not change.
A pull request that needs a new waiver is a behaviour change and is handled as one.

**5. Decide.** Keep the package if all of these hold; otherwise fold it back in and keep the
parity suite, which is worth having either way:
- its suite takes under 90 s on 4 cores, and one module's tests take seconds;
- someone can run `serve ghes` and write a test without reading anything about Mockyard;
- the `state/` copy can be dropped for the emulators, so one storage system remains, not two;
- it has fewer lines than it started with.

Only then consider a separate repository and publishing.

**6. Record github.com.** Last, and useful whatever stage 5 decides, because the cases are data.
Until then the GHES `assumed` rows stay listed as unproven. Go through the rows that describe
GitHub itself. Webhooks need no public receiver, since GitHub's API returns the headers and body
of each App or webhook delivery it attempted. Known differences from GHES 3.16 become waivers.
Scrub tokens before committing. It needs a throwaway organization, an App in it and a token.

## Speed

The Spinnaker parity suite replays its cases on four emulators at a time and takes about 92 s on 4
cores, measured (the suite it replaces: 171 s). No `pytest-xdist`: the runner starts the emulators
itself.

## Risks

| Risk | What limits it |
|---|---|
| The suite passes but would miss a real change | Break behaviours on purpose in stage 1; run cases against the real Spinnaker |
| github.com differs from GHES 3.16 | The 3.16 API description wins on shape; each recording says where it came from |
| File writes slow executions down | Largest write is 15 ms; compare suite time before and after stage 3 |
| Moving files conflicts with work in progress | Stage 0, and one short move |
| Two storage systems stay for good | Dropping one is a condition in stage 5 |
