# Runtime and state contract (`mockyard_emulators.core`)

This is the interface emulators, the `yard` fixture and the CLI code against. Emulators keep their
own truth in memory and report everything observable as **events** to one **journal** owned by the
`control` process. The journal gives a single ordered timeline; a **store** derived from it answers
the admin API; a write-behind **projector** turns it into files under `state/` for people, agents
and post-mortems.

```
emulator --EventSink--> control: Journal --listener--> StateStore --> admin API (/__admin)
                                    \--follow()--> Projector --> state/   (mount transport)
                    host: StateSync --GET /events--> Projector --> state/ (sync transport)
```

Modules: `journal.py` (Event, Journal, redaction, path validation), `store.py`, `projector.py`,
`admin.py`, `client.py` (admin clients, `EventSink`), `sync.py`, `config.py`, `app.py`,
`component.py` (what a server needs of an emulator), `standalone.py` (one emulator alone). They
are in the emulators' package (`packages/emulators/`), which `mockyard` imports, never the reverse.
Nothing is global: construct everything explicitly; several instances can share a process.

## Events

| Field | Type | Set by | Meaning |
|---|---|---|---|
| `seq` | int | journal | Monotonic from 1, no gaps, across epochs. |
| `epoch` | int | journal | Starts at 1; `POST /epoch` increments it. |
| `ts` | str | journal | RFC 3339 UTC with milliseconds: `2026-11-12T10:00:00.123Z`. |
| `source` | str | emitter | `ghes`, `spinnaker`, `mocks`, `control`, `cluster:target-a` (`[a-z0-9][a-z0-9_.:-]*`). |
| `kind` | str | emitter | Dotted words, prefixed by the component: `ghes.pull_request.opened`. |
| `data` | object | emitter | JSON-able payload (str keys, finite floats). Redacted. |
| `entity` | str? | emitter | Entity path (below) when the event changes an entity. |
| `state` | object? | emitter | Full current snapshot of `entity` (not a patch). Redacted. |
| `deleted` | bool | emitter | `true` instead of `state` when the entity is gone. |
| `test` | str? | journal | Current test id (`PUT /test`). |
| `correlation` | str? | emitter | Free-form id tying related events (delivery id, execution id). |

Wire/file form: one compact JSON object, keys in the order above (`test`/`correlation` after
`kind`, then `data`, then `entity` + `state`/`deleted`); absent optional fields are omitted.
Treat `Event.data`/`Event.state` as read-only (they are shared, not copied, on read).

Journal-generated events: `control.epoch.bumped` (`data.previous`; it is the first event of the new
epoch), `control.test.started` (`data.test`), `control.test.cleared` (`data.previous`),
`control.config.reconciled` (entity `config-status/<component>`).

## Entity paths

An entity path is a relative POSIX path without extension; it becomes `state/<path>.yaml`.
Segments consist of `[A-Za-z0-9_.-]` and `%XX` escapes (uppercase hex), do not start with `.`,
and are at most 128 characters (whole path max 512): no `.`/`..`, no hidden files, no empty
segments, no absolute paths. `history` and `bodies` are reserved as the first segment.

Build paths with `entity_path(*parts)`, passing **raw** values (str or int): each part is
percent-quoted into one segment (`quote_segment`): bytes outside `[A-Za-z0-9_.-]` become `%XX`
(non-ASCII as UTF-8 escapes) and a leading `.` becomes `%2E`, so
`entity_path("ghes", "repos", "acme", "app", "branches", "feature/x")` is
`ghes/repos/acme/app/branches/feature%2Fx`. Do not pre-quote: `%` is quoted too (`50%` ->
`50%25`). `unquote_segment()` reverses it. A part that is empty, or longer than 128 characters
once quoted, raises `ValueError` (shorten or hash it yourself). `validate_entity_path()` checks a
complete, already-quoted path. Paths differing only in case collide on macOS; do not rely on case.

Proposed tree:

| Prefix | Owner | Examples |
|---|---|---|
| `ghes/` | GHES | `ghes/repos/<org>/<repo>`, `ghes/repos/<org>/<repo>/pulls/<n>`, `ghes/deliveries/<seq>-<event>` |
| `spinnaker/` | Spinnaker | `spinnaker/executions/<id>`, `spinnaker/applications/<name>` |
| `mocks/<name>/` | mocks | `mocks/<name>/unmatched/<seq>`, `mocks/<name>/expectations/<id>` |
| `clusters/<name>/` | cluster watchers | `clusters/<name>/rollouts/<namespace>/<rollout>` |
| `config-status/<component>` | each process's config registry | `config-status/ghes`, `config-status/control` |

