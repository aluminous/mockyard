# PoC finding: HTTPS for mocks and emulators (environment CA, proxy port, client matrix)

Date: 2026-12-04. Code: `pocs/tls/` (`tlspoc.py` the library, `server.py` the listeners,
`run.py` the checks, `clients/` the client programs). Run from the repository root:
`uv run python pocs/tls/run.py` (about 60 s; exit 0 when every check and every expected matrix
outcome holds). The lower bound of the supported range was run too:
`uv run --isolated --python 3.11 --with uvicorn==0.32.0 --with h11==0.14.0 python pocs/tls/run.py`.
Everything it starts is stopped on exit (also on failure); `out/run/` holds the last report
(`report.json`, `events.jsonl`); `out/cache/` keeps a client venv (requests, httpx) and
`node_modules` (axios), created on first run. Plan: [docs/plans/https-mocks.md](../plans/https-mocks.md).

**The PoC folder was removed in phase 2** (it is in git history, commit ee1b86b): its code
became `src/mockyard/serve/tls.py` (HTTPS listeners, the proxy port) and
`src/mockyard/serve/localenv.py` (`mockyard serve exec`/`env`). The client matrix is re-run by
`tests/serve/test_proxy.py` with every client present on the machine.

## Question

Phase 0 of the plan: can one environment CA mint a leaf per SNI name in-process; can component
HTTPS ports be plain uvicorn listeners; can one proxy port take `CONNECT host:443`, do the TLS
handshake itself and speak HTTP into the same ASGI app (keep-alive, graceful shutdown, failures
observable); which real clients reach it with environment variables only; and what does
`cryptography` cost the project.

## Versions

| Item | Version |
|---|---|
| OS | macOS 27.0, arm64 |
| Server Python | 3.13.13 (uv-managed, OpenSSL 3.5.6); also 3.11.15 for the lower-bound run |
| uvicorn / h11 | 0.54.0 / 0.16.0 (project venv); 0.32.0 / 0.14.0 (lower-bound run) |
| cryptography / cffi / pycparser | 51.0.0 / 2.1.1 / 3.12 (re-run on 48.0.1 after the cap, below) |
| curl | 8.7.1, Apple build, LibreSSL 3.3.6 default backend (SecureTransport alternative) |
| git | 2.54.0 (Apple Git-157, Apple libcurl) |
| Client Python | 3.13.13; requests 2.34.2, urllib3 2.8.0, httpx 0.29.0, certifi 2026.11.20 |
| Node | 26.8.1; axios 1.22.0 |
| Java | OpenJDK 21.0.13 (Homebrew `openjdk@21`) |
| Go | not present on this machine |

No Linux machine was used: every Linux statement below is from reading code or documentation
and is marked untested.

## Results

### 1. CA and leaves minted on demand: go

`load_or_create_ca` (ECDSA P-256, `BasicConstraints(ca, pathlen 0)` critical, `KeyUsage`
critical, SKI; key file 0600) and `mint_leaf` (SAN DNS or IP, EKU serverAuth, KU
digitalSignature, SKI and AKI, 397 days capped at the CA's expiry, CN only when the name fits
64 characters). One leaf key per process signs every leaf. `LeafCache` keeps **one
`SSLContext` per name**; every context carries the same `sni_callback`, which sets
`sslobj.context` to the context for the SNI name (minting it on first use). A connection
without SNI keeps the context it started with: the default leaf (`localhost`, `127.0.0.1`,
`::1`) on a listener, the CONNECT target's leaf on the proxy (an IP target such as
`CONNECT 10.1.2.3:443` gets an IP SAN and verifies). Python 3.13's `VERIFY_X509_STRICT`, curl,
git, Node and Java all accept the leaves.

| Measurement | Value |
|---|---|
| CA creation (key, self-sign, two files) | 3-11 ms |
| Leaf mint: sign only | 0.06 ms median |
| Leaf mint: sign + `SSLContext` + `load_cert_chain` (via a temp file) | 0.31 ms median, 2.4 ms max (n=108) |
| Handshake with a cached leaf, listener / proxy (incl. CONNECT) | 0.46 / 0.49 ms median, p95 0.93 / 0.56 ms (n=200, TLS 1.3, Python client) |
| Handshake that mints a new name, listener / proxy | 0.80 / 0.87 ms median (n=50) |
| 1000 cached names | 268 ms to mint, about 27 MB resident (27 KB per context) |

