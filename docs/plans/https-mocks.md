# Plan: HTTPS for mocks and emulators

Status: phases 0-4 done (decisions taken 2026-12-03, see Decisions). Phase 0:
docs/poc-findings/tls.md. Phase 2: the proxy port is `serve all`'s and `mock run`'s, not
`serve mocks`'s alone (`mock run`'s is `--port` + 10, 8099). Phase 3 (cluster): the CA in
`share/ca`, Secret and ConfigMap `mockyard-ca`, port 443, `tls:` in the topology, the
reference HTTPS variant; `ca-bundle.pem` in a cluster is certifi's roots, plus
`.tools/corp-ca.pem` when exported, plus the CA; the public-suffix line in `topology check`
was left out. Phase 4 (dev bridge): `mockyard dev` adds `serve exec`'s trust variables
without its proxy; a pod variable naming a file of the `mockyard-ca` ConfigMap gets a local
copy holding laptop trust; HTTPS through the bridge is end to end (TLS claim ports too);
inbound HTTPS is relayed as bytes, not terminated. What remains is phase 5 (each separable):
TLS faults; Java trust store output (Jenkins in the hub trusts the CA since); Gate's x509 port
on `core/ca.py`; and the public-suffix note. Assumptions given: the application does not pin
certificates, and a private CA is acceptable.

## Goal

An application that calls a fixed `https://api.vendor.com` reaches a Mockyard mock by doing what
it does today for plain HTTP: **claim the hostname in `mock.yaml`**. Nothing else is configured
per mock. The application trusts one environment CA. This works in all three places an
application runs: on the laptop against `serve all`, under `mockyard dev`, and in a cluster.

```yaml
# mocks/vendor/mock.yaml
name: vendor
hostnames: [api.vendor.com]      # http://api.vendor.com and https://api.vendor.com both work
```

Not goals: certificate pinning, mutual TLS towards mocks, HTTP/2 or gRPC, installing anything in
the operating system's trust store, and a separate TLS proxy process.

## What exists today (read from the code, not run)

- Mocks are one ASGI app (`mocks/host.py`) served by uvicorn on plain HTTP: port 7302 under
  `serve all`, port 80 on the cluster Service, plus ports claimed as `host:port`. Dispatch is by
  `Host` header.
- In a cluster every claimed hostname is already a CoreDNS alias of the mocks Service
  (docs/topology.md, "emulator aliases"), so name resolution for `api.vendor.com` is solved
  there. Only port 443, a certificate and trust are missing.
- `mockyard dev` already resolves cluster names for the laptop process and forwards its
  connections, so it needs only the trust part.
- Locally against `serve all` an application has no way to reach a mock under its real name:
  it uses `http://127.0.0.1:7302/_/<name>` or sets the `Host` header.
- The only X.509 code is `spinnaker/x509.py`: it shells out to the host's `openssl` at setup
  time, and its docstring records that the emulator image has no `openssl` and the project no
  X.509 library. Its listener shows the pattern for running uvicorn's protocol on a socket we
  bind ourselves and for reporting failed handshakes.

## Design

### 1. TLS in the serve layer, on its own port, for every component

TLS is a property of the serve layer (`serve/tls.py`), not of the mocks: mocks, GHES and Gate
all get it the same way.

- **Separate ports, one process.** Each component keeps its HTTP listener and gains an HTTPS
  listener on the same app: uvicorn with a protocol class that starts TLS itself
  (`loop.start_tls`), not uvicorn's `config.ssl` (decided after phase 0: with `config.ssl` a
  client that rejects the certificate by just closing, as Node and Java do, is never seen, and
  an idle TLS client holds graceful shutdown for the whole graceful timeout;
  docs/poc-findings/tls.md). The proxy port is the same class plus CONNECT. In a cluster the Service maps 80 to the HTTP port and 443 to the HTTPS port. Locally
  the HTTPS ports are the HTTP ports plus 100 (7401 ghes, 7402 mocks, 7403 spinnaker), and are
  listed in the endpoints file.
