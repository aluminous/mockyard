<!-- mockyard-docs: internal -->
# Parity suite

`parity/` replays what real Spinnaker 1.25.4 was recorded doing against the emulator, over HTTP
only, and compares everything that came back. The same cases run against the real containers.
GHES is not in it yet.

```bash
uv run python -m parity run                       # all cases, 4 emulators at a time, about 90 s
uv run python -m parity run 'stages/wait/*'       # names or patterns
uv run python -m parity run --src ../other/src    # another checkout's emulator, same cases
uv run python -m parity report                    # which case checks which FIDELITY.md row
```

`tests/spinnaker/test_parity.py` runs all of it under pytest. The bake cases need `git` and
`kustomize` (or `kubectl kustomize`).

## A case

Every folder under `fixtures/spinnaker/1.25.4/` with recorded exchanges is a case; nothing has to
be registered. For each one the runner:

1. resets the emulator, holds its clock, and puts the recorded `before-objects` in its recording
   deployer;
2. creates the applications, templates and pipelines the recording started from;
3. sends the recorded requests in order, moving the clock by the recorded gaps between them;
4. lets the executions finish and compares.

| Compared | Against |
|---|---|
| Every Gate answer: status, headers, body; the same execution under the same id each time | `NN-*.json` |
| Final executions, field by field, and the key order of `trigger` | `<label>-final.json` |
| The execution just after its trigger, where the capture looked early enough | `<label>-snapshots/001-*` |
| Every status the capture's polling saw, of execution, stages and tasks, in order | `<label>-polling.json` |
| Echo events per endpoint (how many of each), and complete deliveries | `<label>-echo-*.json`, `echo/examples/` |
| Requests of webhook stages and artifact downloads: headers in order, body | `*-webhook-requests.json`, `github-artifact/ghes-requests.json` |
| Objects applied: which, and Spinnaker's labels, annotations and versioned references | `<label>-objects*.yaml` |

Extra list items and a different order are differences too, except in Java sets. Ids, times and
hosts are normalized (`parity/compare.py`).

What a folder cannot say by itself is in `parity/cases/spinnaker.yaml`, by folder name or
pattern:

| Key | Meaning |
|---|---|
| `skip` | why the case is not replayed |
| `waivers` | `path` (regular expression) that may differ, `in` which file, and the `reason`; `target: real` for the containers only |
| `after` | cases to play first (a second run that builds on a first) |
| `applications`, `templates`, `pipelines`, `children` | definitions made before the recording began |
| `serve`, `git`, `recorded` | what the artifact hosts answered |
| `deployer` | outcomes of Jobs |
| `sink` | how a receiver misbehaves, from which request on |
| `evaluate_expression` | expressions to send to Gate afterwards |

A waiver that nothing needs fails the full run, so the list cannot rot.

## The ledger

A row of [FIDELITY.md](FIDELITY.md) is checked by the case whose folder holds a recording the row
cites. `report` fails when no case replays a cited recording, or no row cites a replayed case.
Recordings that are no case are listed under `elsewhere` in the YAML file, with who checks them.
A row marked `NOT REPLAYED` is cited only by skipped cases.

## Against the real Spinnaker

```bash
uv run python pocs/golden/docker_stack.py up      # about 7 GiB of memory
uv run python -m parity run --target real
uv run python pocs/golden/docker_stack.py down
```

This proves the cases themselves. It runs those that deploy and download nothing, one at a time
and in real time, so it takes about an hour. Start the stack afresh for each run: a pipeline saved
by the run before is in the way. Status sequences and first snapshots are left out:
only the emulator reports every change.

Last run, 2026-12-31: all 70 such cases match. Two of them needed a corrected replay and were
repeated on a second fresh stack.

## When something differs

The emulator is wrong until a recording says otherwise. Fix it, and correct its ledger row. A
waiver is for what cannot match, such as fields only a live cluster fills in, and says why.
