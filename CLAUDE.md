# Mockyard: working notes for agents

Read `README.md` and `docs/workflows/start-here.md` first; the topic pages under `docs/` describe
what exists. `docs/plan.md` is the plan the project started from, kept for history: it was not
kept in step with the code and is not the source of scope.

## Ground rules

- **Fresh code only.** Mockyard replaces an earlier, private harness. Nothing is copied from it;
  what was learned from it is restated in the topic pages and in `docs/poc-findings/`.
- **When working as a subagent: do not commit, push, or create branches.** The orchestrating
  session reviews and commits. **Stay in your assigned paths**: other agents may work in this
  repository at the same time.
- **Smallest change that does the job.** No refactoring, new options or abstraction layers beyond
  what the task needs. Every fix comes with a test that fails without it.
- The code is packed by hand to 100 columns. Do not run `ruff format`; `uv run ruff check .` must
  pass.
- Python >= 3.11, `uv` for everything (`uv sync --extra dev`, `uv run pytest`, `uv run ruff check`).
- New third-party dependencies need a one-line justification in your report. Prefer the standard
  library and the existing dependencies (httpx, pydantic, PyYAML).
- The emulators are a package of their own, `packages/emulators/` (its `README.md`): `mockyard`
  imports `mockyard_emulators`, never the reverse. Emulator tests that need Mockyard go to
  `tests/emulators/`.
- Nothing downloaded or generated at runtime is committed: tools and caches go under `.tools/`,
  environment folders under `.mockyard/`, PoC scratch under `pocs/<name>/out/`.

## Development environment

- The reference setup is macOS arm64 with rootful Podman (a VM with about 10 GiB and 5 CPUs);
  Linux with Docker also works. Do not assume `kind` is on PATH: the pinned Kind binary is
  downloaded into `.tools/bin/` and its checksum verified.
- Expected on PATH: `kubectl`, `helm`, `git`, `gh`, `curl`, `uv`.
- Kind with Podman needs `KIND_EXPERIMENTAL_PROVIDER=podman`.
- Cluster work is memory-bound: never leave clusters running when you finish, and do not run two
  cluster-creating jobs at once unless your brief says so. Prefix every cluster you create with
  the name given in your brief so leftovers can be identified.

## Proof-of-concept conventions (`pocs/`)

- One folder per PoC: `pocs/<name>/` with a runnable entry script (`run.sh` or `run.py`) that exits
  0 on success, prints what it verified, and cleans up everything it created (also on failure).
- Write the finding to `docs/poc-findings/<name>.md`: what was tested, exact versions, what worked,
  what did not, measured numbers, and the recommendation for the real implementation. State
  plainly anything you could not verify.
- PoC code is throwaway; clarity beats structure. Product code goes under `src/mockyard/`
  or, for the emulators, `packages/emulators/`. When a PoC has become product code, delete the PoC
  folder and keep its findings page.

## Fidelity rule (emulators)

Every emulated Spinnaker or GHES behaviour must have an entry in `docs/FIDELITY.md` citing a golden
capture under `fixtures/`, an upstream source file, or the tag `assumed`. Do not add behaviour from
memory without an entry.