The stdlib cannot load a certificate from memory: each mint writes the leaf to a 0700 temp
directory, loads it, deletes it (the leaf key is written there once). This is the whole cost
of not having an in-memory API, and it is negligible.

### 2. Component HTTPS listeners: go, but TLS belongs in the protocol, not in `config.ssl`

Both variants were run side by side on the same app:

- `https_uvicorn`: uvicorn does TLS (`config.ssl = cache.default`, set after `config.load()`,
  the `X509Listener` pattern).
- `https`: no `config.ssl`; the uvicorn `http` protocol class starts TLS itself with
  `loop.start_tls(...)` in `connection_made`, then calls `connection_made` again with the TLS
  transport (the same code the proxy uses).

Both give `scope["scheme"] == "https"`, the SNI name, TLS version and ALPN (`http/1.1`, also
when the client offers `h2`) in the scope, the default leaf without SNI, and report plain HTTP
sent to the HTTPS port. They differ where it matters for the plan:

| | uvicorn `config.ssl` | TLS started by the protocol |
|---|---|---|
| Untrusting client that sends an alert (Python, curl, git) | reported (the `sslobject_class` hook, as in `spinnaker/x509.py`) | reported |
| Untrusting client that just closes (Node, Java) | **not reported**: asyncio logs OSError handshake failures only in debug mode, no hook sees it | reported: `start_tls` raises with the connection's facts |
| Wait for the peer's `close_notify` when closing | asyncio default 30 s, not configurable through uvicorn (no `ssl_shutdown_timeout` anywhere in uvicorn 0.54): any idle keep-alive client holds graceful shutdown until `timeout_graceful_shutdown` | `ssl_shutdown_timeout=1.0`: shutdown with an idle tunnel, a half-sent CONNECT and an in-flight request took 1.2 s (3.25 s, the graceful timeout, before this was set) |

Recommendation: keep "separate ports, one process, uvicorn" from the plan, but give each HTTPS
port the start-TLS protocol instead of `config.ssl`. It is the same class as the proxy's minus
the CONNECT parsing, so it costs nothing extra, and it makes "the application does not trust
the CA" observable for every runtime. (Gate's `X509Listener` has both gaps today.)

### 3. The proxy port: go, with uvicorn's `H11Protocol` reused over `loop.start_tls`

`ProxyProtocol` subclasses uvicorn's `H11Protocol`. Until the first request head is complete
it buffers bytes itself:

- `CONNECT host:port`: write `200 Connection established`; port 80 stays plain (a tunnel for
  `http://`), any other port starts TLS with `loop.start_tls(transport, self, leaf_ctx,
  server_side=True, ssl_handshake_timeout=10, ssl_shutdown_timeout=1)` and the leaf for `host`;
  then `connection_made(tls_transport)` turns the same object into a normal uvicorn h11
  connection on the TLS transport (scheme, flow control, keep-alive, `server_state.connections`
  and graceful shutdown are uvicorn's).
- anything else goes straight to h11; an ASGI middleware (`absolute_form`) rewrites
  absolute-form targets (`GET http://host/path?q`) to origin form, takes the host from the URL
  (RFC 9112 3.2.2) and the scheme from it (so `GET https://host/` over plain HTTP, what older
  axios versions send, is answered as https).

Verified: three requests in one tunnel (one client port); a 4 MiB POST through a tunnel;
absolute-form requests with keep-alive on the proxy connection; `CONNECT host:80` then plain
HTTP; a client that drops mid-handshake (journalled with the target, the proxy keeps serving);
a client that rejects the certificate (one `handshake_failed` event with SNI, CONNECT target and
reason); graceful shutdown (in-flight request through a tunnel completes, exit 1.2 s after
SIGTERM with an idle tunnel and a half-sent CONNECT open, no listener left). `CONNECT` after a
plain request on the same connection gets 405 by design.

Why this and not the alternatives:
- **h11 directly** would mean re-implementing what uvicorn's protocol does for us (the ASGI
  request cycle, flow control, keep-alive timeouts, 100-continue, graceful shutdown). No.
- **Own accept loop + `loop.connect_accepted_socket(ssl=...)`** after peeking the first byte
  avoids `start_tls` but needs our own server lifecycle and connection tracking. No gain.
