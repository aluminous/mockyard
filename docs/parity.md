<!-- mockyard-docs: internal -->
# Parity suite

`packages/emulators/parity/` replays what real Spinnaker 1.25.4 was recorded doing against the emulator, over HTTP
only, and compares everything that came back. The same cases run against the real containers.
For GHES there is no recording of a real server: its cases compare with GitHub's 3.16 API
description and with what the emulator did before ([GHES cases](#ghes-cases)).

```bash
cd packages/emulators
uv run python -m parity run                       # all cases, 4 emulators at a time, about 110 s
uv run python -m parity run 'stages/wait/*'       # names or patterns
uv run python -m parity run 'ghes/*'              # GHES only, about 20 s
uv run python -m parity run --src <folder>        # another checkout's emulator, same cases
uv run python -m parity report                    # which case checks which FIDELITY.md row
uv run python -m parity record ghes/pulls         # write a GHES baseline from this emulator
```

`test_parity.py` in the package's `tests/spinnaker/` and `tests/ghes/` runs all of it under pytest.
The bake cases need `git` and `kustomize` (or `kubectl kustomize`). `--src` takes the other
checkout's `packages/emulators/src`, or its `src` from before the emulators were a package. Paths
below without a folder in front (`parity/...`) are in `packages/emulators/`.

## Spinnaker cases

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

## GHES cases

A case is a file `parity/cases/ghes/<name>.yaml`: a list of requests and git commands, run in order
on a freshly reset emulator with the configuration in `fixtures/ghes/config/`.

```yaml
# Commit statuses and the combined status.
steps:
  - app 101: PATCH /app/hook/config
    body: {url: "${sink}/ci"}
  - alice: GET /repos/acme/app/commits/main
    save: main
  - alice: POST /repos/acme/app/statuses/${main.sha}
    body: {state: fine}
    status: 422
  - git: git clone -q ${alice}/acme/app.git w; cd w; git log --format=%s
```

| Part of a step | Meaning |
|---|---|
| `alice: GET /path` | who asks, and what. Who: a user of the configuration, `anonymous`, `app <id>` (signs in as the App), `token <value>`, `basic <user>:<password>`. A path is below `/api/v3`; `${host}/...` is a full address |
| `git: ...` | a shell script; what it prints and what the server says are compared. `${alice}` is the server's address with alice's credentials |
| `body`, `headers` | of the request; a `body` that is a plain string is sent as it is |
| `status` | the expected status, needed unless it is 2xx; `no answer` for a dropped connection |
| `save: name` | keeps the answer: `${name.sha}`, `${name.0.id}`, `${name_headers.etag}` |
| `why` | a remark |
| `${sink}/...` | the webhook receiver; every step then also compares the webhooks it caused |

`config:` at the top of a file replaces top-level settings of `ghes.yaml` for that case.

Two things are compared:

- **The 3.16 API description**: the shape of every answer and every webhook.
- **The baseline**, `fixtures/ghes/baseline/<name>.json`: status, headers, body, git output and
  webhooks of every step, as the emulator gave them when the case was recorded. It proves that
  nothing changed, not that the answer is right. Values that differ from run to run have names
  instead (`<sha 2>`, `<now+60m>`), and an object seen before is written `same as <step>.<path>`.

After an intended change, run `record` for the cases that fail and read the difference in git: it
is the review of what changed. A new operation or webhook needs a case, or `report` fails.

Some baselines hold answers that are probably wrong. Their steps say so under `why`, and the
ledger's notes call them "known fault".

## The ledger

A row of [FIDELITY.md](FIDELITY.md) is checked by the case whose folder holds a recording the row
cites. `report` fails when no case replays a cited recording, or no row cites a replayed case.
Recordings that are no case are listed under `elsewhere` in the YAML file, with who checks them.
A row marked `NOT REPLAYED` is cited only by skipped cases. A GHES row names its cases:
`baseline: pulls, labels`.

## Against the real Spinnaker

```bash
uv run python pocs/golden/docker_stack.py up      # about 7 GiB of memory
(cd packages/emulators; uv run python -m parity run --target real)
uv run python pocs/golden/docker_stack.py down
```

This proves the cases themselves. It runs those that deploy and download nothing, one at a time
and in real time, so it takes about an hour. Start the stack afresh for each run: a pipeline saved
by the run before is in the way. Status sequences and first snapshots are left out:
only the emulator reports every change.

Last run, 2026-12-31: all 70 such cases match. Two of them needed a corrected replay and were
repeated on a second fresh stack.

## When something differs

The emulator is wrong until a recording says otherwise (for GHES: unless the change was intended).
Fix it, and correct its ledger row. A
waiver is for what cannot match, such as fields only a live cluster fills in, and says why.
