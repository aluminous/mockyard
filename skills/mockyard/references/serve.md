# Processes (`mockyard serve`)

The hub runs as **one Pod with one container per process**, sharing `localhost`: `control`
(journal, store, projector into the mounted `state/`, admin API, config reconcile poll,
reset orchestration), `ghes`, `mocks` and `spinnaker`. Emulators never touch the
journal directly: they report through an `HttpEventSink` to control (`docs/runtime.md`).
The same code runs as **one local process** (`mockyard serve all`) with in-process sinks, for
development and for the `yard` fixture's local backend (`docs/testing.md`).

```
        +----------- Pod (or: mockyard serve all, one process) -------------+
        | control :7300   journal (pod-local)  -> projector -> state/  (mount) |
        |    ^  /__admin/events (HttpEventSink)        reset, test, reconcile  |
        |    |                                              |  /__component/*  |
        | ghes :7301  <-------------------------------------+                  |
        | mocks :7302 <-------------------------------------+                  |
        | spinnaker :7303 <---------------------------------+                  |
        +----------------------------------------------------------------------+
```

Code: `src/mockyard/serve/` (`components.py` registry, `endpoint.py` component side,
`control.py` control side, `supervisor.py` process lifecycle, `tls.py` HTTPS listeners,
`cli.py`).
`python -m mockyard.serve ...` is the same as `mockyard serve ...`.

## Commands

| Command | Default port | Required |
|---|---|---|
| `mockyard serve control --state <dir> --config <dir> [--journal <file>] [--expect ghes,mocks] [--settle 0.05]` | 7300 | |
| `mockyard serve ghes --config <dir> --data <dir> --control <url>` | 7301 | `config/ghes.yaml` |
| `mockyard serve mocks --dir <mocks> --control <url> [--reload-interval 1.0]` | 7302 | |
| `mockyard serve spinnaker --config <dir> --control <url>` | 7303 | `config/spinnaker/` |
| `mockyard serve all --config <dir> --state <dir> [--mocks <dir>] [--data <dir>] [--port-base 7300] [--single-port] [--components ghes,mocks,spinnaker] [--ca-dir <dir>] [--proxy-port 7399]` | 7300.., proxy 7399 | |
| `mockyard serve env [--control <url> \| --endpoints-file <f> \| --url <mock run>] [--java] [--json]` / `mockyard serve exec [same] -- <cmd>` | | a running `serve all` or `mock run` |

Common flags: `--port` (`0`: a free port), `--host` (default `127.0.0.1`; **`0.0.0.0` in a
Pod**), `--config-poll` (seconds, default 1; `0` disables the poll), `--endpoints-file
<path>` (JSON with the actual URLs, written once listening; how tests and scripts find
ports), `-v`. Components also take `--control` (default `http://127.0.0.1:7300`),
`--advertise-url` (what control uses to reach them; default `http://127.0.0.1:<port>`),
`--drain-timeout` (on SIGTERM, seconds to keep delivering queued events; default 5).
`serve all`: `--port-base 0` picks free ports, `--data` defaults to `<state>/../data`, the
journal to `<data>/journal.jsonl`; components whose inputs are missing (GHES without
`config/ghes.yaml`, Spinnaker without `config/spinnaker/`) are skipped with a log line unless
named in `--components`.
`--single-port` serves everything on `--port-base`: `/__admin` and `/healthz` go to control,
`/__component/<name>/` to that component, then a `Host` header a component claims (GHES:
`ghes` and the enterprise hostname; mocks: their `hostnames`; Spinnaker: `spinnaker`, `gate`),
then path prefixes (`/api/v3`, `/__ghes`, `/raw/` -> GHES; `/__mocks`, `/_/` -> mocks;
`/__spinnaker` -> Spinnaker), then GHES (git paths), or the only component when there is one.

**HTTPS.** Every component also listens with TLS on its HTTP port plus 100 (7401 ghes, 7402
mocks, 7403 spinnaker; with `--port-base 0` or `--port 0`, a free port), serving the same app;
control stays HTTP only. `--single-port` gets an HTTPS twin on `--port-base` + 100. A component
takes `--https-port` to choose its port. The certificates come from one environment CA:
created in `<data>/ca/` (`serve all`; `<data>/../ca/` for `serve <component>`) and reused on
every start, or the CA in `--ca-dir <dir>` (`ca.pem` + `ca-key.pem`, checked at start; bad
input exits 2 with the reason). A leaf is minted for whatever name a client sends as SNI.
The endpoints file gains `https` (component -> URL), `ca`, `ca_bundle` and `ca_fingerprint`.
A failed handshake is logged (`TLS handshake failed`, with `sni` and `reason`) and journalled.
Everything about certificates and trust: [tls.md](tls.md).