- **Why not one port for both** (the first draft's idea, by peeking at the first byte): it
  rests on uvicorn internals and buys little. Port 443 means TLS and port 80 means plain HTTP
  for every real client, so two ports cost nothing in configuration.
- **Claims are unchanged.** A claimed hostname is served on 80 and 443. An extra claimed port
  (`host:9090`) stays plain HTTP; the one place a scheme is ever written is TLS on a
  non-standard port, `https://host:8443`.
- The ASGI scope carries `scheme` and, for TLS, the SNI name and protocol version. ALPN offers
  `http/1.1` only.
- Gate's existing x509 port (client certificates required) stays as it is; it moves onto the
  shared CA code in the last phase.

### 2. Certificates: an environment CA, leaves minted on demand

- `core/ca.py`: create or load a CA (ECDSA P-256); mint a leaf for a name on first use and keep
  it in memory. The TLS context's SNI callback picks the leaf.
- A leaf is minted for **any** SNI name, claimed or not. A call to an unclaimed HTTPS host then
  completes the handshake and gets today's `501 no mock claims host ...` with its hint and its
  `_unclaimed` call record, instead of an opaque handshake error. Hot-reloaded and dynamic
  hostnames need no certificate step.
- A connection without SNI gets a default leaf (`localhost`, `127.0.0.1`, `::1`, the component
  and Service names).
- Where the CA lives: `<data>/ca/` for `serve all` (not `<state>/`: that is the projection
  root, rotated into history on every reset), `<data>/../ca/` for `serve <component>`,
  `<state-dir>/ca/` for `mock run`, `.mockyard/<env>/share/ca/` for an environment,
  the pytest workspace for the local test backend. Key file mode 0600. It is created once and
  reused across restarts, so an application started earlier keeps trusting it.
- Bring your own: topology `tls: {ca: {cert: ..., key: ...}}` and `serve --ca-dir`, for teams
  whose application images already trust a corporate test CA.
- **New dependency: `cryptography`**, to mint certificates in-process. The alternative is the
  `openssl` CLI, which the emulator image does not have and which cannot reasonably run per
  connection. This is the one decision that changes the project's footprint (see Decisions).

### 3. Trust: one CA file, handed to the application per process

Mockyard never touches a system trust store. It writes three files next to the CA:

| File | For |
|---|---|
| `ca.pem` | the CA alone (`NODE_EXTRA_CA_CERTS`, `curl --cacert`, mounting into a pod) |
| `ca-bundle.pem` | what the process trusts already plus the CA, for variables that *replace* the store (`SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`, `GIT_SSL_CAINFO`) |
| `truststore.p12` | Java (`-Djavax.net.ssl.trustStore=...`), phase 5 |

The variables are the standard per-runtime ones; there is no Mockyard-specific variable an
application has to read. **The CA is always added, never substituted:**

- `ca-bundle.pem` starts from the file the caller's environment already names in
  `SSL_CERT_FILE` / `REQUESTS_CA_BUNDLE` (a corporate bundle, for instance), else from the
  machine's default roots, and appends the Mockyard CA.
- `NODE_EXTRA_CA_CERTS` is additive by nature but takes one file: when it is already set, the
  file Mockyard points it at holds the existing extra certificates plus the CA.
- `mockyard serve env` therefore reads the current environment and prints values that extend
  it; running it twice is stable.

**One CA override, not two.** Mockyard already has a notion of extra trust for its own
downloads behind a TLS-intercepting middlebox (docs/fetch.md, docs/offline.md: the exported
`corp-ca.pem`, `doctor`'s `tls` line). A user must not have to configure a corporate CA once
for Mockyard and again for the application under test. The trust Mockyard resolves for itself
(the same code path, the same setting) is the base of `ca-bundle.pem`, and `doctor` reports the
one resolved trust source that both use. If a user tells Mockyard about a corporate CA in the
existing way, the application gets it too, plus the environment CA.

How each run mode gets them:

- **`serve all` on the laptop:** the endpoints file gains `ca`, `ca_bundle` and `proxy`.
  `mockyard serve exec -- <cmd>` runs one command with the variables set; that, or a subshell
  (`(eval "$(mockyard serve env)"; python app.py)`), is what the docs lead with.
  `mockyard serve env` only prints the export lines. Not `eval` in the user's own shell:
  with the proxy variables set there, every later command that honours them (pip, npm,
  `git push`, `gh`) is sent to the proxy, which forwards nothing, and gets a 501 (phase 0
  finding).
- **The variables** (phase 0 client matrix): `HTTPS_PROXY`, `https_proxy`, `HTTP_PROXY`,
  `http_proxy` (curl reads only the lowercase one for plain HTTP), `NO_PROXY`, `no_proxy`,
  `NODE_USE_ENV_PROXY=1` (Node's `fetch` and `https` ignore the proxy variables without it);
  `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE` and `GIT_SSL_CAINFO` all pointing at
  `ca-bundle.pem`; `NODE_EXTRA_CA_CERTS` at `ca.pem` (or the merged file). Java ignores all of
  them: the docs give a `JAVA_TOOL_OPTIONS` line (`-Dhttps.proxyHost/Port`,
  `-Dhttp.proxyHost/Port`, `-Djavax.net.ssl.trustStore=...`); the trust store itself is a
  later item and must start from the JDK's own CA list, since `trustStore` replaces it.
- **pytest:** `yard.mocks.ca_file`, `yard.mocks.proxy_url` and `yard.env()` (the same variables
  as a dict, for `subprocess` or `monkeypatch`).
- **`mockyard dev`:** sets the same variables for the process it starts; no flag.
- **Cluster:** `up`/`wire` publish ConfigMap `mockyard-ca` (`ca.pem`, `ca-bundle.pem`) in every
  namespace, the way Kubernetes publishes `kube-root-ca.crt`. The application's manifest mounts
  it and sets its variable; the docs give the six-line snippet. The CA key goes to the hub's
  emulator pod only, as a Secret in `mockyard-system`.

Rejected: a mutating webhook that injects the mount (a moving part that hides what the
application's manifest must contain in production-like setups), and adding the CA to node or
image trust stores (the application's own image decides its trust).

### 4. Reaching a fixed domain on the laptop: one proxy port for the whole environment

In a cluster, DNS sends `api.vendor.com` to the mocks. On a laptop it resolves to the real
vendor, and changing that needs root (hosts file, port 443). The standard way around it needs
neither: nearly every HTTP client, when `HTTPS_PROXY` is set, does not resolve the name itself.
It connects to the proxy and says `CONNECT api.vendor.com:443`; the proxy answers "connected"
and the client then starts TLS for `api.vendor.com` on that same connection.

`serve all` opens one such proxy port (7399). It is not a proxy to anywhere: after `CONNECT`
it performs the TLS handshake itself, with a certificate for the requested name, and hands the
request to whichever component claims that hostname (a mock, GHES by its enterprise hostname,
Gate). It plays the role cluster DNS plays, for a laptop process.

```bash
eval "$(mockyard serve env)"     # HTTPS_PROXY, HTTP_PROXY, NO_PROXY and the CA variables
python app.py                    # calls https://api.vendor.com as written
```

- Nothing is ever forwarded to the outside. A host no component claims gets the 501 and is
  recorded, which gives the local loop the "what did it try to reach" view the cluster's egress
  report has.
- `HTTP_PROXY` (plain requests with the full URL) is handled the same way, so plain-HTTP mocks
  become reachable under their real names too, replacing the `/_/<name>` workaround.
- `CONNECT host:80` is plain HTTP inside the tunnel, a CONNECT to any other port is TLS; an
  absolute-form `https://` request over a plain proxy connection (older axios) is accepted
  and answered as HTTPS. (Phase 0; both cost nothing.)
- `NO_PROXY=127.0.0.1,localhost,::1` keeps the application's own port and the control API
  direct. An existing `NO_PROXY` is extended, not replaced.
- This is the one listener that must start TLS in the middle of a connection, so it is the one
  custom piece of connection handling; the proof of concept covers it.
- Clients that ignore proxy variables: run under `mockyard dev` (Python) or in the cluster. An
  opt-in hosts entry plus `serve all --https-port 443` is documented as the manual fallback.

### 5. Cluster wiring

- Every emulator Service (mocks, ghes, gate; hub and the target alias Services) gains port 443,
  targeting the component's HTTPS port. Aliases already exist per hostname.
- `status` prints the CA fingerprint and where the ConfigMap is; `doctor` and `topology check`
  validate a `tls.ca` given by the user (readable, is a CA, key matches).
- Claiming a public name shadows the real one inside the environment. That is the point, and
  the egress report is unaffected; `topology check` prints one informational line per public
  suffix claimed so it is never a surprise.

### 6. What the agent sees

- Call records gain `scheme` and, for TLS, `tls: {sni, version}`, and `via_proxy: true` for
  proxied calls. `mockyard calls` shows `https` in its one-line form. Matching, expectations and
  faults are unchanged.
- **Failed handshakes are journalled** (`mocks.tls.handshake_failed` with the SNI name and a
  plain reason, reusing the wording table in `spinnaker/x509.py`) and warned about in the serve
  log. "The application does not trust the CA" is otherwise invisible: no HTTP request ever
  arrives, and a "no call happened" check would pass for the wrong reason. `mockyard calls
  <svc> --expect-none` (being added now) should count these as a failure for the claimed host.

## Phases

Each phase ends with unit tests, the docs for what it added, and `ruff`/`pytest` green.

**0. Proof of concept** (`pocs/tls/`, finding in `docs/poc-findings/tls.md`)
- The proxy port: `CONNECT`, then a TLS handshake on the same connection, then HTTP into an
  ASGI app, with keep-alive and graceful shutdown; plain requests with a full URL.
- SNI callback minting with `cryptography`: time per new name, per handshake.
- Client matrix with only environment variables set: curl, git, Python (`urllib`, `requests`,
  `httpx`), Node (`fetch`, axios), Java 17+ `HttpClient`, Go. Record which variable each needs
  and which ignore the proxy or the CA variables (Go on macOS is a known suspect).
- `cryptography` in the emulator image: size, arm64 and amd64 wheels, the legacy lane, offline
  bundles.
- Exit: a written go/no-go on the proxy listener and the measured client matrix.

**1. Core, for all components:** `core/ca.py`; `serve/tls.py` giving mocks, GHES and Gate an
HTTPS listener under `serve all`, `serve <component>` and `mock run`; record fields;
handshake-failure events; `ca*.pem` files and endpoints-file fields. GHES includes git over
TLS; `docs/FIDELITY.md` gets entries for what HTTPS changes in emulated behaviour (URLs the
emulators generate in responses and webhooks must carry the scheme the client used). Done when
`curl --cacert` reaches a mock that only claims a hostname, and `git clone https://...` works
against the GHES emulator.

**2. Local loop:** the proxy port, `mockyard serve env` (additive, as in section 3), `yard`
additions for the local and attach backends, `mock new --hostname https://...` accepted (scheme
dropped), `mock check`'s call-site scan treating `https://` URLs as claims to satisfy. Done
when the trial application from the agent-loop assessment runs unmodified against a hard-coded
`https://` dependency and its calls show in `mockyard calls`.

**3. Cluster:** CA Secret and ConfigMaps, Service port 443 for every emulator in hub and
targets, topology `tls:` section, `status`/`doctor`/`topology check`, bundle and offline
coverage. The stand-in release API reaches GHES and one mock over HTTPS in a variant of the
reference live tests, on the modern and legacy lanes and in single-cluster mode.

**4. Dev bridge:** environment injection in `mockyard dev`, port 443 forwarding verified, the
run-on-laptop workflow updated.

**5. Follow-ons, each separable:**
- TLS faults (`fault add --tls expired|wrong-host|untrusted`), cheap because leaves are minted
  on demand; replaces the "TLS failures: not faked" line in docs/mocks.md.
- Java trust store output; Jenkins in the hub trusting the CA.
- Move `spinnaker/x509.py` (Gate's client-certificate port) from the `openssl` CLI to
  `core/ca.py`.

Docs touched across phases: mocks.md (ports, TLS, records), serve.md, topology.md, testing.md,
dev-bridge.md, workflows (add-a-mock, run-on-laptop, start-here), the skill, and a new
`docs/tls.md` as the one page that explains the CA and trust.

## Decisions (taken 2026-12-03)

1. `cryptography` is added as a dependency, to mint certificates in-process.
2. No claim syntax: a claimed hostname answers on HTTP and HTTPS. (Sole exception: TLS on a
   non-standard port is written `https://host:port`.)
3. Cluster trust is a ConfigMap in every namespace, mounted by the application's manifest.
4. GHES and Gate get HTTPS in the first cut: the TLS code is generic in the serve layer.
5. HTTP and HTTPS are separate ports of one process, not one sniffing port.

## Risks

- The proxy port is the one piece of custom connection handling; phase 0 exists to settle it.
  If it fails, everything else still stands (the HTTPS listeners are plain uvicorn) and the
  laptop case falls back to `mockyard dev` or a hosts entry.
- Emulators generate absolute URLs (GHES API links, clone URLs, webhook payloads); each must
  follow the scheme of the request. This is the main cost of including GHES and Gate early.
- Client coverage for the environment variables varies by runtime; the phase 0 matrix decides
  what the docs promise.
- A CA private key on disk. It is trusted only by processes that were handed the file, lives in
  git-ignored environment folders, and the docs say never to install it system-wide.