- **uvicorn internals used**: the class `uvicorn.protocols.http.h11_impl.H11Protocol` and its
  constructor `(config, server_state, app_state, _loop)`; overriding `data_received`,
  `connection_made` (called twice), `connection_lost`, `shutdown`; the attributes `app`,
  `transport`, `connections`, `client`; `Config(http=<class>)` plus `config.ssl` left `None`;
  `Server.serve(sockets=...)` (already used by `serve/supervisor.py`). I read these parts of
  uvicorn 0.32.0 and 0.54.0: identical in shape, and the full PoC passes on both (Python 3.11 +
  0.32.0 + h11 0.14, Python 3.13 + 0.54.0 + h11 0.16). Not verified: the versions in between,
  and WebSocket upgrade inside a tunnel (not exercised).

**Trap found: data before `start_tls` returns.** The client sends its first request right
after its Finished message; asyncio's SSL protocol can deliver it to `data_received` before the
awaiting coroutine resumes. Dropping it loses the request (curl's first request hit this in the
first smoke run; 2 connections per full run). The protocol buffers such bytes and replays them
after `connection_made(tls)`.

**Linking the SNI name to the connection.** asyncio creates the `SSLObject` synchronously inside
`start_tls`, so a `ContextVar` set around the call is visible in an overridden
`sslobject_class._create`, which attaches a per-connection dict; the SNI callback writes the name
there. `_create` is a private classmethod (present since Python 3.7); the fallback is to report
without the SNI name (the CONNECT target is known anyway on the proxy).

### 4. Client matrix: go, with the variables listed here

Each client ran as a subprocess with an empty environment plus only the variables named
(`PATH=/usr/bin:/bin`, `HOME` in `out/`, git's `GIT_CONFIG_NOSYSTEM`/`GIT_CONFIG_GLOBAL=/dev/null`
to isolate it from the user's config). Targets: `https://api.vendor.test/` (cannot resolve: a
success proves the client did not resolve it), `https://www.example.com/` (exists publicly: the
response came from the PoC app, so nothing was forwarded), `http://api.vendor.test/`. "Proxy
vars" means `HTTPS_PROXY`, `https_proxy`, `HTTP_PROXY`, `http_proxy`, `NO_PROXY`, `no_proxy`.

| Client | Proxy honoured via | Trusts the CA via | Ignored (tested) | Server sees a rejection as |
|---|---|---|---|---|
| curl 8.7.1 (macOS) | `https_proxy`/`HTTPS_PROXY`; plain http only `http_proxy` (lowercase) | `CURL_CA_BUNDLE` or `SSL_CERT_FILE` (both replace the store) | uppercase `HTTP_PROXY` (by design: curl then resolves the name and fails) | alert: "does not trust the CA" |
| git 2.54 (Apple) | proxy vars (libcurl) | `GIT_SSL_CAINFO` only (replaces) | `SSL_CERT_FILE`, `CURL_CA_BUNDLE` | alert |
| Python `urllib` | proxy vars | `SSL_CERT_FILE` (replaces) | `REQUESTS_CA_BUNDLE` | alert |
| `requests` 2.34 | proxy vars | `REQUESTS_CA_BUNDLE` (replaces) | `SSL_CERT_FILE` (certifi wins) | alert |
| `httpx` 0.29 | proxy vars | `SSL_CERT_FILE` (replaces) | `REQUESTS_CA_BUNDLE` | alert |
| Node 26.8 `fetch` | only with `NODE_USE_ENV_PROXY=1` (without: resolves the name itself, ENOTFOUND) | `NODE_EXTRA_CA_CERTS` (adds) | proxy vars without `NODE_USE_ENV_PROXY` | close, no alert |
| Node 26.8 `https.request` | same as fetch | `NODE_EXTRA_CA_CERTS` | same | close, no alert |
| axios 1.22 | proxy vars by itself (CONNECT), also with `NODE_USE_ENV_PROXY=1` | `NODE_EXTRA_CA_CERTS` | - | close, no alert |
| Java 21 `HttpClient` | `JAVA_TOOL_OPTIONS=-Dhttps.proxyHost=.. -Dhttps.proxyPort=.. -Dhttp.proxyHost=.. -Dhttp.proxyPort=..` | same variable: `-Djavax.net.ssl.trustStore=truststore.p12 -Djavax.net.ssl.trustStorePassword=.. -Djavax.net.ssl.trustStoreType=PKCS12` (replaces cacerts) | all proxy vars (`UnresolvedAddressException`) | close, no alert |
| Go net/http | not present on this machine | | | |