Snapshots: a mapping; the top-level key `meta` is reserved (the projector adds it). Keys keep
their insertion order in every view (store, API, YAML), so emit them in a reader-friendly order.

## Emitting: `EventSink`

Emulators depend only on the `EventSink` protocol (`mockyard_emulators.core.client`):

```python
from mockyard_emulators.core import EventSink, entity_path

class PullRequests:
    def __init__(self, sink: EventSink) -> None:
        self.sink = sink

    def open(self, org: str, repo: str, pr: dict) -> None:
        self.sink.emit(
            "ghes.pull_request.opened",
            {"number": pr["number"], "headers": request_headers},   # redacted for you
            entity=entity_path("ghes", "repos", org, repo, "pulls", pr["number"]),
            state=pr,
            correlation=delivery_id,
        )

    def close_repo(self, org: str, repo: str) -> None:
        self.sink.emit("ghes.repo.deleted", entity=entity_path("ghes", "repos", org, repo),
                       deleted=True)
```

* `InProcessEventSink(journal, source)`: appends directly (local all-in-one, unit tests;
  `ControlRuntime.sink("ghes")`).
* `HttpEventSink(base_url, source)`: in-pod; posts to `http://<control>/__admin/events` from a
  background thread in batches (up to 100 events, 10 ms linger). A failed batch is retried
  indefinitely with capped exponential backoff (0.1 s doubling to 2 s), keeping its `batch_id`,
  so a batch that was applied but whose response was lost is not duplicated. Events emitted
  before control is reachable are delivered in order once it comes up. The queue is bounded
  (`max_queue`, default 10,000 events); when full, the **oldest** queued events are dropped and
  counted. `healthy` is false while a failing backlog exists or once anything was dropped
  (also: a batch control rejects with 4xx is dropped; `close()` drops what it could not deliver
  within its timeout). `emit` never blocks on the network and never raises for transport
  problems.
* Both raise `ValueError`/`TypeError` at `emit` for programming errors (bad kind, bad entity path,
  `state` without `entity`, non-JSON values), so they fail in unit tests.
* `sink.register_secret("ghp_...")`: scrub that literal from every later event of this sink
  (the HTTP sink scrubs before sending, so the secret never leaves the process).
* `exempt_keys=[...]` on either sink: extra key names never redacted by key (see Redaction);
  the HTTP sink sends them with each batch so control applies the same exemptions.
* `sink.flush(timeout)`, `sink.close()`, `sink.stats()` (`sent`, `dropped`, `failed_attempts`,
  `queued`, `last_error`, `healthy`). Expose the stats on the emulator's own health endpoint:
  `healthz_route(sink=sink.stats)` from `mockyard_emulators.core.admin`.

## Admin API (`/__admin`)

All bodies are JSON. Errors: `{"error": "..."}` with 400 (not JSON), 404, 422 (invalid).

| Method and path | Request | Response |
|---|---|---|
| `POST /events` | one draft, a list, or `{"events": [...], "batch_id": "...", "exempt_keys": [...]}`; draft = `{source, kind, data?, entity?, state?, deleted?, correlation?}`; max 1000 | `{"seqs": [..]}` (+ `"seq"` for a single draft); all-or-nothing, consecutive seqs |
| `GET /events?after=0&limit=1000&wait=0` | `wait` seconds of long-poll (max 60) when nothing is newer than `after`; `limit` max 5000 | `{"events": [...], "last_seq": n, "epoch": e}` |
| `GET /entities?prefix=ghes/repos` | segment-wise prefix (`ghes/rep` does not match) | `{"entities": [{path, state, seq, epoch, updated}], "seq": s, "epoch": e}` sorted by path, consistent as of `seq` |
| `GET /entities/<path>` | | one record, or 404 |
| `GET /watermark` | | `{"journal": last_seq, "projected": seq or null}` (null: no projector in this process) |
| `POST /epoch` | | `{"epoch": new, "seq": seq of the bump event}` |
| `PUT /test` | `{"test": "id"}` or `{"test": null}` | `{"test": ..., "seq": ...}` |
| `POST /reconcile` | | config status (404 if no registry) |
| `GET /healthz` | | `{"ok": bool, "control": {seq, epoch, test, projector: {...}}}` |

