# Project mocks (`mockyard.mocks`)

A **project mock** stands in for an internal HTTP service the application under test calls. It
lives in the consumer's repository, is validated without a cluster (`mockyard mock check`), and
is served by the `mocks` container of the hub pod (or locally by `mockyard mock run`), which
records every call into the journal. A mock starts from recordings of the real service
(`new --proxy`, `capture`), from its API description (`new --openapi`, `from-spec`), or from the
application's call sites and the service's source (`scan`).

Workflow guide for agents and developers: [`workflows/add-a-mock.md`](workflows/add-a-mock.md).
Complete example: `examples/mocks/` (Mockyard repository: `examples/mocks/`) (application `app/`, upstream source
`scanner-service/`, mock `mocks/scanner/`).

The CLI is `mockyard mock <command>`; `python -m mockyard.mocks <command>` is the same thing.

## Folder layout

```
mocks/scanner/
  mock.yaml        name, hostnames, provenance (required)
  mock.py          exports `mock = Mock("scanner")` or `app` (any ASGI app)
  stubs.yaml       optional static stubs
  test_mock.py     self-tests, run by `mockyard mock check`
  recordings.yaml  optional real responses captured through the proxy (`mock capture`)
  helpers.py ...   optional local modules, imported relatively: `from .helpers import x`
  openapi.yaml     optional API description (path given in mock.yaml)
```

`mock.py` may be omitted when `stubs.yaml`, `proxy` or `spec_fallback` covers everything. Each mock is imported
as its own package (`_mockyard_mock_<name>_<n>`), so two mocks can both have `helpers.py`;
**absolute** imports of local files (`import helpers`) fail with a hint to use the relative form.
Bytecode is neither read nor written (no `__pycache__` in your repo, no stale code on reload).

## `mock.py`: the `Mock` helper

```python
from mockyard.mocks import Mock
from .samples import FINDINGS            # local helper module

mock = Mock("scanner", state={"scans": {}})

@mock.post("/v1/scans")                  # also .get .put .patch .delete, .route(path, methods)
async def create_scan(request):          # starlette Request; sync or async
    body = await request.json()
    scan_id = mock.state.next_id("scan") # "scan-1", "scan-2", ... (a string)
    mock.state["scans"][scan_id] = {"id": scan_id, "status": "queued"}
    return {"scanId": scan_id}, 202

@mock.get("/v1/scans/{scan_id}")         # path params by name; {n:int} converters work
def get_scan(request, scan_id: str):
    return mock.state["scans"].get(scan_id) or mock.not_found(f"scan {scan_id} not found")
```

| Handler returns | Response |
|---|---|
| `dict` / `list` | JSON, 200 |
| `(body, status)` / `(body, status, headers)` | body converted as in this table, with that status |
| `str` / `bytes` | `text/plain` / raw bytes |
| `None` | 204 |
| a Starlette `Response` | as is |
| `mock.not_found(detail)` / `mock.error(status, detail)` | JSON `{"error": detail}` (a dict/list detail is sent as is) |
| `mock.unhandled(detail=None, otherwise=None, **info)` | the handler declines: the host goes on as if it had not matched (below) |
| `mock.derived(body, status=200, source=...)` | that body, noted as `derived` (built from another recording, not recorded) in the call record |

* Handler arguments after `request` must be path parameters (or have defaults); a mismatch is
  an error at import time. A route defined twice is an error.
* **State** (`mock.state`) is per mock: a mapping whose missing keys read as a new empty dict.
  `mock.reset()` restores a deep copy of the initial `state=` and restarts `next_id` counters.
* **Ids**: `mock.state.next_id(prefix="", start=1)` returns a **string**, one counter per
  prefix: `next_id()` gives `"1"`, `"2"`, ...; `next_id("scan")` gives `"scan-1"`, ...;
  `next_id(start=100001)` gives `"100001"`, `"100002"`, ... (`start` counts from the first call
  of that prefix). For the service's own format: `f"shp-{mock.state.next_id(start=100001)}"`;
  for arithmetic: `int(mock.state.next_id())`.
  The host resets a mock on `reset()` and starts it fresh on reload. Never use module globals
  for state: a reset clears only `mock.state` (and the `next_id` counters), so a module-level
  global in `mock.py` keeps its value across resets, into the next test, until a reload.
* Sync handlers run on the event loop: keep them tiny, never sleep or do I/O (use `delay_ms`
  faults or expectations for latency).
* `mock.test_client()` returns a sync Starlette `TestClient` calling the mock in-process: the
  httpx API, built on `httpx2`, so its errors are `httpx2.HTTPError`, not `httpx.HTTPError`.
* **Declining a call** (`return mock.unhandled(...)`): for a value or query the handler does
  not know. The host then tries a stub, then the proxy while `mock.yaml` has `proxy:` (the
  call is forwarded and recorded, so recording continues after you wrote the handler), then
  the `otherwise=` answer if given (any handler return value, e.g. the service's recorded
  404), then `spec_fallback`, and else answers **501** with `{"error": "mockyard: mock
  '<name>': <detail>", ...info, "hint", "call"}` and records the call as unmatched (`mock calls
  <name> --unmatched`). The call record names the declining route as `declined_by`. Outside a
  host (`test_client()`) the answer is `otherwise` or that 501. The handlers `capture`
  generates decline every value they did not record.
* A plain ASGI `app` works too. If it has a Starlette-style `routes` list (Starlette, FastAPI),
  unmatched detection and coverage work; otherwise every call goes to it (`opaque`). A module
  level `reset()` function is called on host reset.

## `mock.yaml`

```yaml
name: scanner                    # DNS label; always one of the hostnames
hostnames: [scanner.corp.test]   # extra Host header values this mock answers, on HTTP and
                                 #   HTTPS; `host:port` also opens that port, `https://host:port`
                                 #   a TLS port (below)
description: Internal code scanner.
client_calls:                    # every call the application makes (provenance + coverage)
  - method: POST
    path: /v1/scans              # templates: /v1/scans/{id}
    source: app/scan_client.py:19   # file:line relative to the application's root,
    note: start_scan             #   or `recorded` (observed by `mock capture`); note optional
  - {method: PUT, path: /__scenario, source: test}   # a test lever: only tests call it
upstream:                        # the real service's source the mock was derived from
  repo: scanner-service          # relative to the upstream root (below)
  paths:
    - path: scanner/routes.py
      sha256: 7086f6...          # written by `mockyard mock stamp scanner`
openapi: openapi.yaml            # optional API description, relative to the mock folder; or:
# openapi:
#   path: openapi.yaml           #   the copy in the mock folder
#   source: ../scanner-service/openapi.yaml   # where it came from (relative to the upstream root)
#   sha256: 95e7d2...            #   of `source` (else of `path`), written by `mock stamp`
spec_fallback: false             # optional: answer unmatched calls from the API description
proxy: https://real.internal     # optional: pass-through proxy for unmocked calls
```

**Ports.** Mocks answer on port 80. A client that calls `http://prometheus-operated.monitoring.svc:9090`
needs the port claimed: `hostnames: [prometheus-operated.monitoring.svc:9090]`. In a cluster the
mocks Service (hub, and the target alias when exposed) then also has port 9090; `serve all`
listens on 9090 too, where a call whose Host no mock claims (`localhost:9090`) goes to the mock
that claimed the port. Dispatch is still by hostname, so the port opens for every mock hostname.
An unclaimed port times out in a cluster (kube-proxy drops it; nothing answers): `mockyard
topology check` reports a setup manifest that calls a mock hostname on an unclaimed port.