Every row above with its variables reached the app for the `.test` name, for the public name
and for plain http (git: `git ls-remote` over smart HTTP, both `https://` and `http://`). The
`truststore.p12` was written with `cryptography`'s `pkcs12.serialize_java_truststore`, so Java
needs no `keytool`.

Not tested, recorded from documentation and therefore unverified:
- **Go** honours `HTTPS_PROXY`/`HTTP_PROXY`/`NO_PROXY` (`http.ProxyFromEnvironment`, which
  never proxies `localhost`/loopback targets). On macOS Go verifies with the platform verifier
  and ignores `SSL_CERT_FILE`, so it would need the CA in the keychain, which the plan rules out;
  on Linux `SSL_CERT_FILE` (replacing) should work. The plan's suspicion stands; docs should
  say "Go on macOS: run under `mockyard dev` or in the cluster".
- **Linux**: curl with OpenSSL honours `CURL_CA_BUNDLE`/`SSL_CERT_FILE` the same way; whether
  git (distribution libcurl built with an explicit CA path) honours `SSL_CERT_FILE` is unknown,
  so `GIT_SSL_CAINFO` stays the one to set. Node and Java behave the same by design.
- **Older Node** (before `NODE_USE_ENV_PROXY` existed) ignores proxy variables entirely for
  `fetch` and `https`. Which release lines have the variable was not checked here.

### 5. Additive trust: go; how it hooks into Mockyard's existing trust

Demonstrated in `run.py`:
- `SSL_CERT_FILE` already pointing at a (stand-in) corporate CA: `ca-bundle.pem` = that file +
  the environment CA; a Python client with it reaches both a server signed by the corporate CA
  (directly, `NO_PROXY`) and `api.vendor.test` through the proxy.
- Nothing set: base = OpenSSL's default cafile, here `/private/etc/ssl/cert.pem` (128
  certificates; Apple-maintained, **does not contain certificates added to the keychain**).
  On Linux the distribution bundle (`/etc/ssl/certs/ca-certificates.crt` and the other paths in
  `fetch/doctor.py` `LINUX_BUNDLES`), which does include CAs installed with
  `update-ca-certificates`/`update-ca-trust`. The bundle still verifies `pypi.org` directly.
- Rebuilding with `SSL_CERT_FILE` pointing at the bundle itself is byte-for-byte stable
  (de-duplication by DER), so `serve env` can run twice.
- `NODE_EXTRA_CA_CERTS` already set: the merged file (existing extras + CA) lets Node reach both
  the corporate-signed server and the proxied vendor.
- **Trap:** do not parse the base bundle with `cryptography`: macOS's `cert.pem` holds a
  certificate with a negative serial number, which cryptography 48 and 51 warn about and says it will
  refuse in a future release. Copy PEM blocks as text (de-duplicate by the base64 body), parse
  only our own certificates.

How Mockyard resolves its own trust today (there is no setting; it is the system curl's trust):
- `src/mockyard/fetch/doctor.py:111` `trust_source_description`: `CURL_CA_BUNDLE`, then
  `SSL_CERT_FILE`, else on macOS `/etc/ssl/cert.pem` plus the keychain, else the first of
  `LINUX_BUNDLES` (`:35`). Mockyard's downloads are made by that curl
  (`src/mockyard/fetch/curl.py:82`, no `--cacert`), so this is the effective source.
- `src/mockyard/fetch/doctor.py:295` `export_private_cas`: the OS store's certificates
  (`os_trust_store_pems`, `:257`: `security find-certificate` over the System and login
  keychains on macOS, the distribution bundle on Linux) minus the public roots (`public_pems`,
  `:277`, certifi), kept when they are CAs (`is_ca`, `:285`, one `openssl` call per
  certificate). Written to `<workspace>/.tools/corp-ca.pem` by `mockyard doctor` when
  interception is detected (`src/mockyard/cluster/doctor.py:432`) or to `--export-ca FILE`
  (`src/mockyard/cli/app.py:160`, `src/mockyard/fetch/cli.py:443`).

Concretely, for "one CA override, not two": factor a `trust_base(env) -> (file | None, label,
extra_pems)` out of those functions (one place, used by `doctor`'s `curl`/`tls` lines and by
`ca-bundle.pem`):
1. a file named by `CURL_CA_BUNDLE`, `SSL_CERT_FILE` or `REQUESTS_CA_BUNDLE` (same order as
   `trust_source_description`, plus `REQUESTS_CA_BUNDLE`): that file is the base;
2. else the platform bundle (macOS `/etc/ssl/cert.pem`, Linux the first `LINUX_BUNDLES` file);
   on macOS add the keychain's private CAs (the `export_private_cas` selection, without writing
   or probing; `is_ca` can use `cryptography` now instead of `openssl`);