Clients: `AdminClient(base_url)` (sync) and `AsyncAdminClient(base_url)` with the same methods:
`append`, `events`, `entities`, `entity`, `watermark`, `bump_epoch`, `set_test`, `reconcile`,
`healthz`. Both accept an httpx `transport` (e.g. `httpx.ASGITransport`) for in-process tests.

## The `state/` directory

```
state/
  .mockyard-state            sentinel; the projector refuses a non-empty dir without it
  .watermark                 "<seq>\n": last seq whose effects are all on disk (written last)
  events.jsonl               events of the current epoch, one JSON object per line
  config-status/ghes.yaml
  ghes/repos/acme/app/pulls/1.yaml
  bodies/<sha256>            string values over 64 KiB (UTF-8), stored once, raw
  history/epoch-<n>/         previous epochs, same layout (last 5 kept)
```

Entity YAML: the snapshot in insertion order, block style, multi-line strings as literal blocks
(`|`) where YAML allows it (a line with trailing spaces falls back to a quoted string), lines not
folded, written with the libyaml C emitter when available; then a trailing `meta:` with `seq`,
`epoch` and `updated` (the event's `ts`). Large strings appear as
`{body_ref: bodies/<sha256>, bytes: <n>}` in YAML and in `events.jsonl`; the admin API always has
the full value. Files are written to a dot-prefixed temp file in the same directory and renamed,
so a reader never sees a partial entity file; skip dot files when listing. Deleting an entity
removes its file and prunes directories left empty.

The tree is a deterministic function of the events: the same events give byte-identical trees
whatever the batching, debounce timing or transport. The projector adds no timestamps of its own.

## Transports

* **mount**: `control` runs a `Projector` fed by `journal.follow()` writing straight into a
  mounted directory (`ControlRuntime.create(state_dir=...)`).
* **sync**: on the host, `StateSync(AsyncAdminClient(url), Projector(dir))` follows
  `GET /events` (long-poll) and drives a local projector, resuming from the local `.watermark`.
  `catch_up()` projects what is there now; `run()` follows until cancelled.

If the journal behind a state directory restarted below its watermark (a new control pod with a
fresh journal), the projection is wiped (`history/` included) and rebuilt from the journal.

## Consistency

* **Admin API: strongly consistent.** The store is updated synchronously inside the journal
  append, so once `POST /events` (or an in-process `emit`) returns, `GET /entities` reflects it.
  Tests assert here.
* **Files: eventually consistent, with a watermark.** The projector flushes at most `debounce`
  (200 ms) after the first unflushed event, coalescing repeated updates of an entity into one
  write. Once `.watermark` (or `GET /watermark` `projected`) is `>= N`, every file reflects every
  event up to `N`. To read files consistently: take `last_seq` from the API (or a seq returned to
  you), wait until the watermark reaches it, then read. `Projector.wait_projected(seq, timeout)`
  does this in-process.
* **HTTP sinks** add their own lag (batching, retries) before an event has a seq; call
  `sink.flush()` in the emitting process when ordering against the API matters.
* `events.jsonl` is appended before entity files and the watermark; its last line may be
  incomplete while it is being written.
* A failed flush (disk full, a mount hiccup) is retried with the same events. The retry
  duplicates and loses nothing: each epoch's part of a batch advances `.watermark` once it is
  fully written, a part that fails cuts `events.jsonl` back to its size before the append, and
  a move into `history/` that was interrupted resumes into the existing `history/epoch-<n>/`.

## Epochs

`POST /epoch` (from the `yard` reset) records `control.epoch.bumped` with the new epoch; every
later event carries it. The store and the current `state/` tree start **empty** in the new
epoch; the previous tree (entities, `events.jsonl`, `bodies/`) moves to `history/epoch-<n>/`.
Entities are **not** carried over. The test id is independent of the epoch.

### Reset protocol

1. The `yard` fixture calls every component's `reset()`, then waits for quiescence.
2. It calls `POST /epoch`; the new epoch's store and tree are empty.
3. Each component then restores its seed state and **re-emits a snapshot for every baseline
   entity** (seeded repos, applications, accounts, loaded mocks) with an ordinary `emit`, so the
   new epoch's tree is complete on its own and never needs `history/` to be understood.
   (In practice: `reset()` restores the seed, and a `publish_baseline()` step, called after the
   bump, emits the snapshots; the fixture waits for the sinks to flush before the test starts.)

## Redaction

Applied when an event is appended (and in `HttpEventSink` before sending), to `data` and `state`,
on a copy (the caller's objects are never mutated or retained):

* A mapping value is replaced with `"<redacted>"` when its key, compared case-insensitively, is
  one of `authorization`, `proxy-authorization`, `cookie`, `set-cookie`, `x-api-key`,
  `api_key`, `apikey`, `x-hub-signature`, `x-hub-signature-256`, `token`, `password`, `secret`,
  `private_key`, or (with `-` treated as `_`) ends in `_token`, `_password`, `_secret`,
  `_private_key`, `_api_key`. `null` and `""`
  are kept so absence stays visible.
* What says which kind of credential it was is kept, the credential is not: an
  `authorization` / `proxy-authorization` value with a known scheme becomes `Bearer
  <redacted>` (also `Basic`, `token`, `Digest`, ...; an unknown scheme is dropped), a `cookie` /
  `set-cookie` value keeps its cookie names (`sid=<redacted>; theme=<redacted>`), anything else
  becomes `"<redacted>"`. A value already in one of these forms is kept as it is.
* Exempt key names are never redacted by key (same normalization). Default: `next_page_token`,
  `page_token`, `next_token`, `continuation_token`, `sync_token`; extend with
  `Redactor(exempt_keys=...)` or a sink's `exempt_keys=`. Registered secrets are still scrubbed
  inside exempt values.
* Header lists of `[name, value]` pairs get the value redacted for the same names.
* Literal secrets registered with `register_secret` (at least 4 characters) are replaced inside
  every string value.

Event `source`, `kind`, `entity` and `correlation` are not redacted: never put secrets there.

## Config (`config/`)

`ConfigRegistry(config_dir, sink, component)`, one per process for its own sections:
`register(name, "ghes.yaml" | "spinnaker/templates/", loader)`.
`reconcile()` hashes each section (file bytes, or a directory's non-hidden files; a section
registered with `seed_tree=True`, the GHES seed folder, as the seed import reads it: hidden
names too, nothing under `.git`, each file with its executable bit, a symlink by its target),
calls the
loader for changed sections (all of them when `config/.generation` changes), and emits the entity
`config-status/<component>` (`state/config-status/<component>.yaml`): `{component, generation,
sections: {name: {status: applied|rejected, path, hash, error?, detail?}}}`. A loader rejects by raising; a returned mapping becomes `detail`. No file watching:
`POST /reconcile` or `registry.poll(interval)`.

## Running

```python
from mockyard_emulators.ghes.app import GhesEmulator, build_ghes_app
from mockyard_emulators.core.app import ControlRuntime, build_control_app, BackgroundServer, serve

runtime = ControlRuntime.create(journal_path=".mockyard/dev/journal.jsonl",
                                state_dir=".mockyard/dev/state",
                                config_dir=".mockyard/dev/config")
ghes = GhesEmulator(data_dir=".mockyard/dev/ghes", config_dir=".mockyard/dev/config",
                    sink=runtime.sink("ghes"))        # each emulator gets its own sink
app = build_control_app(runtime, mounts={"/ghes": build_ghes_app(ghes)})
serve(app, port=8080)                                 # or: with BackgroundServer(app) as srv: ...
```

In the pod, `control` runs `build_control_app` alone; the other containers build their own
Starlette app with an `HttpEventSink` pointing at `control`.

## Service capabilities (faults, call journal)

Design note (2026-11-19). Three CD tools written without knowledge of Mockyard wanted fault
injection between the tool and each dependency; only project mocks had it. The product wish:
custom mocks and the built-in emulators share one interface, so either has what the other has.

**Before** (what each side had):

| Capability | Project mocks (`MockHost`) | GHES emulator | Spinnaker emulator |
|---|---|---|---|
| Faults | delay (before handling, documented as "delays the response"), status with a Mockyard body; per mock, method, path | none | none |
| Call journal | in memory (`GET /__mocks/calls`, full records) + `mocks.call` entities; `mockyard mock calls` | `ghes.api.request` journal events (no bodies, no query endpoint) | none per request |
| Expectations / verify | yes | no | no |
| Reset | `POST /__mocks/reset`, component reset | `/__ghes/reset`, component reset | `/__spinnaker/reset`, component reset |
| State projection | `mocks/<name>/...` entities | `ghes/...` | `spinnaker/...` |
| Admin API | `/__mocks` | `/__ghes` | `/__spinnaker` |
| Clock / time scale | `delay_ms` only | injected timestamp clock, no scale | `timing.scale`, virtual clock |
| Proxy / capture | proxy mode, capture into recordings | no | no |
| Health | `/__mocks/healthz` | `/__ghes/healthz` | `/__spinnaker/healthz` |
| Native error shapes | Mockyard JSON only | GitHub JSON for real errors | Gate JSON for real errors |

**The interface** (`mockyard_emulators.core.service`, one module): a service is a name (a mock's,
`ghes`, `spinnaker`) with an admin prefix. It has

* fault **rules** (`Fault`, kept in a `FaultSet`): a matcher (method, path pattern with
  `{param}`, `*`, `**`; request headers by glob; `times` = the next N matching calls (then
  listed with `spent: true`, `SPENT` in `mockyard fault list`);
  `probability`) and effects applied in a fixed order around the real handling
  (`run_fault`), after the request has been read in full: `delay_ms` (before handling; a
  client that gives up meanwhile does not stop the handling), `reset` (connection reset,
  nothing handled),
  `status` (answer this instead, or with `handled: true` after the real handler ran),
  `delay_after_ms` (handled, answer late), `drop` (handled, connection closed without an
  answer), `slow_body_ms` (the body trickles out). The newest matching rule applies; a rule
  with the same matcher replaces the old one. Reset clears them.
* a **native error renderer** (`NativeErrors`: `presets` plus `(status, preset, scope) ->
  (status, headers, body)`): what an injected status looks like when the fault gives no
  `body`. GHES and Gate supply theirs (`ghes/faults.py`, `spinnaker/faults.py`); a project mock
  may supply one with `@mock.fault_response(presets=...)`; the default is Mockyard's JSON.
* a **call journal**: every call as `{id, seq, service, scheme, request: {method, host, path,
  query, url, headers, body}, response: {status, headers, body}, matched_by, duration_ms, at,
  fault?, error?, tls?, via_proxy?}` (`scheme` `http` or `https`; `tls {sni, version}` for a
  call that came over a serve HTTPS listener, `via_proxy: true` for one through the serve
  proxy port, docs/tls.md; credentials redacted, bodies up to 64 KiB; the status is `response.status`, 0 for
  a reset or dropped call). `error` says what the client did not get: a reset or drop, and, on
  the emulators only, a client that disconnected before the answer was sent (the handler's
  status is kept) or before the request was complete. The mock host records the answer it
  sent without noticing a client that gave up: a call whose client timed out during
  `delay_after_ms` is recorded with the handler's status, `error: null` and the full
  `duration_ms`. Emulators keep the newest 500 in memory (`ServiceLayer`); the mock host keeps
  its own, richer records (`matched_by`, suggestions), in the same shape.
* the **admin endpoints**, the same shape everywhere: `PUT <prefix>/faults` (one rule),
  `GET <prefix>/faults`, `DELETE <prefix>/faults[?mock=]`, `GET|DELETE <prefix>/faults/<id>`,
  `GET <prefix>/calls?method=&path=&status=&after=`. Prefixes: `/__mocks` (rules name `mock`),
  `/__ghes`, `/__spinnaker`.
* the **test-side API**: `FaultsClient` returning `InjectedFault` (a dict with `id`, matcher,
  effects, `hits`; `.clear()`, `.refresh()`, a context manager) from `yard.ghes.fault(...)`,
  `yard.spinnaker.fault(...)` and `mocks.service(name).fault(...)` alike; `.calls(...)` on
  `yard.ghes` and `yard.spinnaker` (mocks: `service(name).requests()`).
* the **CLI**: `mockyard fault add|list|clear <service>` and `mockyard calls <service>`; the
  service is found through `--control` (default `$MOCKYARD_CONTROL_URL` or `127.0.0.1:7300`,
  `serve all`), at `--url`, or in the environment of `-f <topology>` through a port-forward
  opened for the command (also when no control answers and `./mockyard.yaml` exists).
  `calls` filters with `--method`, `--path`, `--status` and `--after <seq>`, and adds:
  * `--expect N`: exit 0 iff exactly N calls match, else 1 with the calls and `expected N,
    got M`; `--expect-none` is `--expect 0`. Without either, `calls` exits 0 (unless `--wait`
    found nothing).
  * `--wait SECONDS`: with `--expect N`, return as soon as N match (fail at the timeout);
    without it, as soon as one matches (exit 1 if none); with `--expect-none`, watch that long
    and fail as soon as one appears. It long-polls control's journal (`GET
    /__admin/events?wait=`): a journalled call wakes it at once; services that do not journal
    each call (spinnaker) are re-read at least every 0.5 s; with a bare `--url` (no control)
    it re-reads every 0.2 s.
  * `--since MARK` (mocks only; not with `--after`): the calls journalled after `mockyard mark`
    printed MARK, read from the journal (`mocks.call` events, the same records `mockyard mock
    calls --from-state` reads), so across resets and restarts of serve, as far back as the
    journal goes. `--after` uses the service's own `seq`, which starts again at 1 when serve
    restarts (a cursor above every current seq gets a warning on stderr). The emulators keep
    calls in memory only: `--since` on them is an error.
  * with `--expect-none` on a mock, a failed TLS handshake for one of its hostnames counts
    too (exit 1, one line per failure with its reason): the application tried to call it over
    HTTPS and never reached HTTP, usually because it does not trust the environment CA
    (docs/tls.md). The window is the one the calls come from: after the `--since` mark
    (`mocks.tls.handshake_failed` journal events), else since the last reset (the host's
    memory, as for calls); `--after` does not narrow it, since a failed handshake has no seq.
    One-line output marks calls that came over TLS with `https` at the end.
  * exit 2 for bad input: an unknown service (the error names the mocks that run), or
    `--since` on an emulator. An empty result names the filters and cursor that matched
    nothing; only an unfiltered one points at resets.

  `mockyard mark [--control URL | -f topology] [--json]` prints the journal's seq now, after
  flushing every component's event sink (`POST /__admin/flush`), so a call answered before
  the mark is never counted after it (`calls --since` flushes too). Checking from a shell:

  ```sh
  M=$(mockyard mark)
  ./run-the-flow                                    # the application calls the pager mock
  mockyard calls pager --since $M --method POST --path /v1/pages --wait 5 --expect 1
  mockyard calls pager --since $M --path /v1/escalations --wait 2 --expect-none
  ```

Where it sits: each emulator runs every HTTP request through its `ServiceLayer`
(`GhesEmulator.app`, `SpinnakerEmulator.__call__`: one call each); the mock host applies the
same rules inside its dispatch so that faulted calls keep their mock records. So it works in
every way the services run (`serve all`, the pod, standalone, in-process). Connection effects
(`reset`, `drop`) close the socket under uvicorn (RST via `SO_LINGER 0`, or a plain close);
in-process (httpx's ASGI transport, Starlette's TestClient) the client gets the exception it
would get on a socket (`ReadError`, `RemoteProtocolError`). Injected faults are journaled as
`<service>.fault.injected` events by the emulators (mock calls carry `fault` in their record).

**Cluster level** (not part of this module): `mockyard cluster <key> pause|resume` and
`yard.cluster(key).unreachable()` pause the cluster's node container (docs/testing.md).

**Left for later**, ranked by value for the effort:

1. **Expectations and `verify` for emulators** ("Gate is triggered exactly once with these
   parameters"). Today: assert on `calls()`. Would take: `RequestPattern` from the mocks
   package moved to the shared module and an `expect`/`verify` pair on `ServiceLayer`.
2. **Time scale beyond Spinnaker** (Rollouts pauses, GHES token expiry). A clock interface
   (`spinnaker/clock.py`) exists; GHES takes a timestamp clock but no scale; Rollouts would
   need controller flags. Its own design (report gap 3).
3. **A per-request `spinnaker.api.request` journal event** like GHES's: one emit in
   `ServiceLayer`, but Gate pollers would multiply the journal's volume; the in-memory call
   journal answers the question without that.
4. **Test id on emulator call records** (mocks have it): `ServiceLayer` would need
   `set_test`, which the component protocol already calls.
5. **Faults on outbound calls** (GHES webhooks, Echo, Spinnaker webhook stages): put a fault
   on the receiving mock instead, which already covers it.
6. **Proxy/capture for emulators**: recording real Gate or GHES into the emulator is not
   meaningful; a proxy mock in front of an emulator already works.
7. **TLS failures, DNS failures, half-open connections**: below HTTP; need network-level
   tooling (a cluster's NetworkPolicy, or `pause`).