**HTTPS.** Every claimed hostname also answers HTTPS, with nothing written: `serve` serves the
mocks app on a TLS port too (locally 7402, `mock run`: `--port` + 100), with a certificate for
whatever name the client sends (claimed or not: an unclaimed name gets the 501 over TLS). The
application trusts the environment CA (`ca.pem`; [tls.md](tls.md)). A non-standard TLS port is
the one place a scheme is written: `hostnames: ['https://billing.corp.test:8443']` opens 8443
with TLS under `serve all` (the cluster's Services get it in a later phase). `host:443` and
`https://host:80` are errors (the hostname alone already answers both), and one port cannot be
claimed as both plain and TLS. A client that rejects the certificate never reaches HTTP: the
host records the failed handshake under the mock that claims the name (`mocks.tls.
handshake_failed`, entity `mocks/<name>/tls_failures/<n>`, also in `GET /__mocks/calls` as
`tls_failures`), and `mockyard calls <name> --expect-none` fails on it.

Unknown keys are errors. A **test lever** is a route your tests call to steer the mock (switch a
scenario, seed data), never the application: list it with `source: test`. It then counts as used
(no `unused_route`) and has no call site to look for; `mock capture` leaves it alone.
**Provenance** is any of `upstream` source files, an `openapi`
description, or a `recordings.yaml`; `check` warns `no_provenance` only when a mock has none. The **upstream root** is the parent of the mocks directory (the
application's root, where the dependency is usually checked out next to it as `../<repo>`),
overridable with `--upstream-root` or `MOCKYARD_UPSTREAM_ROOT`.

## `stubs.yaml`

```yaml
stubs:
  - method: GET                 # optional (any method when omitted)
    path: /healthz              # exact, or with {param} segments; query string ignored
    headers: {X-Tenant: t1}     # optional, exact equality (names case-insensitive)
    json_paths: {$.kind: full}  # optional, compared as strings (see JSON paths)
    response:
      status: 200               # default 200
      json: {status: ok}        # or body: "text"; json adds Content-Type: application/json
      headers: {X-Thing: "1"}
      delay_ms: 0
```

Stubs are matched in file order, after Python handlers.

## Self-tests (`test_mock.py`)

Plain functions named `test_*` taking `mock` (the `Mock`) and/or `client` (sync httpx client
calling the mock in-process). State is reset before each test. They need no imports of
`mock.py`; `mockyard mock check` runs them in-process. `client` reaches the mock as the host
serves it, in the [dispatch order](#mockhost) without the proxy: handlers in `mock.py`, then
`stubs.yaml`, then the spec fallback, else the 501; so a test of a stubbed route (a health
check, a create answered by a stub) works. A handler that raises gives the test a 500, and
the failure names the exception.

To run them under the application's own pytest too (otherwise pytest collects them and fails
on the unknown `client` fixture, or on two `test_mock.py` files), add to the root `conftest.py`:
`pytest_plugins = ["mockyard.mocks.pytest_plugin"]`. It imports each `test_mock.py` inside its
mock's package and provides the same fixtures to those modules only (they take precedence over
a `client` or `mock` fixture of the project's own conftest). Alternatively pass
`--ignore=mocks`.

## `MockHost`

```python
from mockyard.mocks import MockHost
host = MockHost("mocks", sink=runtime.sink("mocks"), test_id=lambda: runtime.journal.test,
                proxy_transport=None)        # httpx.AsyncBaseTransport, for tests
app = host                                   # an ASGI app
host.start_polling(1.0)                      # optional hot reload by content hash
```

**Dispatch.** The mock is chosen by `Host` (port ignored, case-insensitive), or by the path
prefix `/_/<name>/...` (stripped before matching). An application on this machine reaches a
mock by its real URL (`https://api.vendor.com/...`) when it runs under `mockyard serve exec`
(the proxy port sets `Host` and SNI for it; docs/tls.md); the `/_/<name>` prefix is for
clients that cannot use a proxy. Then, first match wins:

1. expectation (newest first; a `"response": "passthrough"` expectation only counts the call
and lets 2-6 answer it), 2. handler, 3. stub, 4. proxy, 5. spec (`spec_fallback`), 6. none.

A handler that returns `mock.unhandled()` declines: the call goes on to 3-6, with its
`otherwise=` answer (if any) after the proxy.

Unmatched calls get **501** with JSON naming the mock, method, path and how to add the route,
and are kept with a ready-to-paste handler skeleton and `stubs.yaml` entry. When the mock has an
API description that documents the call, both are built from it (route template from the spec,
response from its example or synthesised from its schema) and `suggestion.from_spec` names the
operation and whether the body is an `example` or from the `schema`. A call to a hostname
no mock claims is recorded under the pseudo-mock `_unclaimed` and answered the same way. A
mock that failed to load and has no working version answers **503** with the load error. A
handler exception answers **500** with the exception and `mock.py:<line>`.

**Records** (control API and journal): `id` (`<mock>-<n>`), `seq`, `mock`, `n`,
`scheme` (`http` or `https`), `request {method, host, path, query, url, headers, body}`,
`response {status, headers, body}`, `tls {sni, version}` (calls over TLS), `via_proxy: true`
(calls through the serve proxy port), `matched_by` (`expectation|handler|stub|proxy|spec|none`: what answered), `route`,
`expectation` (the id of the expectation that answered, else of the newest passthrough one that
matched),
`duration_ms`, `test`, `at` (UTC, ISO-8601), and when relevant `target` (the proxy base URL of a
proxied call), `synthesised {spec, operation, operation_id, source}` (a `spec` answer),
`fault`, `error`, `suggestion {handler, stub, stub_yaml, files, from_spec?}`.
Bodies are JSON when they parse, else text.

**Redaction.** Credentials are recognised by name, with the journal's rule: `authorization`,
`proxy-authorization`, `cookie`, `set-cookie`, `x-api-key`, `api_key`, `apikey`,
`x-hub-signature(-256)`, `token`, `password`, `secret`, `private_key`, and any name ending in
`_token`, `_password`, `_secret`, `_private_key` or `_api_key` (case-insensitive, `-` and `_`
alike; pagination names such as `next_page_token` are exempt). What is redacted where:

* **Headers and query parameters**, everywhere (control API, `yard.mocks`, journal, `state/`,
  failure artifacts, `recordings.yaml`): the value of each header and query parameter with
  such a name (`query`, and the query part of `url`), keeping what says which kind of
  credential it was but not the credential: the scheme of an authorization value
  (`Bearer <redacted>`, `Basic <redacted>`, `token <redacted>`; an unknown scheme is dropped),
  the cookie names (`sid=<redacted>; theme=<redacted>`), else `<redacted>`.
* **Request and response bodies**: the value under such a key, at any depth, in the journal
  and so in `state/`, failure artifacts and `capture --from-state`. The control API
  (`GET /__mocks/calls`, `yard.mocks...requests()`) returns bodies as received, so tests can
  assert on them, and `capture` reading a running host records them as received. A token
  inside a value under another key (`{"note": "token abc"}`) is never redacted.

A mock that checks for a credential's presence and scheme therefore replays recordings
faithfully. Recordings from before the scheme was kept hold a bare `<redacted>` and are
replayed as they are. A handler or stub that matches on a redacted value (`<redacted>` in a
body or query key `capture` generated) never matches a real request, although the replay
sends the same placeholder and passes: `capture` names such matches in its next steps and
`check` reports `redacted_value`.

**Journal** (through the `EventSink`):

| Event | Entity | Snapshot |
|---|---|---|
| `mocks.call` | `mocks/<name>/calls/<n>` | the record |
| `mocks.unmatched` | `mocks/<name>/unmatched/<n>` | the record + `suggestion` |
| `mocks.status` | `mocks/<name>/status` | name, hostnames, status `ok`/`error`, error, digest, routes |
| `mocks.expectation.registered` / `.removed` | `mocks/<name>/expectations/<id>` | the expectation (deleted on reset) |
| `mocks.reset` | | `{mocks: [...]}` |

`n` is per mock and keeps increasing across resets, but it is kept in memory: when the host
restarts (`serve all`, `mock run`) it starts again at 1, so a later call's `mocks/<name>/calls/<n>`
entity (and its `state/mocks/<name>/calls/<n>.yaml` file) overwrites the one from before the
restart. The journal keeps both events: read calls across restarts with `mockyard calls <name>
--since <mark>` or `mockyard mock calls --state-dir/--from-state`, not from the entity files.

**Hot reload.** `reload(name)` re-imports one mock when its folder's content hash changed
(`force` to always). Success: the new version serves and its state starts fresh; other mocks are
untouched. Failure: the previous version keeps serving, the error is in `mocks/<name>/status` and
`GET /__mocks/mocks`, and the same broken content is not retried. `reload_all()` (and the poller)
also loads new folders and drops removed ones. Polling, not inotify: file events do not cross
the mount into the pod.

**Limits.** The host reads a whole request body before dispatching and sends a response only
once the handler, stub or proxied upstream has produced all of it: there is no streaming, so an
SSE or long-poll endpoint behind `proxy:` or a streaming handler answers nothing while its
stream is open. Recorded bodies are JSON when they parse, else text decoded as UTF-8 with
replacement characters: a non-UTF-8 (binary) body is recorded lossily, so do not build a stub
from a recorded binary response. Calls are kept in memory, without a limit, until the next
reset (a host with a journal also writes them to disk).

## Control API (`/__mocks`, on any host)

| Method and path | Body / query | Response |
|---|---|---|
| `GET /healthz` | | `{ok, mocks, errors, test}` |
| `GET /mocks`, `GET /mocks/<name>` | | mock info: hostnames, status, error, routes, proxy |
| `GET\|PUT\|PATCH /mocks/<name>/state` | `{key: value}` | a `Mock`'s `mock.state` (JSON): read, replace, set keys; reset with the mock |
| `POST /mocks/<name>/reload`, `POST /reload` | `{force?}` | reload result(s) |
| `POST /expectations` | `{mock, host?, method?, path, headers?, json_paths?, response?, times?, name?}`; `response` is a mapping or `"passthrough"`, omitted = an empty 200 ([below](#expectations)) | 201 expectation with `id`, `count` |
| `GET /expectations`, `GET /expectations/<id>` | | with `count` |
| `DELETE /expectations/<id>` | | 204; 404 for an unknown id. Removes one expectation: it no longer answers, counts or fails `verify` |
| `GET /expectations/<id>/calls` | | `{calls}` matching since registration |
| `POST /proxies` | `{name, target, host?}` | mock info |
| `GET /calls` | `mock, method, path, unmatched=true, after=<seq>` | `{calls}` |
| `POST /verify` | `after=<seq>` (unmatched calls up to it are ignored; `yard` passes the last call before the test began) | `{ok, failures, unmatched}`; an under-met expectation's failure names its near miss ([below](#expectations)) |
| `POST /reset` | | clears expectations, calls, faults, test-registered mocks/proxies; resets state |
| `PUT /faults`, `GET /faults`, `DELETE /faults?mock=`, `GET\|DELETE /faults/<id>` | `{mock, method?, path?, header?, times?, probability?, delay_ms?, delay_after_ms?, status?, body?, headers?, preset?, handled?, reset?, drop?, slow_body_ms?}` | faults ([below](#faults)) |
| `PUT /test` | `{test}` | current test id (when the journal's is not available) |
| `POST /shutdown` | | `{ok, stopping}`: the host exits cleanly (journal flushed, port freed). Only a host started by `mockyard mock run` accepts it; any other host (the mocks container of an environment, a host embedded in tests) answers 409 |

Errors: `{"error": "..."}` with 400 (bad JSON), 404, 422 (invalid spec: the message names the
field and the fix).

## Expectations

* **Match**: mock name, `host` if the endpoint was created with one (else any hostname of the
  mock), optional `method`, exact `path` (query string ignored; templates are rejected),
  header equality, JSON-path equality.
* **JSON paths**: `$.a.b`, `$['a-b']`, `$.items[0].id` (negative indexes too). Values are
  compared as strings: strings as is, anything else as compact JSON, so `"3"` matches `3` and
  `"true"` matches `true`. Wildcards, filters, slices and `..` are rejected.
* **Response**: `status`, `json`, `body`, `headers`, `delay_ms`; unknown keys are errors. The
  expectation's answer **replaces** whatever the mock would have answered (handler, stub, proxy,
  spec). **Omitting `response` answers an empty 200**, not the mock's answer (`mocks.service(
  name).expect(path=...)` relies on this to answer for a mock no folder defines).
* **`"response": "passthrough"`** only matches and counts: the call goes on to the next
  expectation, then the handler, stub, proxy and spec as if the expectation did not exist, and
  injected faults apply as usual. The record's `matched_by` says what answered and
  `expectation` names the passthrough expectation. Use it to check a call without changing the
  answer, for example its exact body (`json_paths`) or a credential header value: records keep
  credential headers only redacted (`Bearer <redacted>`), so an expectation's `headers` is the
  only way to check the value. With `times: 0` it asserts "never called" and the call still gets
  the real answer. In Python: `expect(..., response="passthrough")`.
* **`times`** is the exact expected count (default 1, `None` = unchecked), counted as calls
  matching the pattern **since registration** (calls before it do not count, and a call served
  by a newer overlapping expectation still counts).
* `wait(calls=, timeout=)` polls until at least N; `verify()` checks the exact count; the global
  `verify()` checks every expectation and fails if any unmatched call exists. `delete()` (or
  `DELETE /__mocks/expectations/<id>`) removes one expectation; `reset` removes all.
* **Near misses.** When an expectation got fewer calls than `times`, and a call since it was
  registered reached the same mock, method and path but failed its `host`, `headers` or
  `json_paths`, the failure ends with the closest such call (fewest failing matchers, newest on
  a tie) and each matcher it failed:
  `expectation exp-1 (pager: POST /v1/messages) expected 1 call(s), got 0; near miss pager-2
  (seq 2): $.dedup_key: expected "acme/shop#1", missing`. Values are shown as JSON
  (`expected "t1", got "t2"`, `body is not JSON`); for a credential header or a body key the
  journal redacts, only `differs` or `missing` is said.

Check a call without changing the answer (curl; mocks control on `127.0.0.1:7302` under
`mockyard serve all`):

```bash
curl -s -XPOST 127.0.0.1:7302/__mocks/expectations -H 'content-type: application/json' -d '{
  "mock": "pager", "method": "POST", "path": "/v1/messages", "response": "passthrough",
  "headers": {"authorization": "Bearer test-token"},
  "json_paths": {"$.dedup_key": "acme/shop#1"}}'          # -> {"id": "exp-1", ...}
# ... run the application; it gets the pager mock's own answer ...
curl -s -XPOST 127.0.0.1:7302/__mocks/verify               # {"ok": true, ...} or near misses
curl -s -XDELETE 127.0.0.1:7302/__mocks/expectations/exp-1  # 204: stop checking it
```

## Proxy mode

`proxy:` in mock.yaml, or `mocks.proxy(name, target=, host=)` from a test, forwards calls no
expectation/handler/stub answers to an absolute `http(s)` base URL (no credentials, query or
fragment; its path is a prefix). Hop-by-hop headers and `Host` are dropped; response bodies are
decoded. Proxied calls are recorded with `matched_by: proxy`; an unreachable upstream answers
502. `intercept(...)` registers an expectation, which takes priority. `assert_called(method=,
path=, times=)` requires an exact count of calls (proxied or intercepted) since reset.
Test-registered proxies are removed by `reset()`; a declared `proxy:` stays. Proxied records
carry `target` and `at`; `mockyard mock capture` turns them into `recordings.yaml`, stubs and
`client_calls` (below).

## Recordings (`recordings.yaml`)

Written by `mockyard mock capture <name> --write` from the calls a host forwarded through
`proxy:` (`matched_by: proxy`). They are the mock's provenance and its replay data.

```yaml
ignore: [$.requestId]            # optional: JSON paths no recording compares
recordings:
- id: 6                          # stable; new captures append with the next id
  at: '2026-11-14T10:00:00Z'     # when it was recorded (UTC)
  base_url: https://shop.dev.corp.test/api
  request:
    method: POST
    path: /v1/orders             # as the application called the mock
    query: a=1                   # optional
    headers: {accept: '*/*', authorization: Bearer <redacted>, content-type: application/json}
    body: {item: '1'}            # JSON when it parsed, else text; omitted when empty
  response:
    status: 201
    headers: {content-type: application/json, location: /v1/orders/ord_7}
    body: {id: ord_7, item: '1', status: pending}
  ignore: [$.items[*].updatedAt] # optional, this recording only
```

* Kept request headers: `accept`, `content-type`, `if-match`, `if-none-match`, and the names of
  redacted credentials (`authorization`, `cookie`, `x-api-key`, ...) with their redacted value
  (`Bearer <redacted>`, `sid=<redacted>`, `<redacted>`). Kept response headers: `content-type`, `etag`, `link`, `location`,
  `retry-after`. Identical exchanges (same method, path, query, request body, status and
  response body) are stored once; order is capture order. The file is written with a fixed
  key order so diffs stay readable.
* **Bodies are redacted only by key, and only when read from the journal** (`--from-state`;
  see Redaction under [`MockHost`](#mockhost)): recorded from a running host they are as
  received. Before committing, replace tokens, personal data and anything internal with fake
  values in `recordings.yaml` and in the `stubs.yaml` entries made from it (edit both: the
  replay compares them).

**Replay.** `mockyard mock check` sends every recording, in file order and from a freshly reset
mock, through the same dispatch as the host (handlers, stubs, spec fallback; never the proxy or
the network), and compares the answer with the recording:

| Difference | Code | Level |
|---|---|---|
| status (bodies are then not compared) | `replay_status` | error |
| JSON recorded, no JSON answered | `replay_body` | error |
| recorded field missing | `replay_missing_field` | error |
| type differs (string, number, boolean, object, list) | `replay_type` | error (warning when one side is null) |
| field the real service did not return | `replay_extra_field` | warning |
| list length | `replay_length` | warning |
| value | `replay_value` | warning |
| value of a volatile field | `replay_volatile` | info |
| no route answers the recording | `replay_unserved` | error (warning while `proxy:` is set) |

A field is **volatile** when its name looks like an id, token, version or time (`id`, `*_id`,
`fooId`, `uuid`, `etag`, `token`, `*_at`, `createdAt`, `*Date`, `timestamp`, ...) or both
values look like ids, UUIDs or timestamps. Lists are compared item by item up to the shorter
length; integers and floats are both numbers; text bodies are compared exactly (warning).
Volatile string values the mock answered differently (it generated `ord-1` where the service
returned `ord_7`) are substituted into later requests' path segments, query values and JSON
body strings, so a create-then-get sequence replays against a mock that makes its own ids.
Headers are not compared. `ignore` paths use `$.a.b`, `$['a-b']`, `$.items[0]` steps plus
`[*]` (any index) and `.*` (any key); an ignored path is skipped with everything under it.
At most five differences are listed per recording (`replay_more` says how many were left
out). The `check` result has `replay {recordings, faithful, different, unserved}`; a recording
is faithful when it has no error or warning. The replay runs with the self-tests (`--no-tests`
skips both).

## API descriptions

`openapi:` names an OpenAPI 3.0/3.1 or Swagger 2.0 file in the mock folder. It is used by
`check` (routes, and response schemas with the `validate` extra), by unmatched-call
suggestions, by `spec_fallback` and by `mock from-spec`.

**Operation lookup.** By method and path; literal segments win over `{param}` segments, a
Swagger `basePath` or the path part of an OpenAPI `servers` URL may prefix the path, and
`HEAD` uses `GET`. Parameter names that are not identifiers (`{pet-id}`) become `{pet_id}` in
generated stubs and handlers.

**Response.** The lowest declared 2xx status (else `2XX`/`default` as 200), then the first
JSON media type: its `example`, else the first of its `examples` (`$ref` followed), else the
schema's own `example`/`examples`, else a value **synthesised** from the schema: `const`,
`default`, the first non-null `enum` value; `allOf` merged, the first non-null `oneOf`/
`anyOf`; objects with their `required` properties (every property when `required` is absent);
arrays with one item (`minItems` when larger); strings by `format` (`date-time`
`2024-01-01T00:00:00Z`, `date`, `uuid`, `email`, `uri`, `ipv4`, ...) else `"string"`; numbers
their `minimum` (or 0); booleans `false`. A recursive `$ref` stops after one level (optional
properties are then left out). Swagger 2.0: response `examples` by MIME type, else `schema`
(with `definitions`). No content: an empty body with that status.

Synthesis knows only the schema: values are placeholders, cross-field consistency and state
are absent, and an operation documenting only errors answers with that error.

**`spec_fallback: true`** answers calls no expectation, handler, stub or proxy answers with
that response (`matched_by: spec`, `synthesised` in the record, response header
`X-Mockyard-Synthesised: <operation> (<example|schema>)`). Calls the spec does not document
still get 501. It lets an application run end to end from a spec alone; `check` warns
`spec_synthesised` for every `client_calls` entry still answered this way. It needs `openapi`,
and a spec that does not load is then a load error.

## Faults

Mock faults use the model every service shares (GHES and Spinnaker too): docs/runtime.md,
"Service capabilities". `PUT /__mocks/faults`, `mocks.service(name).fault(...)` or
`mockyard fault add <name> ...`:

```python
gate = mocks.proxy("gate", target="http://spinnaker:7303")
gate.fault(method="POST", path="/pipelines/{app}/{name}", delay_after_ms=3000, times=1)
items.fault(status=503, path="/v1/items/{item_id}")      # answered without running the handler
items.fault(drop=True, method="POST")                     # handled, then no answer at all
with items.fault(reset=True):                             # cleared when the block ends
    ...
```

Matched by `method`, `path` (`{param}` segments, `*` within a segment, `**` any rest),
`header` (`{name: glob}`; `*` = present), `times` (only the next N matching calls) and
`probability`; the newest matching fault applies, and one with the same mock, method, path
and header replaces the old one. Effects, in this order around whichever source answers
(expectation, handler, stub, proxy, spec):

| Key | Effect |
|---|---|
| `delay_ms` | wait **before** handling: a handler runs late, a proxy forwards late |
| `reset: true` | reset the connection before handling (nothing done) |
| `status` (+ `body`, `headers`, `preset`) | answer this instead of handling; with `handled: true` after the real answer was produced (a gateway timing out on finished work) |
| `delay_after_ms` | handle (a proxy forwards at once), then wait before answering |
| `drop: true` | handle, then close the connection without an answer (the double-trigger case) |
| `slow_body_ms` | send the answer's body in pieces over this long |

The request is read in full before any effect, so a client that gives up during a delay does
not stop the handling (a server that has received a request finishes it): the work happens,
the answer goes nowhere. Mocks and the emulators (Gate, GHES) behave the same here.

A `status` without `body` answers `{"error": "mockyard: injected fault", "mock": ..., "status":
...}`, or what the mock's own renderer returns:

```python
@mock.fault_response(presets={"throttled": 429})
def error(request, status, preset):          # a plain function, returns what a handler returns
    return {"code": preset or "unavailable"}, status, {"retry-after": "7"}
```

`preset="throttled"` then means that error with status 429. The call record keeps the source
that matched (`matched_by`) plus `fault` (with `id`, `effect`, `hits`); dropped and reset
calls are recorded with status 0 and `error`. `fault()` returns the fault as recorded (a
dict; `.clear()`, `.refresh()` for `hits` and `spent`, true once `times` are used up; a
context manager). Expectations can also set
`status` and `delay_ms`. Cleared by `reset()`.

`reset` and `drop` close the real socket under uvicorn (`mock run`, an environment); in
process (`MocksClient(app=host)`) the client raises what httpx raises for them
(`ReadError`, `RemoteProtocolError`). **Not faked** (yet): TLS failures (expired or
wrong-host certificates), DNS failures, half-open
connections. Use network-level tooling, an unreachable proxy target (502), or a paused
cluster (`mockyard cluster <key> pause`) for those.

## `MocksClient` (tests)

```python
from mockyard.mocks import MocksClient
mocks = MocksClient("http://127.0.0.1:8089")   # or MocksClient(app=host): in-process
svc = mocks.service("scanner")                 # host="scanner.corp.test" to bind one host
exp = svc.expect(method="POST", path="/v1/scans", response={"status": 202, "json": {}},
                 headers=None, json_paths=None, times=1, name=None)
exp.count(); exp.verify(); exp.requests(); exp.records(); exp.wait(calls=1, timeout=60)
svc.requests(method=, path=); svc.records(...); svc.fault(...); svc.faults; svc.clear_faults()
svc.state; svc.state = {"mode": "slow"}; svc.update_state(mode="slow")  # `mock.state` (Mock)
gh = mocks.proxy("github", target="https://ghe.internal/api/v3")
gh.intercept(...); gh.assert_called(method="GET", path="/repos/a/b", times=1)
mocks.reset(); mocks.verify(after=0); mocks.last_seq(); mocks.requests(unmatched_only=False)
mocks.mocks()
mocks.reload("scanner"); mocks.http   # httpx client on the host (in-process: a TestClient, no network)
```

`RequestRecord`: `id, mock, method, url, host, path, query, headers, body, status,
response_headers, response_body, duration_ms, matched_by, matched, proxied, expectation, raw`.
Invalid specs raise `ValueError`; other control errors `MocksError`; failed verification
`AssertionError` with every failure listed.

## CLI

All commands take `--json`. Exit codes: **0** ok (warnings allowed), **1** problems found
(`check` errors; `calls --unmatched` found some; `capture` found nothing to capture), **2** bad input (unknown mock, invalid files,
existing folder), **3** host unreachable.

| Command | Does |
|---|---|
| `new <name> [--dir mocks] [--hostname H]... [--proxy URL] [--openapi FILE]` | scaffold a folder that passes `check` (below) |
| `capture <name> [--dir mocks] [--url U \| --from-state PATH \| --calls-file F] [--write] [--generalise] [--drop-proxy]` | turn recorded calls into recordings, stubs, handlers and `client_calls` (below) |
| `from-spec <name> [--dir mocks] [--operation ID]... [--write]` | stubs from the API description (below) |
| `scan <src> [--name N] [--base-url-hint H]... [--dir mocks] [--write]` | propose `client_calls` from the application's source (below) |
| `check [name...] [--dir mocks] [--upstream-root R] [--no-tests] [--strict]` | validate (below); `--strict` is the CI mode: warnings fail too |
| `run [name...] [--dir mocks] [--host 127.0.0.1] [--port 8089] [--https-port <port+100>] [--proxy-port <port+10>] [--reload] [--poll 1.0] [--state-dir .mockyard/mocks-local] [--no-journal] [--detach]` | serve with uvicorn, on HTTP and on HTTPS (any hostname as SNI; the CA is `<state-dir>/ca/ca.pem`, [tls.md](tls.md)), and a proxy port for `mockyard serve exec --url http://127.0.0.1:8089 -- <cmd>` (the application's real URLs reach the mocks); journal + `state/` files as in a cluster; prints the exact `mock stop` command. `--reload` re-imports a mock within `--poll` seconds of an edit to its folder (a dropped `proxy:` too). `--detach`: below |
| `accept <name> [ROUTE...] [--dir mocks]` | accept handlers `capture` generated as they are (all still-generated ones without ROUTE, e.g. `"GET /v1/items/{item_id}"`): `check` stops reporting `capture_review_left` for them. Only when the recorded values are everything the application can send |
| `stop [--port P \| --url U]` | stop a `mock run` host (`POST /__mocks/shutdown`): exit 0 once the port is free; 3 when nothing answers there; 1 when the host refuses (not started by `mock run`) |
| `calls <name> [--unmatched] [--url U] [--state-dir D \| --from-state PATH] [--dir mocks]` | recorded calls, from the running host and its journal; unmatched ones with ready-to-paste fixes ([below](#calls)) |
| `coverage [name...] [--dir mocks] [--url U]` | routes and call sites exercised vs never called |
| `stamp <name> [--dir mocks] [--upstream-root R]` | write upstream and API description sha256s into mock.yaml (below) |

`--url` defaults to `$MOCKYARD_MOCKS_URL` or `http://127.0.0.1:8089`; `stop --port P` means
`http://127.0.0.1:P`.

**`run --detach`** starts the host as a background process (same options, `--reload`
included) and returns once it answers `/__mocks/healthz`, printing its URL, pid, log file
(`<state-dir>/host-<port>.log`; the pid is in `host-<port>.pid`, removed when the host exits
cleanly) and the `mock stop` command
(JSON: `{ok, url, pid, log, mocks, errors, stop, reload}`). Use it whenever the host must stay
up while you run other commands; a foreground `mock run` blocks until stopped. It refuses
(exit 1) when a Mockyard host already serves the port (naming its mocks and the stop command)
or another program holds it, and when the host exits or does not answer within 30 s it fails
with the end of the log. Stop it with `mockyard mock stop`.

### `new`

Without options: `mock.py` with an example route, `mock.yaml`, `stubs.yaml`, `test_mock.py`.
`--proxy URL`: `mock.yaml` with `proxy:` and an empty `stubs.yaml` (start by recording).
`--openapi FILE`: copies the file as `openapi.yaml` (`.json` kept), writes `openapi: {path,
source, sha256}` (source relative to the upstream root) and `spec_fallback: true`; URLs are
refused (download the file first). Both may be combined. The output lists the next steps.

### `capture`

Reads the mock's calls from one source:

* by default a running host: `GET /__mocks/calls?mock=<name>` at `--url` (a local `mock run` or
  the mocks URL of an environment). A host keeps calls in memory only until it resets or
  restarts.
* `--from-state PATH`: the journal files, which outlive restarts and resets. `PATH` is
  `mock run`'s `--state-dir` (default `.mockyard/mocks-local`: its `journal.jsonl` and
  `state/`), an environment's `share/state` (`events.jsonl` and `history/epoch-*/events.jsonl`),
  or a `.jsonl` file. A call found in several files is read once; large bodies stored under
  `bodies/` are resolved.
* `--calls-file F`: the JSON of `calls <name> --json`.

`--from-state` and `--calls-file` replace the host (they cannot be combined); nothing is merged
between sources in one run, but every run merges into `recordings.yaml`, so capturing from
several sources one after the other is safe. Then:

1. Proxied calls without an error are merged into `recordings.yaml` (new ones only).
2. Recordings no handler or stub serves yet are grouped by method and path:
   * one distinct response: a `stubs.yaml` entry for that exact path, unless the path belongs
     to a generalised family (below).
   * different responses decided by one request-body field: stubs with `json_paths`, marked
     `# REVIEW`.
   * otherwise a **replay handler** (`handlers[].reason` says why: the same request got
     different responses, i.e. state; the query string; the request body). It returns the
     recorded responses in order (the last one repeats), keyed by the query string and/or the
     canonical request body. A query or body that was not recorded is declined
     (`mock.unhandled()`): forwarded while `proxy:` is set, else a 501 naming the request key
     and the recorded keys, recorded as unmatched. It is written into a new `mock.py` (with
     `_replay` and `_lookup_recorded` helpers and the marker `# mockyard capture: generated
     handlers below`) or after that marker (an older `_replay` there is replaced); a
     hand-written `mock.py` is never edited (the handlers are printed to paste).
3. **`{param}` families.** Recorded paths with the same method that differ in exactly one
   segment (never the first segment, never a version such as `v1`), each with a single
   response, are a candidate route `/v1/applications/{name}`. Recordings already answered by a
   stub count too, so the offer still appears after a plain `--write`. A family is accepted when
   its 2xx responses (at least two) all have the **same JSON shape** (same keys and value kinds;
   null and empty lists match anything) **and** the segment is id-like (the heuristics of the
   unmatched-call suggestions), or is **echoed** in every 2xx response body (`name: payments`
   for `/payments`), or there are at least three 2xx responses. Otherwise it is listed under
   `generalise_declined` with the reason (different shapes usually mean different endpoints,
   e.g. `/v1/applications/search`). The parameter is named by the id heuristics, else after the
   echoing field, else after the previous segment. Accepted families are listed under
   `generalise` with their `evidence`; their `client_calls` entry uses the template.
   * without `--generalise`: one exact stub per recorded path (a value that was not recorded
     gets a 501 once the proxy is gone; the next steps say so).
   * with `--generalise`: a **lookup handler** on the template, marked `# REVIEW`, answering
     each recorded value with its recorded response; any other value gets the family's
     recorded error response (the 404 when there is one, `fallback` names the recording), else
     a 501. While `proxy:` is set, values that were not recorded are forwarded instead (the
     handler declines them). The replay stays faithful for every recorded value.
   * **Listed but never looked up** (`generalise[].coverage`). Capture looks for the family's
     values in the other recorded GET responses: a list field holding a recorded value (named
     like the field that echoes the value in the detail, when there is one), e.g.
     `$.items[*].sku` of `GET /v2/products`. `coverage` gives `{source, field, listed,
     unlooked, recordings, derivable, derive_reason, derived}`, and the output names how many
     of the listed values were never looked up, the first few, what they get, and the two ways
     out: look them up through the proxy, or answer them from the list items. That second way
     applies only when, for every value both listed and looked up, the recorded detail equals
     the list item restricted to the detail's fields (no field missing, no value different);
     then `--generalise` adds those items to the lookup handler as `derived` answers (the
     `REVIEW` line counts them), served with `mock.derived(...)` so each call record says
     `derived: "recordings.yaml #<id> $.items[<n>]"`. `derive_reason` says why not otherwise. Exact stubs of the
     family that already exist are reported as `shadowed_stubs` (the handler wins; delete
     them). Id-like and name-like families follow the same rule: one representative response
     for every value would make the replay check report the other values.
4. While `proxy:` is set, calls a `mock.py` handler answered (not forwarded, so not recorded)
   are listed under `answered_locally` with a next step: make the handler return
   `mock.unhandled()` for what it does not know, or drive those flows before writing it.
5. Every observed call (any `matched_by` but `expectation`) and every recording gives a
   `client_calls` entry `{method, path: template, source: recorded, note: "observed: ..."}`
   unless one already covers it. The template comes from an accepted family, else the matched
   route, else the id heuristics.
6. `--drop-proxy` removes `proxy:` from `mock.yaml`; otherwise it stays until you delete it.
   A host running with `--reload` stops proxying within a second; without it, after a restart.
7. Recordings with status 401 or 403 are listed under `auth_failures` (`{id, method, path,
   status}`) and the output says: if it was a probe (your own call without credentials), not
   the application's, delete recording `#<id>` from `recordings.yaml` and the stub made from
   it. Capture cannot tell probes from the application's calls, so it keeps them.
8. Every handler written gets an entry in **`generated.yaml`** (`handlers: [{route, sha256,
   accepted}]`): a digest of the handler as generated, over `ast.unparse` of the function and
   the module-level helpers it calls, so comments and layout do not count and any change of
   code or data does. `check` reports `capture_review_left` while a handler still has that
   digest, or still answers through the generated `_replay` / `_lookup_recorded` helpers
   (directly or through a module-level function it calls), whatever else was edited in it;
   `mockyard mock accept <name> [ROUTE...]` accepts one as it is (an accepted handler that is
   edited and still replays needs a new accept).
9. **Success not recorded.** A call whose recordings are all errors (method and route
   template, e.g. only a 409 and a 422 for `POST /api/v1/parts`) gets a note in
   `success_notes` and `next`: what a valid request will get (the recorded status from a stub
   that matches every request, else a 501), and to record one success through the proxy (a
   clearly labelled test record, reported to the user) or model it from the detail shape and
   the recorded errors. `check` keeps warning `success_not_recorded` until then.
10. **Calls the flows never made** cannot be in the recordings: while every `client_calls`
   entry has `source: recorded` (`scan_suggested: true`), `next` suggests `mockyard mock scan .
   --name <name>` from the application's root.

Without `--write` nothing is written. Exit 1 when there is nothing to capture. JSON: `{ok,
mock, folder, calls_seen, proxied, recordings {file, new, total}, already_served, stubs
[{method, path, status, kind, review, recordings, note}], stubs_yaml, handlers [{method, path,
reason, key, recordings, code}], generalise [{method, template, param, paths, evidence,
fallback, fallback_status, applied, shadowed_stubs, coverage}], generalise_declined [{method,
template, paths, reason}], client_calls, auth_failures [{id, method, path, status}], proxy,
coverage_notes, success_notes, scan_suggested, answered_locally [{method, path, query, route,
status, derived}], write?
{files, handlers_written, comments_kept, proxy_removed?, load_error?}, next}`.

Capture cannot infer what was not exercised (error paths, other states), behaviour that depends
on time or other actors, authentication (credentials are redacted), or why a response differed
beyond the request fields it can compare.

### `from-spec`

Proposes one stub per operation (all, or those named by `--operation <operationId>` /
`--operation 'METHOD /path'`) that no handler or stub serves yet, with the response described
under [API descriptions](#api-descriptions); schema-synthesised ones are marked `# REVIEW`.
`--write` appends them to `stubs.yaml`. JSON: `{ok, mock, spec, spec_version, proposals
[{operation, operation_id, status, source, review, stub}], skipped [{operation, served_by}],
stubs_yaml, spec_fallback, write?, next}`.

### `check`

`{"ok", "duration_ms", "mocks": [{"name", "folder", "ok", "routes": [{method, path, kind}],
"tests": {"passed", "failed": [{name, error}]}, "replay"?: {recordings, faithful, different,
unserved}, "issues": [{level, code, message, hint?, recording?}]}]}`

| Code | Level | Meaning |
|---|---|---|
| `import_error` | error | mock.yaml/stubs.yaml/mock.py invalid or failed to import |
| `test_import_error`, `test_failed` | error | self-tests broken or failing |
| `uncovered_call` | error | a `client_calls` entry no handler/stub/proxy serves |
| `openapi_mismatch` | error | route not in the spec, method missing, or undeclared status |
| `openapi_schema` | error | a self-test or stub JSON response violates the spec's schema (needs the `validate` extra) |
| `openapi_missing`, `openapi_invalid` | error | spec file not found / unreadable |
| `recordings_invalid` | error | `recordings.yaml` unreadable |
| `replay_*` | error/warning/info | a recording answered differently (see [Recordings](#recordings-recordingsyaml)) |
| `replay_failed` | error | the replay itself crashed |
| `unused_route` | warning | handler or stub no call site uses |
| `upstream_stale` | warning | upstream file changed since `stamp` |
| `spec_stale` | warning | the API description (its `source`, else the copy) changed since `stamp` |
| `upstream_missing`, `upstream_unstamped`, `spec_source_missing` | warning | provenance incomplete |
| `no_provenance` | warning | no upstream source, no API description and no recordings |
| `proxy_enabled` | warning | `proxy:` still forwards calls to the real service |
| `spec_synthesised` | warning | a client call is answered by `spec_fallback` synthesis |
| `call_site_missing` | warning | `source` file not found under the application root (not for `recorded`); names the one file with that path suffix or name, when there is exactly one |
| `lookup_partial` | warning | a `GET .../{param}` lookup does not find ids the mock's own list returns (below) |
| `redacted_value` | warning | `mock.py` or `stubs.yaml` contains `<redacted>` (copied from a redacted call record): a match on it never matches a real request, a response with it answers the placeholder |
| `capture_review_left` | warning | a handler `capture` generated still answers from the recorded tables (unchanged, or edited but still calling `_replay` / `_lookup_recorded`) and is not accepted (`generated.yaml`) |
| `write_not_modelled` | warning | a recorded 2xx create is not a write in the mock (write probe, under [`check`](#check)) |
| `success_not_recorded` | warning | a call has only error responses recorded and nothing shows the mock answering it with a 2xx (below) |
| `generated_invalid` | error | `generated.yaml` unreadable |
| `no_self_tests` | warning | no `test_mock.py` (or no `test_*` in it) while `mock.py` has hand-written handlers |
| `no_client_calls`, `opaque_app` | warning | weaker validation |
| `no_self_tests` | info | no `test_mock.py`, and every handler is one `capture` generated, still replaying |
| `write_probe_skipped` | info | the write probe's create was refused (also with the recorded body), so it could not run |
| `spec_unstamped` | info | the API description has no sha256 |
| `recordings_old` | info | the newest recording is older than 90 days |
| `replay_volatile`, `replay_more` | info | see [Recordings](#recordings-recordingsyaml) |
| `openapi_schemas_skipped` | info | `jsonschema` not installed (`pip install mockyard[validate]`) |

`no_self_tests` is not reported for a mock without `mock.py` (stubs, proxy or spec only). A
handler is hand-written unless `generated.yaml` lists it and it still has its generated digest
or still answers through `_replay` / `_lookup_recorded` (the same rule as
`capture_review_left`); an `app` without a route list counts as hand-written.

**Write probe** (`write_not_modelled`). For each recorded 2xx `POST <collection>` (no query,
a JSON object body) where the mock serves `GET <collection>` and/or `GET <collection>/{param}`,
`check` runs, on fresh state and with the recorded request headers:

1. `GET <collection>` (with the query of the first recorded 2xx list request) and reads its
   count: the first of `total`, `total_count`, `totalCount`, `count`, `total_items`,
   `totalItems`, `totalElements`, `total_results`, `totalSize` (top level or under `meta`,
   `pagination`, `page_info`, `paging`), else the length of the one list in the body;
2. `POST <collection>` with the recorded body, its unique-looking string fields changed
   (`-probe` appended): top-level strings of three characters or more that the recorded
   response echoes at the same key, except references (`*_id`, `*Id`, `*_ref`, `*Ref`) and
   enum-like fields (`type`, `status`, `currency`, ..., or a short lowercase word). It requires
   a 2xx whose body has the changed values (a replayed stub answers the recorded ones);
3. when the changed create is refused (4xx), the recorded body is posted instead, and only
   steps 4-5 are required; when that is refused too (a duplicate key the mock seeds), the
   probe reports `write_probe_skipped` (info) and nothing else;
4. `GET <collection>/<id>` with the id the create returned (field `id`, or one named like the
   route's parameter) must answer 2xx (and return the changed values);
5. `GET <collection>` again: the count must be one more (not required when the count is the
   item count of a full page, i.e. it equals the recorded query's `per_page` / `limit` /
   `size`).

Mocks without a recorded 2xx create are never probed.

**`success_not_recorded`.** Recordings are grouped by the call they belong to (the
`client_calls` entry, else the served route template, else the exact path). A group whose
recordings are all errors is reported unless a self-test or the replay saw the mock answer it
with a 2xx, or a `stubs.yaml` entry for it answers 2xx. The message says what a valid request
gets (a 501 from a generated replay handler or no route; the recorded status from a stub that
matches every request), and the hint: record one success through the proxy, or model it from
the detail shape and add a self-test.

**`lookup_partial`.** For each GET route or `client_calls` path ending in one `{param}` (e.g.
`/v2/products/{sku}`), the list is the parent path (`GET /v2/products`). After the recordings
replay, `check` reads the mock's own answers to the recorded list requests (the recorded
response only where the mock did not answer 2xx), takes the item field that holds the ids
(the field holding a recorded looked-up value, else one named like the parameter: for
`{order_id}` the fields `order_id`, `orderId` or `id`; no such field, no check), and asks the mock for each listed id (at most 200), with the recorded request
headers, in the state the replay left. Every id answered other than 2xx is reported, with
its status. A stateful mock lists the ids it made, so a create-then-list flow is judged by
the mock's own ids.

Schema validation uses JSON Schema 2020-12 with `$ref` into the whole spec. The version comes
from the spec's `openapi` field: 3.1 schemas are used as they are; 3.0 schemas are converted
first (`nullable: true` becomes a `"null"` type, `None` in `enum`, or `anyOf [..., null]` around
`$ref`/composed schemas; boolean `exclusiveMinimum`/`exclusiveMaximum` become numeric; `example`
values and `x-` extensions are left alone). Swagger 2.0 is converted the same way
(`x-nullable: true` read as `nullable`) and validated against the response's `schema`. Other
versions get route checks only (info `openapi_schemas_skipped`). The responses validated are
those of self-tests, JSON stubs and the recordings replay. Route lookup accepts a `basePath` /
`servers` path prefix.

**CI mode.** `check --strict` fails (exit 1) on warnings as well as errors, so stale upstream
or spec hashes, unused routes, missing provenance, a forgotten `proxy:`, calls still answered by
spec synthesis and replayed values that differ block a merge. Info-level issues never fail.

### `calls`

Reads the mock's calls from the running host (`--url`) and from the journal files under
`--state-dir` (default `.mockyard/mocks-local`, `mock run`'s; or an environment's
`share/state`), which outlive restarts and resets. A call in both is shown once, as the
running host has it; a call only in the journal (the host restarted or reset since) is marked
`from_journal`. `--from-state PATH` reads only the journal (no host needed). Without a host
and without journal files: exit 3.

With `--unmatched`, each unmatched call is also sent, in-process, to the mock folder under
`--dir` as it is now (handlers, stubs, spec fallback; never the proxy): one the mock answers
is marked `served_now` (`"stub /missing (200)"`) and no longer counts. Exit 1 while any
unmatched call is still missing from the mock, so neither a restart nor a reset clears the
evidence; fixing the mock does. JSON: `{ok, source, calls, missing?}`.

To check a flow's calls from a shell against `serve all` or an environment (exit codes,
waiting, a cursor that survives restarts), use `mockyard mark` and `mockyard calls <name>
--since $M --wait S --expect N` instead (docs/runtime.md, "Service capabilities").

### `stamp`

Writes `upstream.paths[].sha256` and, when `openapi` is set, rewrites it as `{path, source?,
sha256}` with the hash of `source` (resolved against the upstream root) or else of the copy in
the mock folder. Recordings need no stamp: each has its `at` date. Fails (exit 2) naming a
missing file.

### `scan`

A heuristic, line-oriented helper for step 1 of the workflow. It recognises Python
requests/httpx/aiohttp/urllib, JS/TS fetch/axios (and `*.get(...)`-style client objects), Go
net/http (`http.Get`, `http.NewRequest[WithContext]`) and resty-style `.Get(`, Java/Kotlin
RestTemplate `*For{Object,Entity}`/`exchange`, WebClient `.get().uri(...)`, OkHttp
`.url(...)` and java.net.http `URI.create(...)`. The first URL argument becomes a path
template: f-strings, template literals, `$x` (Kotlin), `+` concatenation, `fmt.Sprintf` /
`String.format` (parameters named after the arguments) and `{}`/`%s`; a leading base-URL
variable or `http(s)://host` is dropped, as is the query string. A string constant of the
same file (Kotlin `const val BASE = "/api/v1"`, also in a `companion object`; Java `static
final String BASE = "/api/v1"`) is replaced by its value, so `"$BASE/shipments/${encode(id)}"`
gives `/api/v1/shipments/{id}`; a URL helper call around the string (`url("...")`,
`uri("...")`, `buildUrl("...")`) is unwrapped. In test files, `.url(...)` on a MockWebServer
(`server.url("/")`, the test's own server) is not a call.

`{"ok", "root", "files_scanned", "focus", "proposals": [{method, path, source, confidence,
reason, code, language, notes}], "unresolved": [...], "mentions": [{file, lines}],
"cannot_see": [...]}`. Confidence is `high` for a known client call (or a client-like object
in a file importing an HTTP library), `medium`/`low` otherwise; it drops one level in test
files and in files that mention none of `--name`/`--base-url-hint`. Sources are relative to
the application root (the parent of `--dir`). Files containing a `mock.yaml`, dependency and
build directories are skipped.

It cannot see generated SDKs or wrapper libraries, URLs built in another function or file,
or which service a call goes to: check every proposal and every file under `mentions`.
`--write` (needs `--name`) merges high/medium proposals into `mocks/<name>/mock.yaml`:
entries already present (same method and path template) and all comments are kept; new ones
get a `note: scan (<confidence>): ...; verify`. Without `--write` nothing is written.