3. plus `<workspace>/.tools/corp-ca.pem` if it exists (what the user exported once).
`ca-bundle.pem` = that + the environment CA. A user who made the corporate CA work for
Mockyard's downloads (OS store or `CURL_CA_BUNDLE`) then gets it in the application's bundle
with no second step. On this machine the keychains hold 2 certificates and no private CA
(reading them took 17 ms), so step 2's keychain branch ran only for the empty case.

### 6. `cryptography` footprint

`cryptography>=46,<49` in `[project.dependencies]`; locked 48.0.1, which pulls `cffi` 2.1.1
and `pycparser` 3.12. Justification: minting certificates in-process per SNI name; the
`openssl` CLI is not in the emulator image and cannot run per connection.

**Why the cap below 49** (decided after this PoC, 2026-12-04): cryptography 49.0.0 dropped the
macOS `universal2` wheels and ships macOS arm64 only, so on an Intel Mac `uv sync` would build
it from source (needs Rust). The reference locks are generated for darwin-amd64 hosts too.
PyPI's file list for 48.0.1 has, for the platforms that matter: `cp311-abi3-macosx_10_9_universal2`
(darwin-arm64 and darwin-amd64, 8.0 MB), `cp311-abi3-manylinux_2_34_x86_64` (4.75 MB) and
`_aarch64` (4.70 MB) (linux-amd64/arm64 and the emulator image's Python 3.12 on bookworm's glibc
2.36), plus the older manylinux tags; `cffi` 2.1.1 has cp311-cp313 wheels for all four. The
PoC ran first on 51.0.0, then again in full on 48.0.1 with the same results: the
negative-serial warning on macOS `cert.pem` is the same in 48 (trap below), and
`pkcs12.serialize_java_truststore` exists in 48. Lift the cap when Intel Macs stop mattering.

| Platform | Wheel the lock gives (48.0.1) | Size |
|---|---|---|
| macOS arm64 and x86_64 (dev) | `cryptography-48.0.1-cp311-abi3-macosx_10_9_universal2` | 8.0 MB (51.0.0's arm64-only wheel: 4.0 MB, 11 MB installed) |
| Linux amd64 (image) | `cp311-abi3-manylinux_2_34_x86_64` + `cffi cp312 manylinux2014_x86_64` + `pycparser py3-none-any` | 4.75 + 0.22 + 0.06 MB (51.0.0 unpacked: 15.5 MB) |
| Linux arm64 (image) | `cp311-abi3-manylinux_2_34_aarch64` + `cffi cp312 manylinux2014_aarch64` + pycparser | 4.70 + 0.22 + 0.06 MB |

The abi3 wheels cover Python 3.11 to 3.14; both supported Python versions ran the PoC.

Emulator image (`fetch/recipes.py`): `python:3.12-slim-bookworm` (glibc 2.36) plus every
runtime wheel of Mockyard's own `uv.lock`, selected by `fetch/wheels.py` for the node platform;
`wheel_plan` already picks the three wheels above for both `linux/arm64` and `linux/amd64` (the
manylinux_2_34 cryptography wheel fits glibc 2.36). OpenSSL is linked statically into the wheel,
so the slim base needs nothing. The image grows by about 16 MB unpacked; the tag hash covers the
packages, so the image is rebuilt automatically. The legacy lane uses the same emulator image
(only Kind/Kubernetes/Istio differ), so the same holds there. Offline bundles carry the
emulator image's inputs as `python-wheel` files (`recipe_inputs`), so they gain about 5.2 MB per
platform once relocked.

The six committed reference locks under `examples/reference/` went stale with the new wheels
(`tests/cluster/test_reference_locks.py`); they were regenerated in phase 1 with the command in
that test's docstring, which needs `--platform linux/arm64 --platform linux/amd64` with `-f`
(else only the host's node platform is pinned and the other platform's wheels drop out).
Phase 3 updates the counts in docs/offline.md ("15 wheels", bundle sizes) and checks that an
existing cache without the new wheels fails `up --offline` with a clear "run fetch" message.

## Recommendation for the implementation

Module layout (shapes kept from the PoC):
- `core/ca.py`: `load_or_create_ca(dir) -> CA` (cert, key, created), `mint_leaf(ca, key,
  leaf_key, names)`, `fingerprint`, `write_trust_files(dir, base)` (`ca.pem`, `ca-bundle.pem`;
  `truststore.p12` later via `pkcs12.serialize_java_truststore`, which must start from the JDK's
  `cacerts` to stay additive).
- `core/trust.py` (or inside `fetch/doctor.py`): `trust_base(env)` as in section 5,
  `write_bundle(out, base, extra)` (PEM text blocks, DER de-duplication, atomic replace),
  `merge_node_extra`.
- `serve/tls.py`: `LeafCache(ca, report)` (context per name, SNI callback, mint timing);
  `TLSProtocol(H11Protocol)` (start TLS in the protocol, early-data buffer, `CONN` link for the
  SNI name, `shutdown` for half-open connections, scope extras `mockyard.tls` =
  `{sni, version, alpn}`); `https_protocol(cache, report)` and `proxy_protocol(cache, report)`;
  `absolute_form(app)`. `serve/supervisor.py`'s `Listener` gains `http: type | None` passed to
  `uvicorn_config`; no `config.ssl` anywhere.
- The proxy's app is a host router over the component apps (mocks by claim, GHES by its
  hostname, Gate), falling back to the mocks app so an unclaimed host gets today's 501 and
  `_unclaimed` record.