**The proxy port** (`serve all` only; `--port-base` + 99, 7399; `--proxy-port`; `proxy` in the
endpoints file and in `GET /__admin/info`'s `tls`): an HTTP proxy that forwards nothing. An
application on this machine started with `mockyard serve exec -- <cmd>` sends every call there:
a `CONNECT host:443` tunnel gets a TLS handshake with a leaf for `host` (`CONNECT host:80`
stays plain), a plain proxy request (`GET http://host/path`) is answered as is, and the
request goes to the component that claims `host` (GHES by `ghes` and its enterprise
hostname, Spinnaker by `spinnaker` and `gate`), else to mocks, where a name no mock claims
gets the 501 with its hint. Records carry `via_proxy: true`; a failed handshake in a tunnel is
journalled under the component that owns the CONNECT target.

**`mockyard serve env` / `mockyard serve exec -- <cmd>`**: the variables an application needs
to use the proxy and trust the CA (printed, or set for one command, which then replaces the
`mockyard` process). They find the serve through `--control` (default
`$MOCKYARD_CONTROL_URL` or `http://127.0.0.1:7300`), `--endpoints-file`, or `--url <mock run
URL>`; exit 3 with a hint when nothing answers. `--java` adds `JAVA_TOOL_OPTIONS`. Details and
the variable list: [tls.md](tls.md#serve-exec-and-serve-env).

Exit codes: 0 after a clean shutdown, 2 for bad input (missing `--config`, unknown component).

The config folder is read as it is: a GHES repository with `source:` needs its generated
bundle `ghes/source-bundles/<owner>/<name>.bundle` in it, which only Mockyard's config
preparation writes (docs/ghes.md, "Seeding from a source repository"). Serve a folder written
by `mockyard config export -f <topology> -o <folder>`; with the consumer's own folder GHES
rejects the config with a message naming that command.

## Lifecycle

Each process binds its sockets first (HTTP and HTTPS), starts its runtime/component (GHES
seeds from config), starts uvicorn (one server per port, signal handling owned by the
supervisor; an HTTPS port's protocol class starts TLS itself, serve/tls.py), writes the
endpoints file and registers with control. On **SIGTERM/SIGINT** it stops accepting, waits for
in-flight requests (2 s), stops the component, closes the sink (delivering what is queued for
up to `--drain-timeout`), and for control stops the projector after a final flush, so
`state/.watermark` equals the journal on disk. Logs are one JSON object per line on stderr:
`{"ts", "level", "process", "logger", "msg", ...extra}`.

A component may start **before control**: its sink buffers (bounded, oldest dropped and counted)
and retries with backoff; everything is delivered in order once control answers. Until then its
`/healthz` says `ok: false` with the backlog in `sink`. Registration retries the same way and
repeats every 5 s, so a restarted control relearns its components.

## Component registry

`mockyard.serve.components.COMPONENTS` maps a name to a `ComponentSpec`:

| Field | Meaning |
|---|---|
| `name` | also the journal `source` and the `/__component/<name>` prefix |
| `port_offset` | default port = `--port-base` (7300) + offset; control is 0 |
| `build(ctx) -> Component` | `ComponentContext(name, sink, data_dir, config_dir, mocks_dir, test_id, config_poll, options)` |
| `config_sections` | paths under `config/` it owns (it registers them in its own `ConfigRegistry`) |
| `health_path` | its native health endpoint (`/__ghes/healthz`, `/__mocks/healthz`, `/__spinnaker/healthz`) |
| `hostnames` | static Host names (the instance adds dynamic ones: `Component.hostnames()`) |
| `needs` | inputs it cannot run without (`config`, `data`, `mocks`) |
| `path_prefixes`, `default_route` | single-port routing |

A `Component` has `app` (ASGI), `ctx`, and `start`, `stop`, `reset` (seed state, old epoch),
`publish_baseline` (snapshots of every baseline entity, new epoch), `reconcile`, `set_test`,
`health`, `hostnames`. Registry order is the reset/baseline order (control resets Spinnaker
first). Another emulator is one entry plus its `Component` class (Spinnaker's:
`mockyard_emulators.spinnaker.component.SpinnakerComponent`; the contract:
`mockyard_emulators.core.component`).

## Endpoints

Every component process serves, in front of its own app:

| Method and path | Does |
|---|---|
| `GET /healthz` (= `GET /__component/<name>/healthz`) | `{ok, component, version, sink: {sent, queued, dropped, failed_attempts, last_error, healthy}, <name>: {...}}` |
| `POST /__component/<name>/reset` | restore the seed state, then flush the sink |
| `POST /__component/<name>/baseline` | emit the baseline entities, then flush |
| `POST /__component/<name>/reconcile` | apply changed config sections now (on the component's own port, e.g. `serve all`'s port base + 3 for spinnaker; on control's port use `POST /__admin/reconcile`, which asks every component) |
| `PUT /__component/<name>/test` | `{"test": id or null}` (mocks records carry it) |
| `POST /__component/<name>/flush` | `{"flushed": bool}` once the sink is empty |
| `GET /__component/<name>/info` | name, version, hostnames |

Control serves the runtime admin API (`docs/runtime.md`) under `/__admin`, with these
additions and overrides:

| Method and path | Does |
|---|---|
| `POST /components` | `{name, url, version}` register (idempotent; the heartbeat) |
| `GET /components`, `DELETE /components/<name>` | list, forget |
| `GET /info` | version, mode, `state_dir`, `config_dir`, journal, epoch, seq, test, components |
| `GET /healthz` (also `/healthz`) | `{ok, control, components: {name: health}, missing}`; `ok` needs every `--expect`ed component registered and healthy |
| `POST /reset` | `{timeout?, settle?}` -> `{epoch, seq, bump_seq, components, timings_ms, quiet}`; 502 `{error, phase, failed: {name: message}, epoch}` |
| `PUT /test` | journal test id, then every component; 502 names components that missed it |
| `POST /reconcile` | `{control, components: {name: status}, failed}` |
| `POST /flush` | flush every component's sink; `{seq, epoch, failed}` |

## Reset sequence

`POST /__admin/reset` (one at a time; concurrent calls queue behind a lock):

1. **reset**: each registered component, `spinnaker` first (cancel executions, delete what they
   applied, wait until it is gone), then registry order (`ghes`, `mocks`): GHES back to
   the seeded repositories (same SHAs, ids, counters; App webhooks back to config; queued
   deliveries dropped), mocks: expectations, calls, faults and test-registered mocks cleared,
   mock state reset. Each flushes its sink before answering, so its old-epoch events (`ghes.reset`,
   `mocks.reset`, removed expectations) are in the journal. Per-call timeout 30 s.
2. **quiesce**: wait until the journal is unchanged for `settle` (50 ms; at most 5 s, else
   `quiet: false`).
3. **epoch**: `control.epoch.bumped`; the new tree is empty, the old one is in `history/`.
4. **baseline**: each component in registry order emits snapshots of its baseline entities (GHES:
   `config-status/ghes` and every repository; mocks: `mocks/<name>/status`), flushed.
5. **settle** again, then the projector is flushed at once (no debounce wait) up to the
   journal's `seq`.
6. answer `{epoch, seq, ...}`: once you have it, the admin API and `state/` both show exactly
   the new baseline.

A component that fails or times out in step 1 aborts before the bump (the epoch is unchanged);
in step 4 the epoch is already bumped. Either way the 502 lists every failed component with its
message (`slow: reset timed out after 30s`, `broken: reset answered 500: ...`). A component in
`--expect` that never registered fails the reset at once (`phase: registration`). Measured
locally (fixture GHES config, 4 repositories, one mock): 0.2-0.3 s end to end, most of it the
two 50 ms settle waits and the GHES reset (deleting the live repositories and copying back
each seeded repository's skeleton; docs/ghes.md, "Reset protocol").

## Config reconcile

No file notifications (they do not cross a mount into a Pod). Each process runs its own
`ConfigRegistry` for its own sections and polls `config/.generation` plus content hashes every
`--config-poll` seconds; `POST /__admin/reconcile` asks control and every component at once.
Each reports `config-status/<component>` (GHES: sections `ghes` = `ghes.yaml`, `ghes-seeds` =
`ghes/`; a change re-seeds and re-emits the repositories). Mocks reload by their own poll of the
mocks directory (`--reload-interval`); their reconcile is a forced `reload_all`.

## In the cluster

One Deployment (replicas 1), one Pod, containers from the same image:

```yaml
containers:
  - name: control
    args: [mockyard, serve, control, --host, 0.0.0.0, --port, "7300",
           --state, /mockyard/share/state, --config, /mockyard/share/config,
           --journal, /var/lib/mockyard/journal.jsonl, --expect, "ghes,mocks"]
    readinessProbe: {httpGet: {path: /healthz, port: 7300}}
  - name: ghes
    args: [mockyard, serve, ghes, --host, 0.0.0.0, --port, "7301",
           --config, /mockyard/share/config, --data, /var/lib/mockyard/ghes,
           --control, http://127.0.0.1:7300]
    readinessProbe: {httpGet: {path: /healthz, port: 7301}}
  - name: mocks
    args: [mockyard, serve, mocks, --host, 0.0.0.0, --port, "7302",
           --dir, /mockyard/mocks, --control, http://127.0.0.1:7300]
    readinessProbe: {httpGet: {path: /healthz, port: 7302}}
volumes: share (host mount: config/ and state/), mocks (host mount of the consumer's mocks/),
         data (emptyDir: journal, bare repositories; pod-local on purpose)
```

* Container start order does not matter (sinks buffer, registration retries); control's
  readiness turns true once every `--expect`ed component registered and is healthy.
* `terminationGracePeriodSeconds` >= 10 covers the drain (2 s requests + 5 s sink) and the final
  projection.
* Services: control 7300 (admin API, used by the `yard` fixture through a port-forward or
  NodePort), ghes 7301 (REST and git; give it the enterprise hostname as a DNS alias), mocks 7302
  (every mock hostname as an alias of this Service, so applications reach mocks by name).
* The `yard` cluster backend attaches to control and reads component URLs from `GET
  /__admin/info`, replacing in-pod URLs with its port-forwards (see `docs/testing.md`).
