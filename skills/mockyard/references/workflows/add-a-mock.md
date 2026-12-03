# Add a mock for a dependency

Use this when asked to "add a mock of `the-service` that `my-app` calls", when tests get a
`501` from a mock (`mockyard: mock 'x' has no route for ...`), or when a call reaches a
hostname no mock claims (`mockyard: no mock claims host ...`). The result is a folder
`my-app/mocks/<name>/` that `mockyard mock check` passes and that makes the application's own
tests work against the mock. No cluster is needed. Reference: the `mock` commands
([`../mocks.md`](../mocks.md#cli)) and the `Mock` helper for `mock.py`
([`../mocks.md`](../mocks.md#mockpy-the-mock-helper)).
Worked example: `examples/mocks/` (Mockyard repository: `examples/mocks/`).

You need: the application's source; one of a reachable instance of the service, its API
description, or its source. Commands are written `mockyard mock ...`; `python -m
mockyard.mocks ...` is identical. Run them from the application's root. Every command takes
`--json`; errors say what to do next.

**A 501 from an existing mock** needs no new mock: run `mockyard mock calls <name>
--unmatched`, paste the printed handler or stub, fix its response, and go to
[Check until clean](#check-until-clean). **A call to an unclaimed hostname**: add the hostname
to `hostnames:` in the right `mocks/<name>/mock.yaml`, or create the mock below.

## Which starting point

| You have | Start with |
|---|---|
| A running instance of the real service you may call (dev/staging) | **A. Record through the proxy** |
| Its API description (OpenAPI 3.x or Swagger 2.0 file) | **B. From an API description** |
| Only the source of the application and of the service | **C. From call sites and the service's source** |

Use A whenever you can: it shows what the service really answers to what the application really
sends, including request shapes too complex to scan. Combine them freely: a mock can have
recordings, a spec and upstream source at once (`new --openapi ... --proxy ...`), and `check`
accepts any of the three as provenance.

All three end in the same loop: [Check until clean](#check-until-clean) and
[Run the application's tests](#run-the-applications-tests-against-the-mock).

## A. Record through the proxy

1. **Scaffold a recording mock.** The base URL is where the real service answers:

   ```sh
   mockyard mock new billing --proxy https://billing.dev.corp.test/api --hostname billing.internal
   ```

   This writes `mock.yaml` (with `proxy:`) and an empty `stubs.yaml`; no `mock.py`.
2. **Serve it and drive the application's flows.** Every call no stub or handler answers is
   forwarded to the real service and recorded with its full response. Start the host in the
   background with `--detach` (it returns once the host answers and prints its URL, pid, log
   file and stop command) and with `--reload`, so every later edit of the folder (capture's
   writes, dropping `proxy:`) takes effect in it without a restart:

   ```sh
   mockyard mock run --detach --reload                           # returns; the host keeps serving
   BILLING_URL=http://127.0.0.1:8089/_/billing pytest tests/      # or use the app by hand
   ```

   In a running environment the mocks container does the same: use its mocks URL with
   `--url` below. Exercise every flow you want in the mock, including error cases (an unknown
   id or name, an invalid request) and the writes the application makes (see
   [Writes when recording](#writes-when-recording)): what is not recorded cannot be captured. Look up at least
   two different ids or names per lookup endpoint, so capture can see the `{param}`; better,
   look up every id the list endpoints return (capture names the ones you missed).
3. **Capture.** Without `--write` it only shows the proposal:

   ```sh
   mockyard mock capture billing            # reads the running host
   mockyard mock capture billing --write    # apply
   mockyard mock capture billing --from-state .mockyard/mocks-local   # after a restart/reset
   ```

   It writes:
   * `recordings.yaml`: each distinct exchange (request, response, time, base URL); credential
     headers and query parameters are redacted. **Bodies are recorded as received**: replace
     tokens and personal data with fake values there and in `stubs.yaml` before committing.
   * `stubs.yaml`: one stub per call that always got the same answer; when the answer depends
     on one request-body field, stubs with `json_paths` (marked `REVIEW`).
   * `{param}` families: paths that differ in one segment (`/v2/invoices/inv_1`,
     `/v2/invoices/inv_2`, or names such as `/v1/applications/payments`,
     `/v1/applications/search`) are offered as one route when the evidence supports it (same
     JSON shape, and an id-like segment, the segment echoed in the body, or three examples);
     the output states the evidence, or why it declined. Without `--generalise` they stay
     exact stubs, so an id or name you did not record gets a 501 once the proxy is gone.
     `--generalise` writes a lookup handler instead (marked `REVIEW`): recorded values get
     their recorded responses, any other value the recorded error (e.g. your unknown-name 404),
     else a 501.
   * **Ids listed but never looked up.** When another recorded response lists values of a
     family (`$.items[*].sku` in `GET /v2/products` for `GET /v2/products/{sku}`), capture says
     how many were never looked up and which: as recordings alone, they would get the recorded
     404. Look them up through the proxy, or, when every recorded detail equals its list item
     (same fields and values), `--generalise` answers them from the list items; such answers
     are marked `derived` in the call records.
   * `mock.py` handlers for calls whose answer changed for the same request (state) or depended
     on the query string: they replay the recorded answers in order; a query or body that was
     not recorded gets a 501 naming the recorded ones. Replace them with real behaviour in
     `mock.state` (step 5).
   * While `proxy:` is set, generated handlers forward what was not recorded, so you can keep
     recording after `--write`. A handler you write yourself does the same when it returns
     `mock.unhandled()` for what it does not know; capture lists calls a handler answered that
     were therefore not recorded.
   * `client_calls` entries with `source: recorded`, one per method and path template.

   A `401` or `403` recorded through the proxy gets a note naming the recording: if it was your
   own probe (a call without credentials) rather than the application's, delete that recording
   from `recordings.yaml` and the stub made from it. A call recorded only with errors (only a 409
   and a 422 for a create) gets a note: a valid request would get a 501; see
   [Writes when recording](#writes-when-recording). Calls the flows never made are not in the
   recordings: while every `client_calls` entry is `source: recorded`, capture suggests
   `mockyard mock scan . --name billing` to list the application's call sites.
4. **Check.** `mockyard mock check billing` replays every recording against the mock and
   compares the answers (`replay_status`, `replay_missing_field`, `replay_type` are errors;
   see [`mocks.md`](../mocks.md#recordings-recordingsyaml)).
5. **Make it a mock, not a tape.** Turn the replay handlers into the minimum state machine
   (same rules as in C, step 4). Run `check` after every edit: the replay tells you when a
   handler stops being faithful. Ids your mock generates may differ from the recorded ones;
   the replay maps them and reports them as `info` only.

   The rule: if a list endpoint returns ids the lookup does not know, model the collection
   (one table both handlers read, built from the recorded list items) or look every id up.
   An id outside the known collection gets the service's recorded error (its 404); a 501
   means a route or query that was not recorded. `check --strict` enforces both halves:
   `lookup_partial` when the mock's own list names ids its lookup does not find, and
   `capture_review_left` while a generated handler still answers from its recorded tables
   (unchanged, or edited but still calling `_replay` / `_lookup_recorded`). `mockyard mock
   accept billing` accepts one only when the recorded values are everything the application
   can send; say so in your report.
6. **Cut the cord.** Once every flow is captured, delete `proxy:` from `mock.yaml` (or
   `mockyard mock capture billing --write --drop-proxy`). Until then calls the mock lacks
   still reach the real service, and `check` warns `proxy_enabled`. The host started with
   `--reload` picks the edit up within a second: from then on a call the mock lacks gets a 501
   instead of reaching the service; no restart. (A host started without `--reload` keeps
   proxying until `mockyard mock stop` and a new `mock run`.)
7. **Stop the recording host** when you are done with it: `mockyard mock stop` (the command
   `mock run` printed; `--port <port>` for another port).

What recording cannot tell you: error paths you did not trigger, state transitions that take
time or other actors (a job finishing), authentication flows (credentials are redacted), and
anything that depends on data you did not use. Add those
from the service's documentation or source (C, step 2) and self-tests.

### Writes when recording

A create, update or delete changes later reads, so a recorded write replayed alone is a tape:
the list must grow and the new id must be readable. Pick one, and say which in your report:

* **Make one clearly labelled test record through the proxy** (a name or sku such as
  `MOCKYARD-TEST-1`, "safe to delete"), when writing to that instance is acceptable, and model
  the write in `mock.py` from it: store the record in `mock.state`, and serve the list and the
  lookup from that collection.
* **Model the write without recording a success**, when writing to the real service is not
  acceptable: build the response from the recorded detail shape and the recorded errors
  (validation 422, duplicate 409), and add a self-test for the success.

`check --strict` enforces it: `write_not_modelled` probes a recorded 2xx create with changed
values (it must be returned, readable by id, and grow the list), and `success_not_recorded`
warns while a call has only error responses and nothing answers it with a 2xx (details:
[`mocks.md`](../mocks.md#check)).

## B. From an API description

1. **Scaffold from the file** (download it first; URLs are not fetched):

   ```sh
   mockyard mock new billing --openapi ../billing-service/openapi.yaml --hostname billing.internal
   ```

   The spec is copied into the folder as `openapi.yaml`; `mock.yaml` gets `openapi:` (with
   the original as `source` and its sha256) and `spec_fallback: true`.
2. **Run the application against it right away.** With `spec_fallback`, a call no handler or
   stub answers gets the operation's documented example, or a value synthesised from its
   response schema; the record says `matched_by: spec` and the response carries
   `X-Mockyard-Synthesised`. Calls the spec does not have still get 501.
3. **Turn the answers into stubs** and make them realistic:

   ```sh
   mockyard mock from-spec billing                          # proposal
   mockyard mock from-spec billing --operation createInvoice --operation 'GET /v2/ready' --write
   mockyard mock capture billing --write                    # client_calls from what the app called
   ```

   Synthesised values are placeholders (`"string"`, `0`, the first enum value, a fixed UUID or
   date), marked `REVIEW`; replace them with values from the spec's docs or the service's
   tests. Flows with state need handlers in `mock.py` (C, step 4); `calls --unmatched` builds
   its ready-to-paste handler and stub from the spec too.
4. **Switch the fallback off** (`spec_fallback: false`) once every call the application makes
   has a stub or handler. `check` warns `spec_synthesised` for client calls still answered by
   synthesis, so `check --strict` fails until then.
5. `mockyard mock stamp billing` re-records the spec's hash after you review a newer version;
   `check` warns `spec_stale` when the service's copy changes.

What a spec cannot tell you: which calls the application makes, realistic values, behaviour
across calls (state), which error the service returns when, and anything the spec gets wrong.
Swagger 2.0 works (examples, `definitions`, response `schema`), but convert to OpenAPI 3 if
something is missing.

## C. From call sites and the service's source

You need read access to both source trees; the dependency is assumed to be checked out next to
the application (`../<service>`). If not, pass `--upstream-root` to `check` and `stamp`.

### 1. Find every call site in the application

Start with the scanner, then verify by reading the code:

```sh
mockyard mock scan shop/ --name billing --base-url-hint BILLING_URL --base-url-hint billing.internal
```

`scan` proposes `client_calls` entries (method, path template, `file:line`) for common HTTP
clients (Python requests/httpx/aiohttp/urllib, JS/TS fetch/axios, Go net/http, Java/Kotlin
RestTemplate/WebClient/OkHttp/java.net.http), each with a **confidence** and the **reason**.
It also lists **unresolved** calls (URL built elsewhere), the **files that mention** the service
name or base URL, and what it **cannot see**. It never writes anything without `--write`
(step 5). Treat its output as a starting list, not the answer:

* open every proposal and every file under "mentions"; delete calls that go to other
  services, and fix guessed parameter names (`{param}`) to match the service's paths;
* follow wrappers (a `_client()` helper, a generated SDK, a retry decorator) the scan does not
  understand, and resolve the unresolved ones by reading where the URL is built;
* cross-check with a plain search:

```sh
grep -rnE '\.(get|post|put|patch|delete|head|request|send)\(' shop/       # HTTP calls
grep -rnE "['\"]/v[0-9]+/" shop/                                          # path literals
```

For each call you need **method**, **path as a template** (`/v2/invoices/{id}`) and **source**
`file:line`. Include health/readiness probes and note query parameters the app relies on (in
`note`). These go into `client_calls`; `check` fails when one is not served. If the calls are
too hard to find this way, record them instead (A).

### 2. Read the dependency

For each path, open the real handler (`grep -rnE '@(router|app)\.(get|post|put|patch|delete)'
../billing-service`) and its models and its own tests. Write down, per call: status codes
(success and the errors the app handles), the exact response field names and types, and what
state transitions happen (created -> paid). The dependency's tests are the best source of
example requests and responses. If it has an OpenAPI spec, copy it into the mock folder.

### 3. Scaffold

```sh
mockyard mock new billing --hostname billing.internal
```

`--hostname` adds each Host header value the application uses in the cluster (the name itself
is always included). This writes `mock.py`, `mock.yaml`, `stubs.yaml` and `test_mock.py` that
already pass `check`; replace the example route.

### 4. Implement the minimum state machine

Write only what the application's flows need, in `mock.py`:

```python
from mockyard.mocks import Mock

mock = Mock("billing", state={"invoices": {}})

@mock.post("/v2/invoices")
async def create_invoice(request):
    body = await request.json()
    invoice_id = f"inv_{mock.state.next_id()}"
    invoice = {"id": invoice_id, "customer": body["customer"],
               "amount_cents": body["amount_cents"], "status": "open"}
    mock.state["invoices"][invoice_id] = invoice
    return {"invoice": invoice}, 201
```

* Handlers return dicts (JSON), `(body, status)`, or `mock.not_found(...)` / `mock.error(409, ...)`.
* Credentials: where the application handles the failure (it retries, refreshes a token or
  reports "not logged in" on a 401), check that the credential is **present** and answer the
  service's 401 when it is absent; never check its value, and never put a real credential in
  a mock or its tests.
* Keep state in `mock.state`; it is reset between tests and on reload.
* Trivial, fixed responses (`/healthz`, `/v2/ready`) go in `stubs.yaml` instead.
* Shared code goes in a local module imported relatively: `from .samples import INVOICES`.
* `mock.state.next_id()` returns a string: `"1"`, `"2"`, ...; `next_id("inv")` gives
  `"inv-1"`. For the service's own numbering start there: `f"shp-{mock.state.next_id(start=100001)}"`
  gives `"shp-100001"`; use `int(mock.state.next_id())` for arithmetic.

### 5. Record provenance and stamp

In `mock.yaml` fill `description`, `client_calls` (step 1) and `upstream` (the handler and
model files you read in step 2), plus `openapi` if you copied a spec:

```yaml
client_calls:
  - {method: POST, path: /v2/invoices, source: shop/billing_client.py:14}
upstream:
  repo: ../billing-service
  paths:
    - path: billing/api.py
    - path: billing/models.py
```

```sh
mockyard mock scan shop/ --name billing --base-url-hint BILLING_URL --write   # merge proposals
mockyard mock stamp billing
```

`scan --write` adds the high/medium-confidence proposals not already listed (matched by method
and path template) with a `note` saying they came from the scan; it keeps existing entries and
comments. Review the result: it only saves typing.

`stamp` records each file's sha256 (and the spec's); later `check` runs warn `upstream_stale`
when the real service changes, so you know to review the mock.

### 6. Self-tests from the dependency's real examples

In `test_mock.py`, translate the dependency's own tests and documented examples into
functions taking `client` (and `mock` to seed state):

```python
def test_create_then_pay(client):
    r = client.post("/v2/invoices", json={"customer": "c1", "amount_cents": 500})
    assert r.status_code == 201
    assert r.json()["invoice"]["status"] == "open"
```

Assert exact bodies where the real tests do; that is what keeps the mock honest. If the
application's pytest runs over the whole repository, add
`pytest_plugins = ["mockyard.mocks.pytest_plugin"]` to its root `conftest.py` so these
self-tests run there too. (With recordings, the replay in `check` does much of this job.)

## Check until clean

```sh
mockyard mock check billing --json
```

Fix every `"level": "error"` issue; each has a `hint` naming the fix. Common ones:
`uncovered_call` (add the handler or stub), `test_failed`, `replay_status` /
`replay_missing_field` / `replay_type` (the mock answers differently from a recording; the
issue names the recording), `openapi_mismatch` / `openapi_schema` (you invented a path or
field; compare with the spec), `import_error`. Read the warnings too: `unused_route` usually
means a missing `client_calls` entry or a route nobody needs; `replay_value` a value that
differs from the recording (add the field to the recording's `ignore:` if it legitimately
differs). Exit code 0 means no errors. It runs in well under a second; run it after every edit.

In CI use `mockyard mock check --strict`: warnings fail too (stale upstream source or spec,
unused routes, a proxy still enabled, calls still answered by spec synthesis, missing
provenance), so drift from the real service is noticed.

## Run the application's tests against the mock

```sh
mockyard mock run --detach --reload               # http://127.0.0.1:8089; returns, keeps serving
mockyard serve exec --url http://127.0.0.1:8089 -- pytest tests/   # the app's real URLs work
mockyard mock calls billing --unmatched           # what the app called that the mock lacks
mockyard mock coverage                            # routes/call sites never exercised
mockyard mock stop                                # when done: stops the host (no kill needed)
```

Locally, run the application under `mockyard serve exec` (above; `--url` for `mock run`,
nothing for `serve all`): it reaches the mock by the hostname it already calls,
`http://billing.corp.test` or `https://billing.corp.test`, through Mockyard's proxy port, with
the environment CA trusted (`mockyard docs workflows/local-app`, docs/tls.md). When the
application cannot use a proxy, point it at `http://127.0.0.1:8089/_/<name>` (or send
`Host: <name>`). In the cluster it reaches the mock by its hostname. An unmatched call gets
a 501 whose JSON names the mock, method and path, so the application's own error log points
at the fix. `calls --unmatched` prints a handler skeleton and a `stubs.yaml` entry for each
(built from the API description when the mock has one): paste one, correct the response to
what the real service returns, and the running host reloads it (`--reload`). Add the call to
`client_calls` (or `mockyard mock capture billing --write`), re-run `check`, re-run the
tests. Repeat until there are no unmatched calls (`calls --unmatched` exits 0) and the tests
pass. State files appear under `.mockyard/mocks-local/state/mocks/<name>/` as in a cluster.

## Done when

```sh
mockyard mock check <name> --strict      # exit 0: no errors, no warnings
mockyard mock calls <name> --unmatched   # exit 0: nothing the application called is missing
```

and the application's own tests pass against the mock. Then `mockyard mock stop` stops the
host you started.

`check --strict` includes `no_self_tests`: a mock with handlers you wrote needs a
`test_mock.py` with a test per flow you wrote or changed. The self-test `client` reaches the
mock as the host serves it (handlers, then `stubs.yaml`), so stubbed routes can be tested too.

`calls --unmatched` also reads the host's journal (`.mockyard/mocks-local`), so a restart does
not clear it; never restart a host to clear it. A stored unmatched call stops counting once the
mock in the folder answers it.

If the application cannot run here (no build tool or runtime, no network), serve the mock
anyway (`mockyard mock run --detach`), replay the application's calls with `curl` (each
`client_calls` entry, with the requests the application's code builds), and run `calls
--unmatched`: it must exit 0. Say that the application itself was not run against the
mock.

In a running environment the mocks folder (`mounts.mocks` in the topology) is mounted into the
hub and reloads within a second; nothing else to run.

## Do not

* Make network calls from handlers, or read files outside the mock folder.
* Sleep in handlers; use `delay_ms` (expectations, stubs, faults) for latency.
* Keep state in module globals or share it between mocks; use `mock.state`.
* Invent fields, statuses or endpoints the real service does not have; the mock must fail
  the same way the service does for the cases the app handles, and nothing more.
* Reimplement the service: no validation, persistence or business rules beyond what the
  application's flows observe.
* Put real secrets, tokens or customer data in recordings, stubs, fixtures or self-tests.
  Recorded Authorization/Cookie/API-key headers are redacted, but bodies are not.
* Leave `proxy:` in a mock that CI uses.
* Use absolute imports of local files (`import helpers`); use `from .helpers import ...`.

## Worked example: the scanner mock (starting point C)

`examples/mocks/` (Mockyard repository: `examples/mocks/`) is a tiny application (`app/scan_client.py`) that
starts a scan, polls it until it completes, reads high-severity findings and checks
`/healthz`. Steps applied:

1. Call sites: `mockyard mock scan app --dir mocks --name scanner --base-url-hint
   SCANNER_URL` proposed four calls (lines 19, 26, 42, 49), all high confidence; reading
   `app/scan_client.py` confirmed them, and they are in `mocks/scanner/mock.yaml` with
   templates `/v1/scans/{scan_id}` and `/v1/scans/{scan_id}/findings`.
2. Upstream: `scanner-service/scanner/routes.py` shows 202 on create with `{scanId, status}`,
   404/409 errors as `{"error": ...}`, and findings only when completed.
3. `mockyard mock new scanner --dir mocks --hostname scanner.corp.test`.
4. `mock.py`: three handlers; each GET advances `queued -> running -> completed`, so the
   app's polling loop finishes in three calls without sleeping. Sample findings live in
   `findings.py` (`from .findings import by_severity`). `/healthz` is a stub.
5. `mockyard mock stamp scanner --dir mocks` recorded the sha256 of `scanner/routes.py`.
6. `test_mock.py`: lifecycle, 409 before completion, 422 without repository, 404 unknown.
7. `mockyard mock check --dir mocks --json` -> `"ok": true`; the response bodies are also
   validated against `openapi.yaml`.

The end-to-end tests `tests/mocks/test_workflows.py` script starting points A and B from an
empty folder.