- Journal `handshake_failed` with `{listener, sni, target, reason}`; the reason table must
  include "the client closed the connection during the handshake (Node and Java do this when
  they do not trust the CA)" next to the alert reasons, because two of the five runtimes never
  send an alert.

What `mockyard serve env` should print, from the matrix: `HTTPS_PROXY`, `https_proxy`,
`HTTP_PROXY`, `http_proxy` (curl needs the lowercase one), `NO_PROXY`, `no_proxy`,
`NODE_USE_ENV_PROXY=1`, `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE` and
`GIT_SSL_CAINFO` all pointing at `ca-bundle.pem` (all of them replace the store), and
`NODE_EXTRA_CA_CERTS` at `ca.pem` or the merged file. Java gets a documented
`JAVA_TOOL_OPTIONS` line (phase 5 for the trust store).

Changes I would make to the plan:
1. **Component HTTPS ports: TLS started by the protocol, not uvicorn's `config.ssl`** (section
   2: Node/Java rejections are otherwise invisible, and idle TLS clients hold graceful shutdown
   for up to the graceful timeout). Same decision 5 (separate ports, one process), same code as
   the proxy.
2. **`eval "$(mockyard serve env)"` in the user's shell is a trap.** With the proxy variables set,
   every later command in that shell that honours them (pip, npm, git push, gh) is sent to the
   proxy and gets a 501, since nothing is forwarded. Prefer a subshell in the docs
   (`(eval "$(mockyard serve env)"; python app.py)`) or a `mockyard serve exec -- <cmd>` that
   sets the variables for one process; `mockyard dev` already does it per process.
3. Document per runtime the variable that matters (table above), Node's `NODE_USE_ENV_PROXY`,
   and Go on macOS as not supported by environment variables.
4. `CONNECT host:80` is plain HTTP, every other CONNECT port is TLS; absolute-form `https://`
   over a plain proxy connection is accepted. Both fall out of the design at no cost.
5. Decide whether Intel Macs matter: if yes, cap `cryptography<49` (universal2 wheels); the
   current bound allows 46-51 and uv picks 51.

## What I could not verify

- Linux (any distribution), Docker, and the emulator image itself: nothing was built or run in
  a container or cluster; the wheel selection was checked with `recipes.wheel_plan` only.
- Go (not installed), Node versions other than 26.8.1, Java versions other than 21, curl other
  than Apple's build.
- A real corporate CA in the macOS keychain (none on this machine); the corporate path was
  exercised with a stand-in CA through `SSL_CERT_FILE` and `NODE_EXTRA_CA_CERTS`.
- uvicorn versions between 0.32.0 and 0.54.0; WebSocket upgrades inside a tunnel; HTTP/2 (not a
  goal; ALPN offers only `http/1.1` and was confirmed to win against a client offering `h2`).
- The `sslobject_class._create` override relies on a private CPython classmethod; it works on
  3.11.15 and 3.13.13.
